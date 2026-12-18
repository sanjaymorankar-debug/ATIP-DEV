"""
After-fall options playbook, PAPER only (15 Dec 2026): proposal 4 of the 14 Dec 2026 market-fall study, section 4B
(docs/reports/2026-12-14-market-fall-options/REPORT.md). OFF until config.json "after_fall_options".enabled is true.

THE RULE, once a trading day at 15:15 IST (pipeline/scheduler.py _after_fall_options)
    fall      NIFTY's 15:15 price is fall_pct (1.16 %, about 300 points) or more below the previous close
    regime    India VIX's change on the day:  under panic_vix_pct (10 %)   CALM   calm_template  bull_put_spread
                                                                                  (sell the 0.30 delta put, buy 0.15)
                                              panic_vix_pct or more       PANIC  panic_template bear_put_spread
                                                                                  (buy the ATM put, sell the 0.30)
              (panic_template "" stays out on a panic fall instead, the report's other choice)
    expiry    the listed NIFTY expiry nearest target_days (14) calendar days out; a tie takes the later one
    strikes   quant/options_strategy.build(template, spot, expiry, method="delta") on a NIFTY chain snapshot taken at
              15:15 that includes that expiry (the regular snapshot keeps only the nearest two). Every leg must be
              priced from it: never a fall-day trade on yesterday's bhavcopy prices
    size      lots (1) x the chain's lot size (65 for NIFTY)
    cash      the paper options book (execution/options_paper.py) is its own ledger on the paper account, outside the
              Rs 25,000 sessions, so the pool it risks is the paper cash no session owns (orders/sessions.py
              spare_paper_cash), less the capital plan's cash buffer (orders/capital_plan.py) while
              respect_cash_buffer is true. A session's own pool is not offered: its ledger counts only its equity
              trades, so an option trade charged to it would spend the same rupees twice
    skip      the trade's max loss -- the payoff's loss at expiry at the fill prices plus the opening charges -- above
              that spare cash; no fresh chain, a leg not priced from it or not traded; a playbook position still open
              (one at a time)
    fill      options_paper.place_multileg, the W40 paper strategy book: chain mid -/+ slippage_bps, statutory fees,
              its margin approximation, all legs or none -- as strategy AFTER_FALL, in paper_option_strategy_position
              / _leg / _trade, and _mark on every day it is held. This playbook's switch opens the book for its own
              trades only: options.enabled still governs the owner's manual option orders and the W40 overlays
    exit      at 15:15 on the 5th session after the entry (hold_sessions), or at 15:15 on the expiry day if that comes
              first: options_paper.close_multileg. A position whose expiry passed without a run is settled at
              intrinsic value (options_paper.settle_strategy_positions, this strategy's positions only)
    log       paper_option_after_fall_log, one row per decision: NO_FALL, SKIPPED (and why), OPENED, HELD (the day's
              mark), CLOSED, SETTLED, EXIT_FAILED, DRY_RUN -- with NIFTY and India VIX (level, previous close,
              change), the regime, template, expiry, legs with their |delta| and fill prices, max loss and profit,
              and the spare cash the max loss was checked against
    trial     trial(conn): the playbook's trades by regime against the backtest (calm bull put spread +Rs 642 a lot,
              68 % wins; panic bear put spread +Rs 1,123 a lot, 44 % wins), for the 3-month paper trial

    python -m strategy.after_fall_options status            # the switch, the open position, the last decisions
    python -m strategy.after_fall_options trial             # the paper trial against the backtest
    python -m strategy.after_fall_options run --dry-run     # today's decision now; no trade, no log row
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

log = logging.getLogger("atip.after_fall")

CONFIG_PATH = Path("atip_data") / "config.json"
KEY = "after_fall_options"
DEFAULTS = {"enabled": False, "fall_pct": 1.16, "panic_vix_pct": 10.0, "calm_template": "bull_put_spread",
            "panic_template": "bear_put_spread", "target_days": 14, "hold_sessions": 5, "lots": 1,
            "respect_cash_buffer": True}
STRATEGY_ID = "AFTER_FALL"
VERSION = "1.0 (market-fall study 14 Dec 2026, section 4B)"
SYMBOL, UNDERLYING = "NIFTY50", "NIFTY"
CALM, PANIC = "CALM", "PANIC"
# The backtest the paper trial is compared with (REPORT.md section 4B: 14-day options at the close of a fall day,
# out after 5 sessions, Rs per lot after costs; trades from 2017)
BACKTEST = {CALM: {"template": "bull_put_spread", "avg_pnl_per_lot": 642, "win_pct": 68.0, "fall_days": 123},
            PANIC: {"template": "bear_put_spread", "avg_pnl_per_lot": 1123, "win_pct": 44.0, "fall_days": 57}}
TABLE = "paper_option_after_fall_log"
DDL = (f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    log_id TEXT PRIMARY KEY, session_date DATE NOT NULL, at TIMESTAMP NOT NULL, action TEXT NOT NULL, regime TEXT,
    template TEXT, nifty REAL, nifty_prev_close REAL, nifty_chg_pct REAL, vix REAL, vix_prev_close REAL,
    vix_chg_pct REAL, expiry DATE, days_to_expiry INTEGER, lots INTEGER, lot_size INTEGER, legs_json TEXT,
    net_premium REAL, max_loss REAL, max_profit REAL, spare_cash REAL, position_id TEXT, realized_pnl REAL,
    price_source TEXT, reason TEXT, detail_json TEXT)""",
       f"CREATE INDEX IF NOT EXISTS idx_after_fall_log_date ON {TABLE}(session_date)")
COLUMNS = ("log_id", "session_date", "at", "action", "regime", "template", "nifty", "nifty_prev_close",
           "nifty_chg_pct", "vix", "vix_prev_close", "vix_chg_pct", "expiry", "days_to_expiry", "lots", "lot_size",
           "legs_json", "net_premium", "max_loss", "max_profit", "spare_cash", "position_id", "realized_pnl",
           "price_source", "reason", "detail_json")


# -- settings, tables ---------------------------------------------------------------------------------

def settings() -> dict:
    """config.json "after_fall_options" over DEFAULTS. Off unless enabled is exactly true; a bad figure raises."""
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get(KEY) or {}
    except Exception:
        raw = {}
    out = dict(DEFAULTS)
    out.update({k: raw[k] for k in DEFAULTS if k in raw and raw[k] is not None})
    out["enabled"] = out["enabled"] is True
    out["respect_cash_buffer"] = out["respect_cash_buffer"] is not False
    for k in ("fall_pct", "panic_vix_pct"):
        out[k] = float(out[k])
        if out[k] <= 0:
            raise ValueError(f"{KEY}.{k} must be above 0")
    for k in ("target_days", "hold_sessions", "lots"):
        out[k] = int(out[k])
        if out[k] < 1:
            raise ValueError(f"{KEY}.{k} must be at least 1")
    from quant.options_strategy import DELTA_LEGS
    for k in ("calm_template", "panic_template"):
        out[k] = str(out[k] or "")
        if out[k] and out[k] not in DELTA_LEGS:
            raise ValueError(f"{KEY}.{k}: {out[k]!r} is not an options-builder template")
    if not out["calm_template"]:
        raise ValueError(f"{KEY}.calm_template is required")
    return out


def book_settings() -> dict:
    """The paper options book's settings with this playbook's switch standing in for options.enabled."""
    from execution.options_paper import settings as book
    return {**book(), "enabled": True}


def ensure_tables(conn) -> None:
    from execution.options_paper import ensure_tables as book_tables
    book_tables(conn)
    for ddl in DDL:
        conn.execute(ddl)


def _d(x) -> date:
    if isinstance(x, datetime):
        return x.date()
    return x if isinstance(x, date) else date.fromisoformat(str(x)[:10])


def _f(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and v > 0 else None


def trading_day(d: date) -> bool:
    from utils.trading_calendar import is_trading_day
    return is_trading_day(d)


def prev_session(d: date) -> date:
    from utils.trading_calendar import last_trading_day
    return last_trading_day(_d(d) - timedelta(days=1))


# -- market data (each one replaceable in a test) -------------------------------------------------------

def index_quotes() -> dict:
    """{"nifty50": {ltp, prev_close}, "india_vix": {ltp, prev_close}} from Dhan IDX_I now; {} when Dhan has none."""
    from data.dhan import fetch_index_quotes
    df = fetch_index_quotes(["nifty50", "india_vix"])
    if df is None or getattr(df, "empty", True):
        return {}
    return {r["index"]: r for r in df.to_dict("records")}


def listed_expiries(conn, today: date) -> list:
    """NIFTY's listed expiries from Dhan, else the expiries of the chain ATIP has stored."""
    try:
        from data.derivatives_store import dhan_expiries
        from data.dhan import get_dhan_client
        dhan, _ = get_dhan_client()
        out = dhan_expiries(UNDERLYING, dhan, today)
        if out:
            return out
    except Exception as e:
        log.warning(f"  after-fall: Dhan expiry list unavailable ({e}); using the stored chain's expiries")
    from data.derivatives_store import chain_on
    return chain_on(conn, UNDERLYING, today)["expiries"]


def take_snapshot(conn, expiries) -> str | None:
    """A NIFTY chain snapshot now: the regular nearest expiries plus `expiries`. Returns what went wrong, or None."""
    try:
        from data.derivatives_store import snapshot_option_chain
        r = snapshot_option_chain(UNDERLYING, conn=conn, extra_expiries=sorted({str(e)[:10] for e in expiries}))
    except Exception as e:
        return f"chain snapshot failed: {e}"
    return None if r.get("status") == "SUCCESS" else f"chain snapshot {r.get('status')} {r.get('note') or ''}".strip()


def _stored_close(conn, symbol: str, d: date):
    try:
        r = conn.execute("SELECT close FROM prices_daily WHERE symbol=? AND date=? AND close>0",
                         (symbol, str(d))).fetchone()
    except Exception:
        return None
    return float(r[0]) if r else None


def market(conn, today: date, quotes: dict | None = None) -> dict:
    """NIFTY and India VIX now against their previous closes (Dhan's, else the stored session close)."""
    if quotes is None:
        try:
            quotes = index_quotes()
        except Exception as e:
            log.warning(f"  after-fall: index quotes failed ({e})")
            quotes = {}
    prev = prev_session(today)
    n, v = quotes.get("nifty50") or {}, quotes.get("india_vix") or {}
    nifty, vix = _f(n.get("ltp")), _f(v.get("ltp"))
    npc, src = _f(n.get("prev_close")), "Dhan IDX_I"
    if npc is None:
        npc, src = _stored_close(conn, SYMBOL, prev), f"Dhan IDX_I; previous close stored {prev}"
    vpc = _f(v.get("prev_close"))
    if vpc is None:
        try:
            from scores.engine import get_vix
            vpc = get_vix(prev, conn)
        except Exception:
            vpc = None
    return {"nifty": nifty, "nifty_prev_close": npc, "vix": vix, "vix_prev_close": vpc,
            "nifty_chg_pct": round((nifty / npc - 1) * 100, 3) if nifty and npc else None,
            "vix_chg_pct": round((vix / vpc - 1) * 100, 2) if vix and vpc else None, "source": src,
            "prev_session": str(prev)}


def regime(m: dict, s: dict) -> str | None:
    """CALM / PANIC on a fall day, None on any other (the caller checks the NIFTY change exists)."""
    if m.get("nifty_chg_pct") is None or m["nifty_chg_pct"] > -s["fall_pct"]:
        return None
    if m.get("vix_chg_pct") is None:
        return "UNKNOWN"
    return CALM if m["vix_chg_pct"] < s["panic_vix_pct"] else PANIC


def pick_expiry(expiries, today: date, target_days: int = 14) -> str | None:
    """The listed expiry after today nearest target_days calendar days out; a tie takes the later one."""
    later = sorted({str(e)[:10] for e in expiries or () if _d(e) > _d(today)})
    if not later:
        return None
    return min(later, key=lambda e: (abs((_d(e) - _d(today)).days - int(target_days)), -_d(e).toordinal()))


def spare_cash(conn, s: dict) -> dict:
    """The paper cash this playbook may risk: the paper balance less every session's own cash, and less the capital
    plan's buffer while respect_cash_buffer (and config.json has a plan block)."""
    from orders import sessions as SS
    sp = SS.spare_paper_cash(conn)
    out = {"spare": sp["spare"], "paper_balance": sp["paper_balance"], "sessions_cash": sp["sessions_cash"],
           "buffer": 0.0, "pool": "paper cash outside the sessions"}
    if s["respect_cash_buffer"]:
        from orders import capital_plan
        cp = capital_plan.configured()
        if cp:
            h = capital_plan.headroom(conn, cp)
            out.update(spare=h["headroom"], buffer=h["buffer"],
                       pool=f"paper cash outside the sessions above the {cp['cash_buffer_pct']:g} % cash buffer")
    return out


# -- the decision log ---------------------------------------------------------------------------------

def _new_id() -> str:
    return "AF" + uuid.uuid4().hex[:14].upper()


def _row(today: date, now: datetime, action: str, m: dict | None = None, **kw) -> dict:
    r = {c: None for c in COLUMNS}
    r.update(log_id=_new_id(), session_date=str(today), at=now.strftime("%Y-%m-%d %H:%M:%S"), action=action)
    if m:
        r.update({k: m.get(k) for k in ("nifty", "nifty_prev_close", "nifty_chg_pct", "vix", "vix_prev_close",
                                        "vix_chg_pct")})
    r.update({k: v for k, v in kw.items() if k in r})
    return r


def _store(conn, r: dict) -> None:
    conn.execute(f"INSERT INTO {TABLE} ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
                 tuple(r[c] for c in COLUMNS))
    conn.commit()


def _notify(r: dict) -> None:
    """One short Telegram line for what the owner would want to know (after the row is committed)."""
    if r["action"] not in ("OPENED", "CLOSED", "SETTLED", "EXIT_FAILED") and not (
            r["action"] == "SKIPPED" and r.get("regime") and not str(r.get("reason")).startswith("already opened")):
        return
    what = {"OPENED": f"opened {r['template']} {r['expiry']}, max loss Rs {r['max_loss'] or 0:,.0f}",
            "CLOSED": f"closed {r['position_id']}: Rs {r['realized_pnl'] or 0:+,.0f}",
            "SETTLED": f"settled {r['position_id']} at expiry: Rs {r['realized_pnl'] or 0:+,.0f}",
            "EXIT_FAILED": f"could not close {r['position_id']}: {r['reason']}",
            "SKIPPED": f"no trade: {r['reason']}"}[r["action"]]
    head = (f"NIFTY {r['nifty_chg_pct']:+.2f} %, VIX {r['vix_chg_pct']:+.1f} % ({r['regime']}). "
            if r.get("nifty_chg_pct") is not None and r.get("vix_chg_pct") is not None else "")
    try:
        from alerts.telegram import notify
        notify(f"<b>After-fall options (paper)</b>\n{head}{what}", category="after_fall", severity="info",
               key=f"after_fall_{r['log_id']}")
    except Exception as e:
        log.warning(f"  after-fall alert: {e}")


# -- one run ------------------------------------------------------------------------------------------

def _from_snapshot(q) -> bool:
    return bool(q) and str(q.get("source") or "").startswith("option chain")


def _manage(conn, today, now, s, bs, ch, dry_run) -> list:
    """Exit or mark every open AFTER_FALL position."""
    from execution import options_paper as O
    rows = []
    positions = O.open_positions(conn, STRATEGY_ID)
    expired = [p for p in positions if _d(p["expiry"]) < today]
    if expired and not dry_run:            # missed its expiry-day run: intrinsic value from the expiry day's close
        O.settle_strategy_positions(conn, today - timedelta(days=1), bs, strategy_id=STRATEGY_ID)
    for pos in positions:
        exp, pid = _d(pos["expiry"]), pos["position_id"]
        held = O.sessions_behind(_d(pos["opened_at"]), today)
        base = dict(template=pos["template"], expiry=str(exp), days_to_expiry=(exp - today).days, lots=pos["lots"],
                    lot_size=pos["lot_size"], position_id=pid)
        if exp < today:
            if dry_run:
                rows.append(_row(today, now, "DRY_RUN", reason=f"would settle {pid} at intrinsic (expired {exp})",
                                 **base))
                continue
            p = O.get_position(conn, pid)
            if p["status"] == "SETTLED":
                rows.append(_row(today, now, "SETTLED", realized_pnl=p["realized_pnl"],
                                 reason=f"expired {exp} without a 15:15 close: settled at intrinsic value",
                                 price_source=(p["legs"][0].get("exit_source") if p["legs"] else None), **base))
            else:
                rows.append(_row(today, now, "EXIT_FAILED", reason=f"expired {exp}: no NIFTY close stored for the "
                                 "expiry day yet; settles on a later run", **base))
            continue
        due = ("HOLD_SESSIONS", f"{held} sessions held (hold_sessions {s['hold_sessions']})") \
            if held >= s["hold_sessions"] else ("EXPIRY_DAY", f"expiry day {exp}") if exp <= today else None
        legs_fresh = all(_from_snapshot(ch["quotes"].get((str(l["expiry"])[:10], float(l["strike"]),
                                                          l["option_type"]))) for l in pos["legs"])
        src = ch.get("source") if legs_fresh else f"{ch.get('source')} (not every leg in the 15:15 chain)"
        if not due:
            mk = O.mark_position(conn, pos, today, chain=ch)
            if not dry_run:
                conn.execute("INSERT OR REPLACE INTO paper_option_strategy_mark (position_id,date,strategy_id,spot,"
                             "liq_value,unrealized,complete,exit_signal,source,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (pid, str(today), STRATEGY_ID, mk["spot"], mk["liq_value"], mk["unrealized"],
                              int(mk["complete"]), None, mk["source"], now))
                if mk["complete"]:
                    conn.execute("UPDATE paper_option_strategy_position SET unrealized=?, liq_value=?, last_mark_date=? "
                                 "WHERE position_id=?", (mk["unrealized"], mk["liq_value"], str(today), pid))
                conn.commit()
            rows.append(_row(today, now, "DRY_RUN" if dry_run else "HELD", realized_pnl=None, price_source=src,
                             reason=f"session {held} of {s['hold_sessions']}; unrealised "
                                    + (f"Rs {mk['unrealized']:+,.0f}" if mk["complete"] else "unknown (a leg unpriced)"),
                             detail_json=json.dumps({"unrealized": mk["unrealized"], "liq_value": mk["liq_value"]}),
                             **base))
            continue
        if dry_run:
            rows.append(_row(today, now, "DRY_RUN", reason=f"would close {pid}: {due[1]}", price_source=src, **base))
            continue
        r = O.close_multileg(conn, pid, order_id=f"{STRATEGY_ID}-{today}", reason=due[0], s=bs)
        if r["status"] == "FILLED":
            p = O.get_position(conn, pid)
            rows.append(_row(today, now, "CLOSED", realized_pnl=p["realized_pnl"], price_source=src,
                             reason=f"{due[1]}: {r['message']}", **base))
        else:
            rows.append(_row(today, now, "EXIT_FAILED", reason=f"{due[1]}: {r['message']}", price_source=src, **base))
    return rows


def _enter(conn, today, now, s, bs, m, rg, ch, expiry, snap_note, dry_run) -> dict:
    """Today's entry decision on a fall day (rg = CALM / PANIC / UNKNOWN)."""
    from execution import options_paper as O
    from quant.options_strategy import StrategyError, build

    def skip(reason, **kw):
        return _row(today, now, "SKIPPED", m, regime=rg, reason=reason, **kw)

    if rg == "UNKNOWN":
        return skip("no India VIX change (live or stored): calm or panic cannot be told")
    template = s["calm_template"] if rg == CALM else s["panic_template"]
    if not template:
        return skip("panic fall: panic_template is empty, so the playbook stays out")
    kw = {"template": template}
    held = O.open_positions(conn, STRATEGY_ID)
    if held:
        return skip(f"{held[0]['position_id']} ({held[0]['template']}, opened {str(held[0]['opened_at'])[:10]}) is "
                    "still open: one position at a time", **kw)
    if not expiry:
        return skip("no listed NIFTY expiry after today", **kw)
    kw.update(expiry=expiry, days_to_expiry=(_d(expiry) - today).days, lots=s["lots"])
    if not ch.get("snapshot_ts"):
        return skip(f"no NIFTY chain from the last {bs['max_quote_age_minutes']} minutes"
                    + (f" ({snap_note})" if snap_note else "") + ": no trade on yesterday's prices", **kw)
    spot = m.get("nifty") or _f(ch.get("spot"))
    try:
        legs = build(template, spot, expiry, symbol=UNDERLYING, method="delta", quotes=ch["quotes"], as_of=today)
    except StrategyError as e:
        return skip(f"the builder could not make {template}: {e}", **kw)
    priced, problems = [], []
    for l in legs:
        key = (str(l["expiry"])[:10], float(l["strike"]), l["kind"])
        label = f"{l['side']} {l['strike']:g} {l['kind']} {l['expiry']}"
        if not _from_snapshot(ch["quotes"].get(key)):
            problems.append(f"{label} not in the 15:15 chain")
            continue
        q = O.leg_quote(conn, UNDERLYING, l["expiry"], l["strike"], l["kind"], l["side"], bs, chain=ch)
        if not q["traded"]:
            problems.append(f"{label} not traded (no volume or OI)")
            continue
        priced.append({"option_type": l["kind"], "side": l["side"], "strike": float(l["strike"]),
                       "expiry": str(l["expiry"])[:10], "price": q["price"], "mid": q["mid"], "iv": q["iv"],
                       "lot_size": q["lot_size"], "pick": l.get("pick"), "source": q["source"]})
    kw["legs_json"] = json.dumps(priced or [{"side": l["side"], "strike": l["strike"], "kind": l["kind"],
                                            "pick": l.get("pick")} for l in legs])
    if problems:
        return skip("; ".join(problems), **kw)
    L = next((int(p["lot_size"]) for p in priced if p.get("lot_size")), None) or (
        int(ch["lot_size"]) if ch.get("lot_size") else None)
    if not L:
        return skip("NIFTY lot size unknown (no F&O bhavcopy stored)", **kw)
    mt = O.structure_metrics(priced, spot, L, s["lots"], s=bs, as_of=today)
    max_loss = round(float(mt["risk_amount"]) + float(mt["fees"]), 2)
    sp = spare_cash(conn, s)
    kw.update(lot_size=L, net_premium=mt["net_premium"], max_loss=max_loss, max_profit=mt["max_profit"],
              spare_cash=sp["spare"], price_source=ch.get("source"),
              detail_json=json.dumps({"metrics": {k: mt[k] for k in ("risk_amount", "fees", "margin", "cash_needed",
                                                                     "breakevens", "pop_pct", "debit", "credit")},
                                      "pool": sp, "spot": spot, "nifty_source": m.get("source")}, default=str))
    if mt["refused"]:
        return skip(mt["refused"], **kw)
    if max_loss > sp["spare"]:
        return skip(f"max loss Rs {max_loss:,.0f} is more than the Rs {sp['spare']:,.0f} of {sp['pool']}", **kw)
    if dry_run:
        return _row(today, now, "DRY_RUN", m, regime=rg, reason=f"would open {template} {expiry}", **kw)
    order_id = _new_id()
    plan = {"action": "OPTION_OPEN", "symbol": SYMBOL, "underlying": UNDERLYING, "template": template,
            "expiry": expiry, "lots": s["lots"], "legs": [{k: p[k] for k in ("option_type", "side", "strike", "expiry")}
                                                         for p in priced],
            "exits": {"hold_sessions": s["hold_sessions"], "rule": "after-fall playbook: 15:15 on the 5th session "
                                                                   "or the expiry day"}}
    r = O.place_multileg(conn, {"order_id": order_id, "strategy_id": STRATEGY_ID, "strategy_version": VERSION,
                                "quantity": s["lots"], "reference_price": spot}, plan, s=bs)
    if r["status"] != "FILLED":
        return skip(f"the paper options book refused: {r['message']}", **kw)
    kw.update(net_premium=r["metrics"]["net_premium"],
              max_loss=round(float(r["metrics"]["risk_amount"]) + float(r["metrics"]["fees"]), 2))
    return _row(today, now, "OPENED", m, regime=rg, position_id=r["position_id"], reason=r["message"], **kw)


def run(conn=None, now: datetime | None = None, quotes: dict | None = None, dry_run: bool = False) -> dict:
    """The 15:15 decision: exits and marks first (a position closed today frees its cash), then today's entry.
    dry_run: everything worked out, nothing traded or logged (a chain snapshot is still taken)."""
    s = settings()
    if not s["enabled"] and not dry_run:
        return {"status": "SKIPPED", "rows": 0, "reason": f"off (config.json {KEY}.enabled)"}
    from ops.role import is_viewer
    if is_viewer():
        return {"status": "SKIPPED", "rows": 0, "reason": "viewer copy: the playbook runs on the trader only"}
    from orders.sessions import _paper
    if not _paper():
        return {"status": "SKIPPED", "rows": 0, "reason": "PAPER only: broker_env is not PAPER"}
    now = now or datetime.now()
    today = now.date()
    if not trading_day(today):
        return {"status": "SKIPPED", "rows": 0, "reason": f"{today} is not a trading day"}
    from db.schema import get_connection
    own = conn is None
    conn = conn or get_connection()
    try:
        ensure_tables(conn)
        conn.commit()
        from execution import options_paper as O
        bs = book_settings()
        m = market(conn, today, quotes)
        rows = []
        positions = O.open_positions(conn, STRATEGY_ID)
        rg = regime(m, s) if m.get("nifty") and m.get("nifty_prev_close") else None
        opened_today = conn.execute(f"SELECT position_id FROM {TABLE} WHERE session_date=? AND action='OPENED'",
                                    (str(today),)).fetchone()
        template = {CALM: s["calm_template"], PANIC: s["panic_template"]}.get(rg)
        want_entry = bool(template) and not opened_today          # a chain is needed only for a trade it may make
        expiry, note = None, None
        if positions or want_entry:
            if want_entry:
                expiry = pick_expiry(listed_expiries(conn, today), today, s["target_days"])
            extra = {str(p["expiry"])[:10] for p in positions if _d(p["expiry"]) >= today} | ({expiry} if expiry else set())
            note = take_snapshot(conn, extra) if extra else None
        ch = O.chain_for_fill(conn, UNDERLYING, bs) if (positions or want_entry) else {"quotes": {}}
        rows += _manage(conn, today, now, s, bs, ch, dry_run) if positions else []
        if m.get("nifty") is None or m.get("nifty_prev_close") is None:
            rows.append(_row(today, now, "SKIPPED", m, reason="no live NIFTY quote or previous close: the fall "
                                                                "cannot be measured"))
        elif rg is None:
            rows.append(_row(today, now, "NO_FALL", m, reason=f"NIFTY {m['nifty_chg_pct']:+.2f} % (the rule needs "
                                                              f"-{s['fall_pct']:g} % or lower)"))
        elif opened_today:
            rows.append(_row(today, now, "SKIPPED", m, regime=rg, reason=f"already opened {opened_today[0]} today"))
        else:
            rows.append(_enter(conn, today, now, s, bs, m, rg, ch, expiry, note, dry_run))
        if dry_run:
            return {"status": "DRY_RUN", "rows": 0, "decisions": rows, "market": m}
        for r in rows:
            _store(conn, r)
        for r in rows:
            _notify(r)
        acts = [r["action"] for r in rows]
        return {"status": "SUCCESS", "rows": len(rows), "actions": acts, "market": m,
                "reason": "; ".join(f"{r['action']}: {r['reason']}" for r in rows)[:500]}
    finally:
        if own:
            conn.close()


# -- reading it back ----------------------------------------------------------------------------------

def decisions(conn, limit: int = 30) -> list:
    ensure_tables(conn)
    return [dict(r) for r in conn.execute(f"SELECT * FROM {TABLE} ORDER BY at DESC, log_id LIMIT ?", (int(limit),))]


def trial(conn) -> dict:
    """The paper trial against the backtest: fall days seen, what was done on each, and the closed trades by regime
    (P&L per lot after every charge -- realized_pnl carries the opening and closing fees, as the backtest did)."""
    from execution import options_paper as O
    ensure_tables(conn)
    entry = [dict(r) for r in conn.execute(f"SELECT * FROM {TABLE} WHERE regime IS NOT NULL ORDER BY at")]
    regime_of = {r["position_id"]: r["regime"] for r in entry if r["action"] == "OPENED"}
    days = sorted({str(r["session_date"])[:10] for r in entry})
    skipped = {}
    for r in entry:
        if r["action"] == "SKIPPED":
            skipped[r["reason"]] = skipped.get(r["reason"], 0) + 1
    out = {"fall_days": len(days), "opened": len(regime_of), "skipped": skipped, "by_regime": {}}
    positions = O.strategy_positions(conn, STRATEGY_ID, limit=10000)
    for rg in (CALM, PANIC):
        mine = [p for p in positions if regime_of.get(p["position_id"]) == rg]
        done = [p for p in mine if p["status"] in ("CLOSED", "SETTLED")]
        per_lot = [float(p["realized_pnl"]) / max(1, int(p["lots"])) for p in done]
        bt = BACKTEST[rg]
        avg = round(sum(per_lot) / len(per_lot), 2) if per_lot else None
        win = round(100.0 * sum(1 for x in per_lot if x > 0) / len(per_lot), 1) if per_lot else None
        out["by_regime"][rg] = {
            "fall_days": len({str(r["session_date"])[:10] for r in entry if r["regime"] == rg}),
            "trades": len(mine), "closed": len(done), "open": len(mine) - len(done), "avg_pnl_per_lot": avg,
            "win_pct": win, "total": round(sum(float(p["realized_pnl"]) for p in done), 2),
            "worst": round(min(per_lot), 2) if per_lot else None, "best": round(max(per_lot), 2) if per_lot else None,
            "backtest": bt, "avg_vs_backtest": round(avg - bt["avg_pnl_per_lot"], 2) if avg is not None else None,
            "win_pct_vs_backtest": round(win - bt["win_pct"], 1) if win is not None else None}
    return out


def status(conn) -> dict:
    from execution import options_paper as O
    ensure_tables(conn)
    try:
        s = settings()
    except ValueError as e:
        return {"error": str(e)}
    return {"settings": s, "open": O.open_positions(conn, STRATEGY_ID), "last": decisions(conn, 10)}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m strategy.after_fall_options", description=__doc__.split("\n")[1])
    ap.add_argument("command", choices=("status", "trial", "run"))
    ap.add_argument("--dry-run", action="store_true", help="run: work today's decision out, trade and log nothing")
    a = ap.parse_args(argv)
    from db.schema import get_connection
    conn = get_connection()
    try:
        if a.command == "status":
            out = status(conn)
        elif a.command == "trial":
            out = trial(conn)
        else:
            if not a.dry_run:
                from ops.role import refuse
                refuse("After-fall options run")
            out = run(conn, dry_run=a.dry_run)
    finally:
        conn.close()
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
