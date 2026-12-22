"""
Cash parking (owner 22 Dec 2026: "use idle cash to increase profit" -> "Build Phase 1"). PAPER only.

The paper cash no strategy can use is parked in a growth-type liquid ETF, so it earns the overnight rate instead of
nothing (study: ATIP/win-rate-70-study-2026-12-22/idle-cash.md -- on the T1 book it added about 29 % to the profit and
made the worst fall smaller). A growth-type ETF (LIQUIDCASE by default) is used because its price rises every day, so
the paper book shows the yield; a dividend-type one (LIQUIDBEES) stays at Rs 1,000 and the paper book would show 0 %.

What may be parked -- never a session's money, never the reserves:
    parkable = spare paper cash (orders/sessions.spare_paper_cash: no session owns it)
             - the capital plan's cash buffer (orders/capital_plan.py, 10 % of the paper pool, when configured)
             - keep (default Rs 25,000: the after-fall options playbook risks the cash above the buffer,
               strategy/after_fall_options.spare_cash, so its next position stays fundable)
Rank-fill sessions whose buying was stopped (owner 21 / 22 Dec 2026) hand their money back once they are flat:
`retire_when_flat` names them, and the daily run ends each one's pool (orders/sessions.end_pool) when it holds no
trade, waits for no entry and has auto-pick off. Its cash then is spare and is parked on the same run.

Orders go through the normal path (orders/broker.place_buy_order / place_sell_order: the kill switch, the risk limits,
order_log), MARKET, CNC, tagged ATIP-PARK and split under the account's max_order_value. They are nobody's session
trades: no session's ledger, cycle or win rate includes them, and the P&L page keeps the parking trip out of its
win rate (portfolio/paper_report.py). The parked money is still in the paper book's equity, at its mark.

config.json:
    "cash_parking": {"enabled": false,              # the daily run; the CLI works either way (PAPER only)
                     "symbol": "LIQUIDCASE",
                     "keep": 25000,                  # rupees above the buffer left in cash
                     "min_order": 5000,              # smaller amounts wait for the next run
                     "max_order": 95000,             # one order at most this much (max_order_value is 1,00,000)
                     "retire_when_flat": [],         # e.g. ["S1","S5","S6","S7","S8","S9","S13"]
                     "sweep_sessions": false}        # Phase 2: park the sessions' idle cash too

Daily run 15:20 IST on market days (pipeline/scheduler.py), after the 15:15 after-fall playbook.

Phase 2 (owner 22 Dec 2026, "Build Phase 2"): `sweep_sessions` true parks every rupee of cash in hand above `keep`,
the sessions' idle cash (the T1 retest sessions sit in cash ~75 % of the time) and the capital plan's buffer
included. Parked money is cash to every reader (orders/sessions.spare_paper_cash counts it at its mark), and
ensure_cash() sells just enough of it when the cash in hand is short of a buy, so a session never finds less money
than its own book says it has. It is called twice on the way: by orders/broker before its funds check (the buy's
estimate, or the price its trigger fired at), and by the paper broker at the fill, where the exact cost is known
(an entry that reached the broker with no estimate). A session's ledger, sizing and win
rate are untouched: the parking income is the account's, shown on its own line. `keep` stays in cash for the
after-fall options book (execution/options_paper.py pays from the cash in hand and is not routed through the broker).
Without sweep_sessions only the spare cash is parked (Phase 1); ensure_cash still sells if a buy ever finds the cash
short while something is parked.

CLI (dry run unless --ack):
    python -m orders.cash_parking status
    python -m orders.cash_parking park [--amount N] [--ack]
    python -m orders.cash_parking unpark (--amount N | --all) [--ack]
    python -m orders.cash_parking run [--ack]          # what the daily run does
"""
from __future__ import annotations

import json
import logging
import math
import uuid
from datetime import datetime
from pathlib import Path

log = logging.getLogger("atip.cash_parking")

CONFIG_PATH = Path("atip_data") / "config.json"
KEY = "cash_parking"
TAG = "ATIP-PARK"
DEFAULTS = {"enabled": False, "symbol": "LIQUIDCASE", "keep": 25000.0, "min_order": 5000.0, "max_order": 95000.0,
            "retire_when_flat": [], "sweep_sessions": False}
MAX_ORDERS_PER_RUN = 10
PRICE_MARGIN = 1.003            # paper slippage (5 bps) + tick rounding + buy charges, so a buy never spends more


def settings() -> dict:
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get(KEY) or {}
    except Exception:
        raw = {}
    out = dict(DEFAULTS)
    out.update({k: v for k, v in raw.items() if not str(k).startswith("_")})
    for k in ("enabled", "sweep_sessions"):
        out[k] = out[k] is True or str(out[k]).strip().lower() in ("1", "true", "on", "yes")
    out["symbol"] = str(out["symbol"] or "").strip().upper()
    if not out["symbol"]:
        raise ValueError(f"{KEY}.symbol is empty")
    for k in ("keep", "min_order", "max_order"):
        try:
            out[k] = float(out[k])
        except (TypeError, ValueError):
            raise ValueError(f"{KEY}.{k} must be a number of rupees, got {out[k]!r}")
        if out[k] < 0:
            raise ValueError(f"{KEY}.{k} cannot be negative")
    if out["max_order"] < out["min_order"] or out["max_order"] <= 0:
        raise ValueError(f"{KEY}.max_order must be above 0 and at least min_order")
    ids = out["retire_when_flat"] or []
    if isinstance(ids, str):
        ids = [x for x in ids.replace(" ", "").split(",") if x]
    out["retire_when_flat"] = [str(x).upper() for x in ids]
    return out


def ensure_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cash_parking_log (
            id        TEXT PRIMARY KEY,
            at        TEXT,
            action    TEXT,
            symbol    TEXT,
            qty       INTEGER,
            price     REAL,
            amount    REAL,
            status    TEXT,
            order_id  TEXT,
            note      TEXT
        )
    """)
    conn.commit()


def _log(conn, action, status, symbol=None, qty=None, price=None, amount=None, order_id=None, note=None) -> dict:
    row = {"id": "CP" + uuid.uuid4().hex[:14].upper(), "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "action": action, "symbol": symbol, "qty": qty, "price": price,
           "amount": round(float(amount), 2) if amount is not None else None, "status": status,
           "order_id": order_id, "note": note}
    conn.execute("INSERT INTO cash_parking_log (id, at, action, symbol, qty, price, amount, status, order_id, note) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?)", tuple(row.values()))
    conn.commit()
    return row


def _paper() -> bool:
    from orders.environment import PAPER, broker_env
    return broker_env() == PAPER


def _need_paper(what: str):
    from ops.role import refuse
    refuse(what)
    if not _paper():
        raise ValueError("cash parking is PAPER only: broker_env is not PAPER")


# -- the book --------------------------------------------------------------------------------------------------------

def holding(conn, symbol: str | None = None) -> dict:
    """The parked holding from its own fills (paper_order tagged ATIP-PARK), average cost with charges in the cost:
    qty, cost left, realised (after charges), charges, mark, value, unrealised and income (realised + unrealised)."""
    from portfolio.pnl import _table_exists, mark_price
    symbol = symbol or settings()["symbol"]
    qty, cost, realised, charges = 0, 0.0, 0.0, 0.0
    if _table_exists(conn, "paper_order"):
        rows = conn.execute("SELECT transaction_type, filled_qty, fill_price, brokerage, created_at FROM paper_order "
                            "WHERE tag = ? AND symbol = ? AND filled_qty > 0 AND fill_price IS NOT NULL "
                            "ORDER BY created_at", (TAG, symbol)).fetchall()
        for side, q, px, fee, _ in rows:
            q, px, fee = int(q), float(px), float(fee or 0)
            charges += fee
            if side == "BUY":
                qty += q
                cost += q * px + fee
            elif qty > 0:
                sold = min(q, qty)
                avg = cost / qty
                realised += sold * px - fee * sold / q - avg * sold
                cost -= avg * sold
                qty -= sold
    mark = mark_price(conn, symbol) if qty else None
    value = round(qty * mark, 2) if (qty and mark) else (0.0 if not qty else None)
    unreal = round(value - cost, 2) if value is not None and qty else 0.0
    return {"symbol": symbol, "qty": qty, "cost": round(cost, 2), "mark": mark, "value": value,
            "unrealised": unreal, "realised": round(realised, 2), "charges": round(charges, 2),
            "income": round(realised + (unreal or 0.0), 2)}


def parkable(conn, s: dict | None = None) -> dict:
    """How much more may be parked now, never more than the cash in hand less `keep`.
    Phase 1: the spare cash (parked money counted as cash) less the capital plan's buffer less `keep` may sit parked in
    all; what is parked already is taken off. Phase 2 (sweep_sessions): all the cash in hand above `keep`."""
    from orders import capital_plan, sessions
    s = s or settings()
    sp = sessions.spare_paper_cash(conn)
    in_hand, parked = sp["paper_balance"], sp.get("parked", 0.0)
    out = {"cash_in_hand": in_hand, "parked": parked, "spare": sp["spare"], "buffer": 0.0, "keep": s["keep"],
           "over_allocated": sp.get("over_allocated", 0.0), "mode": "sweep" if s["sweep_sessions"] else "spare"}
    cp = capital_plan.configured()
    if cp:
        out["buffer"] = capital_plan.headroom(conn, cp)["buffer"]
    room = in_hand - s["keep"]
    if not s["sweep_sessions"]:
        room = min(room, sp["spare"] - out["buffer"] - s["keep"] - parked)
    out["parkable"] = round(max(0.0, room), 2)
    return out


def status(conn) -> dict:
    s = settings()
    ensure_tables(conn)
    last = [dict(zip(("at", "action", "status", "qty", "price", "amount", "note"), r)) for r in conn.execute(
        "SELECT at, action, status, qty, price, amount, note FROM cash_parking_log ORDER BY at DESC LIMIT 10").fetchall()]
    return {"settings": s, "env_paper": _paper(), "holding": holding(conn, s["symbol"]), "cash": parkable(conn, s),
            "retire": [_retire_state(conn, sid) for sid in s["retire_when_flat"]], "recent": last}


# -- retiring flat sessions -------------------------------------------------------------------------------------------

def _retire_state(conn, sid: str) -> dict:
    from orders import sessions
    try:
        ses = sessions.get_session(conn, sid)
    except Exception as e:
        return {"session": sid, "ready": False, "why": f"unknown session: {e}"}
    if not ses.get("start_capital"):
        return {"session": sid, "ready": False, "done": True, "why": "no cash pool (already ended)"}
    if ses.get("auto_pick"):
        return {"session": sid, "ready": False, "why": "auto-pick is on: it may still buy"}
    if sessions._has_open_trade(conn, sid, ses.get("pool_started_at")):
        return {"session": sid, "ready": False, "why": "holds an open trade"}
    waiting = [r for r in sessions._linked_rules(conn, sid)
               if (r.get("role") or "ENTRY") == "ENTRY" and r.get("status") in ("ACTIVE", "PENDING_CONFIRMATION")]
    if waiting:
        return {"session": sid, "ready": False, "why": f"{len(waiting)} entry order(s) still waiting"}
    cash = float((ses.get("pool") or {}).get("cash") or 0)
    return {"session": sid, "ready": True, "cash": round(cash, 2), "why": "flat: no trade, no waiting entry, auto-pick off"}


def retire_flat(conn, ids=None, ack: bool = False) -> list:
    """End the cash pool of each named session that is flat (orders/sessions.end_pool); its cash becomes spare."""
    from orders import sessions
    _need_paper("Cash parking: end a pool")
    ensure_tables(conn)
    out = []
    for sid in [str(i).upper() for i in (ids if ids is not None else settings()["retire_when_flat"])]:
        st = _retire_state(conn, sid)
        if st.get("ready") and ack:
            sessions.end_pool(conn, sid)
            sessions._event(conn, sid, "NOTE", {"note": "cash parking: pool ended once flat (owner 22 Dec 2026, "
                                                         "idle cash Phase 1); its cash is spare and is parked"})
            conn.commit()
            _log(conn, "RETIRE", "DONE", amount=st.get("cash"), note=f"{sid}: pool ended, Rs {st.get('cash', 0):,.2f} "
                                                                     f"to spare")
            st = {**st, "ended": True}
        out.append(st)
    return out


# -- parking and unparking ------------------------------------------------------------------------------------------

def _price(conn, symbol: str) -> float | None:
    from portfolio.pnl import mark_price
    p = mark_price(conn, symbol)
    return float(p) if p and p > 0 else None


def _fill(conn, order_id) -> tuple[int, float | None, str | None]:
    if not order_id:
        return 0, None, None
    r = conn.execute("SELECT filled_qty, fill_price, status FROM paper_order WHERE order_id = ?", (order_id,)).fetchone()
    return (int(r[0] or 0), (float(r[1]) if r[1] is not None else None), r[2]) if r else (0, None, None)


def _why(r: dict) -> str | None:
    """The refusal text of an order result, whichever key the order path put it under."""
    resp = r.get("response") if isinstance(r.get("response"), dict) else {}
    return r.get("reason") or r.get("message") or r.get("error") or resp.get("remarks") or None


def park(conn, amount: float | None = None, ack: bool = False) -> dict:
    """Buy the parking ETF with up to `amount` (default: all that is parkable), in orders of at most max_order."""
    from orders.broker import place_buy_order
    _need_paper("Cash parking")
    ensure_tables(conn)
    s = settings()
    room = parkable(conn, s)
    want = room["parkable"] if amount is None else min(float(amount), room["parkable"])
    px = _price(conn, s["symbol"])
    plan = {"symbol": s["symbol"], "price": px, "parkable": room["parkable"], "amount": round(want, 2), "cash": room,
            "orders": []}
    if px is None:
        plan["skipped"] = f"no price for {s['symbol']}"
        return plan
    if want < s["min_order"]:
        plan["skipped"] = f"Rs {want:,.2f} parkable is under the Rs {s['min_order']:,.0f} minimum order"
        return plan
    left = want
    for _ in range(MAX_ORDERS_PER_RUN):
        chunk = min(left, s["max_order"])
        qty = int(math.floor(chunk / (px * PRICE_MARGIN)))
        if qty < 1 or qty * px < s["min_order"] * 0.5:
            break
        if not ack:
            plan["orders"].append({"qty": qty, "est_value": round(qty * px, 2), "status": "DRY_RUN"})
            left -= qty * px * PRICE_MARGIN
            if left < s["min_order"]:
                break
            continue
        r = place_buy_order(s["symbol"], qty, order_type="MARKET", product_type="CNC", confirm=True, tag=TAG)
        oid = r.get("order_id")
        fq, fp, pst = _fill(conn, oid)
        row = _log(conn, "PARK", r.get("status"), s["symbol"], fq or qty, fp, (fq * fp) if fp else None, oid,
                   _why(r) or pst)
        plan["orders"].append({"qty": qty, "filled": fq, "price": fp, "status": r.get("status"), "paper": pst,
                               "order_id": oid, "log": row["id"]})
        if r.get("status") != "PLACED" or not fq:
            break                                  # refused, rejected or unfilled: the next run tries again
        left = min(left - fq * fp * PRICE_MARGIN, parkable(conn, s)["parkable"])
        if left < s["min_order"]:
            break
    return plan


def unpark(conn, amount: float | None = None, all_: bool = False, ack: bool = False) -> dict:
    """Sell the parking ETF: about `amount` rupees of it, or all of it."""
    from orders.broker import place_sell_order
    _need_paper("Cash parking")
    ensure_tables(conn)
    s = settings()
    h = holding(conn, s["symbol"])
    px = h["mark"] or _price(conn, s["symbol"])
    if not h["qty"]:
        return {"symbol": s["symbol"], "skipped": "nothing is parked", "orders": []}
    if not all_ and (amount is None or float(amount) <= 0):
        raise ValueError("say how much to take out (--amount) or --all")
    qty = h["qty"] if all_ else min(h["qty"], int(math.ceil(float(amount) / px))) if px else 0
    plan = {"symbol": s["symbol"], "held": h["qty"], "sell_qty": qty, "price": px, "orders": []}
    if qty < 1:
        plan["skipped"] = "nothing to sell"
        return plan
    if not ack:
        plan["orders"].append({"qty": qty, "est_value": round(qty * (px or 0), 2), "status": "DRY_RUN"})
        return plan
    r = place_sell_order(s["symbol"], qty, order_type="MARKET", product_type="CNC", confirm=True, tag=TAG)
    oid = r.get("order_id")
    fq, fp, pst = _fill(conn, oid)
    row = _log(conn, "UNPARK", r.get("status"), s["symbol"], fq or qty, fp, (fq * fp) if fp else None, oid,
               _why(r) or pst)
    plan["orders"].append({"qty": qty, "filled": fq, "price": fp, "status": r.get("status"), "paper": pst,
                           "order_id": oid, "log": row["id"]})
    return plan


RAISE_MARGIN = 1.004            # the buy's fill, slippage and charges over its estimate
RAISE_FLOOR = 100.0
SELL_HAIRCUT = 0.997            # a sale fills under the mark (slippage) and pays charges


def ensure_cash(symbol: str, needed: float) -> dict | None:
    """orders/broker, before a PAPER buy of `symbol` worth `needed`: when the cash in hand is short of it and money is
    parked, sell just enough of the parking ETF first (up to 3 tries, for a partial fill). None when nothing was
    needed. A failure is logged and the buy goes on to the funds check, which refuses it as before."""
    from db.schema import get_connection
    from orders.broker import place_sell_order
    try:
        s = settings()
    except ValueError as e:
        log.warning(f"  cash parking settings unreadable ({e}): nothing raised")
        return None
    if str(symbol or "").upper() == s["symbol"] or not _paper() or not needed or needed <= 0:
        return None
    conn = get_connection()
    try:
        ensure_tables(conn)
        h = holding(conn, s["symbol"])
        if h["qty"] <= 0:
            return None
        want = float(needed) * RAISE_MARGIN + RAISE_FLOOR
        tries = []
        for _ in range(3):
            r0 = conn.execute("SELECT balance FROM paper_account WHERE id = 1").fetchone()
            cash = float(r0[0]) if r0 else 0.0
            h = holding(conn, s["symbol"])
            if cash >= want or h["qty"] <= 0:
                break
            px = h["mark"] or _price(conn, s["symbol"])
            if not px:
                _log(conn, "RAISE", "FAILED", s["symbol"], None, None, want - cash,
                     note=f"no price for {s['symbol']}: Rs {want - cash:,.2f} short for a {symbol} buy")
                break
            units = min(h["qty"], int(math.ceil((want - cash) / (px * SELL_HAIRCUT))))
            r = place_sell_order(s["symbol"], units, order_type="MARKET", product_type="CNC", confirm=True, tag=TAG)
            oid = r.get("order_id")
            fq, fp, pst = _fill(conn, oid)
            _log(conn, "RAISE", r.get("status"), s["symbol"], fq or units, fp, (fq * fp) if fp else None, oid,
                 f"for a {symbol} buy of Rs {float(needed):,.2f}; cash in hand was Rs {cash:,.2f}"
                 + (f" ({_why(r) or pst})" if not fq else ""))
            tries.append({"units": units, "filled": fq, "price": fp, "status": r.get("status")})
            if r.get("status") != "PLACED" or not fq:
                break
        if not tries:
            return None
        r1 = conn.execute("SELECT balance FROM paper_account WHERE id = 1").fetchone()
        return {"symbol": s["symbol"], "for": symbol, "needed": round(float(needed), 2), "orders": tries,
                "cash_after": round(float(r1[0]) if r1 else 0.0, 2)}
    except Exception as e:
        log.warning(f"  cash parking could not raise cash for a {symbol} buy: {e}")
        return None
    finally:
        conn.close()


def run(conn=None, ack: bool = True) -> dict:
    """The daily run: end the pools of flat retired sessions, then park what is parkable."""
    from db.schema import get_connection
    own = conn is None
    conn = conn or get_connection()
    try:
        ensure_tables(conn)
        from orders.risk import halted
        is_halted, why = halted()
        if is_halted:
            return {"status": "SKIPPED", "rows": 0, "reason": f"trading is halted: {why}"}
        retired = retire_flat(conn, ack=ack)
        parked = park(conn, ack=ack)
        filled = sum(o.get("filled") or 0 for o in parked["orders"])
        return {"status": "SUCCESS", "rows": filled, "retired": [r["session"] for r in retired if r.get("ended")],
                "parked": parked, "waiting": {r["session"]: r["why"] for r in retired if not r.get("ready")}}
    finally:
        if own:
            conn.close()


def run_scheduled(trade_date=None) -> dict:
    """pipeline/scheduler.py at 15:20 IST on market days; nothing while cash_parking.enabled is off or not PAPER."""
    s = settings()
    if not s["enabled"]:
        return {"status": "SKIPPED", "rows": 0, "reason": f"{KEY}.enabled is false"}
    if not _paper():
        return {"status": "SKIPPED", "rows": 0, "reason": "broker_env is not PAPER"}
    return run(ack=True)


def _cli():
    import argparse
    from db.schema import get_connection
    ap = argparse.ArgumentParser(prog="python -m orders.cash_parking")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p = sub.add_parser("park")
    p.add_argument("--amount", type=float)
    p.add_argument("--ack", action="store_true")
    u = sub.add_parser("unpark")
    u.add_argument("--amount", type=float)
    u.add_argument("--all", action="store_true")
    u.add_argument("--ack", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--ack", action="store_true")
    a = ap.parse_args()
    conn = get_connection()
    try:
        if a.cmd == "status":
            out = status(conn)
        elif a.cmd == "park":
            out = park(conn, a.amount, ack=a.ack)
        elif a.cmd == "unpark":
            out = unpark(conn, a.amount, all_=a.all, ack=a.ack)
        else:
            out = run(conn, ack=a.ack)
        print(json.dumps(out, indent=2, default=str))
    finally:
        conn.close()


if __name__ == "__main__":
    _cli()
