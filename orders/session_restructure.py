"""
PAPER restructure of 11 Dec 2026 (owner, in the VPS session: "18 sessions x ₹25k (Recommended)").

FROM  10 sessions S1-S10 of Rs 45,000 each: Rs 25,000 start (29 Oct) + a Rs 20,000 top-up (16 Nov, CAP-01..05, the
      SES-03 transfers 1-10), about Rs 55,000 outside the sessions, and arms that buy with 2.5 % of the cash at the stop
      (orders/arms.py, KGF-13) -- about half the cash on a 5 % stop.
TO    18 sessions of Rs 25,000 each and the capital plan's 10 % buffer (about Rs 50,000) left unallocated. Each session
      trades its WHOLE cash, keeps its own profit (CASH_AFTER_CHARGES compounding, max_occurrences 500; nothing pays out)
      and loses at most session_loss_limit_pct (6 %) of its capital a day: Rs 1,500 on Rs 25,000.

THE STEPS (each one can run again: a second run does only what is still left)
    sizing   arms.whole_cash: risk_budget_pct / risk_budget out of every stored arm. Nothing else in an arm changes.
    release  each of S1-S10 sends its net transfers in (the 16 Nov Rs 20,000) back to the unallocated pot by an SES-03
             transfer (accounting/ledger.py). A session that holds a trade may send it out of the free cash it has beside
             that trade (while_open); one whose cash is in its trade -- S5, S8, S9 on 11 Dec -- is skipped and named, and
             releases on a later run, after that trade closes.
    limits   every pool session's daily loss limit (trading_sessions.max_loss_value) = session_loss_limit_pct of its
             capital (start + transfers): Rs 1,500 once released, Rs 2,700 while it still holds Rs 45,000.
    add      S11, S12, ... at Rs 25,000 each from the spare cash, through sessions.add_session -- as many as the headroom
             above the cash buffer pays for (capital_plan.headroom), in the CLONES order, so a run before S5 / S8 / S9 have
             released makes five and the later run the other three. Each copies its source session's stored arm (with
             the new name as its label), exits, floor and universe.

S11-S18 (owner: "clone the best arms, spread evenly"): three of S3 Breakouts (retest K1), three of S4 Swing (retest K4)
and two of S9 Bracket 3/6, interleaved. The retest clones share the one breakout-retest scan with S2, S3, S4 and S10:
auto-pick never gives two sessions the same stock, so the later ones take lower-ranked setups (or wait).

What it never does: touch an open trade or its legs, restart a session's books (start_pool / setup_pools are not used --
they would reset pool_started_at and the history), change a resting buy, or run outside PAPER. The viewer refuses it.

    python -m orders.session_restructure                  # the plan: before, each step, after (writes nothing)
    python -m orders.session_restructure --apply --ack    # do every step that can be done now (PAPER); --run starts
                                                          # the new sessions RUNNING in AUTO with auto-pick on, as S1-S10
    python -m orders.session_restructure --json           # the plan as JSON
    python -m orders.session_restructure --rollback [--ack]   # undo the applies (dry run without --ack)
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime

log = logging.getLogger("atip.session_restructure")

SEED = 25000.0                                  # every session's capital after the restructure
RELEASE_IDS = tuple(f"S{i}" for i in range(1, 11))   # the sessions topped up on 16 Nov
LOSS_LIMIT_PCT = 6.0                            # capital_plan session_loss_limit_pct when the plan block has none
FLOOR_PCT_DEFAULT = 80.0                        # orders/session_engine.py floor_pct
STEPS = ("sizing", "release", "limits", "add")
SETTING = "restructure:2026-12-11"              # session_settings: the last run's summary (JSON)
EVENT = "RESTRUCTURE"
REASON = "restructure 11 Dec 2026 (owner: 18 sessions x Rs 25,000): the 16 Nov top-up back to the unallocated pot"
# The new sessions in the order they are made: S3 / S4 / S9 interleaved, so a run that can pay for only some of them
# still mixes the three arms.
CLONES = (("Breakouts (retest K1) #2", "S3"), ("Swing (retest K4) #2", "S4"), ("Bracket 3/6 #2", "S9"),
          ("Breakouts (retest K1) #3", "S3"), ("Swing (retest K4) #3", "S4"), ("Bracket 3/6 #3", "S9"),
          ("Breakouts (retest K1) #4", "S3"), ("Swing (retest K4) #4", "S4"))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _row(r):
    return dict(r) if hasattr(r, "keys") else r


def _paper() -> bool:
    from orders import sessions
    return sessions._paper()


def _loss_pct() -> float:
    from orders import capital_plan
    cfg = capital_plan.configured()
    v = (cfg or {}).get("session_loss_limit_pct")
    return float(v) if v else LOSS_LIMIT_PCT


def _floor_pct(s: dict) -> float:
    try:
        from orders import session_engine
        return float(s.get("balance_floor_pct") or session_engine.settings()["floor_pct"])
    except Exception:
        return FLOOR_PCT_DEFAULT


def _sid_key(sid) -> int:
    try:
        return int(str(sid).lstrip("S") or 0)
    except ValueError:
        return 10 ** 6


def _existing_clones(conn) -> dict:
    """{clone name: session id} for the CLONES already made (a later run skips them)."""
    names = {n for n, _ in CLONES}
    return {_row(r)["name"]: _row(r)["id"] for r in conn.execute("SELECT id, name FROM trading_sessions").fetchall()
            if _row(r)["name"] in names}


def _limits_warnings(n_sessions: int, loss_each: float) -> list:
    """The account-wide risk limits (config.json risk_limits) that 18 sessions could meet. Read only."""
    try:
        from orders.risk import limits
        lim = limits()
    except Exception:
        return []
    out = []
    if lim.get("max_open_positions") and lim["max_open_positions"] < n_sessions:
        out.append(f"risk_limits.max_open_positions {lim['max_open_positions']:g} is under {n_sessions} sessions holding one "
                   "stock each: the last buys would be refused")
    if lim.get("max_orders_per_day") and lim["max_orders_per_day"] < n_sessions:
        out.append(f"risk_limits.max_orders_per_day {lim['max_orders_per_day']:g} is under one buy for each of "
                   f"{n_sessions} sessions")
    if lim.get("max_daily_loss_value") and lim["max_daily_loss_value"] < n_sessions * loss_each:
        out.append(f"risk_limits.max_daily_loss_value Rs {lim['max_daily_loss_value']:,.0f} stops every buy for the day "
                   f"before all {n_sessions} sessions reach their own Rs {loss_each:,.0f} (they total "
                   f"Rs {n_sessions * loss_each:,.0f}) -- the owner's call, not changed here")
    if lim.get("max_symbol_exposure_value") and lim["max_symbol_exposure_value"] < SEED:
        out.append(f"risk_limits.max_symbol_exposure_value Rs {lim['max_symbol_exposure_value']:,.0f} is under one "
                   f"Rs {SEED:,.0f} whole-cash buy")
    return out


def stranded_retests(conn) -> list:
    """The sessions' resting Kite-retest buys (DUMMY-, orders/algo_gtt.py) with how long they have rested and how far the
    price is above them -- what the optional re-pick switch (algo_gtt.repick_settings) would act on. Read only."""
    from orders import algo_gtt
    try:
        algo_gtt.ensure_table(conn)
        rows = [_row(r) for r in conn.execute("SELECT * FROM algo_dummy_gtt WHERE kind = 'BUY' AND status = 'ACTIVE' "
                                              "ORDER BY created_at").fetchall()]
    except Exception:
        return []
    out = []
    for d in rows:
        px, src = algo_gtt.last_price(conn, d["symbol"])
        buy = float(d.get("trigger_price") or 0)
        out.append({"id": d["id"], "session": d.get("session_id"), "symbol": d["symbol"], "buy": buy,
                    "placed": str(d.get("created_at") or "")[:10], "valid_until": d.get("valid_until"),
                    "rested_days": algo_gtt.rested_sessions(str(d.get("created_at") or "")),
                    "price": px, "price_source": src,
                    "above_pct": round((float(px) / buy - 1) * 100, 2) if px and buy else None})
    return out


def plan(conn) -> dict:
    """Before, each step and after. Writes nothing."""
    from orders import arms, capital_plan, sessions
    if not _paper():
        return {"paper": False, "reason": "broker_env is not PAPER: the restructure is PAPER only", "rows": []}
    pct = _loss_pct()
    ls = [s for s in sessions.list_sessions(conn)["sessions"] if s.get("pool")]
    stored = arms.all_arms(conn)
    rows, releasable = [], 0.0
    for s in ls:
        L = s["pool"]
        sid = s["id"]
        capital, transfers = float(L["capital"]), float(L["transfers"] or 0)
        free = float(L.get("investable_cash", L["cash"]))
        release = round(max(0.0, transfers), 2) if sid in RELEASE_IDS else 0.0
        can = release > 0 and free + 0.005 >= release
        if can:
            releasable += release
        moved = release if can else 0.0
        cap_after = round(capital - moved, 2)
        equity_after = round(float(L["equity"]) - moved, 2)
        floor_after = round(cap_after * _floor_pct(s) / 100, 2)
        a = stored.get(sid) or {}
        rows.append({
            "session": sid, "name": s["name"], "status": s["status"], "mode": s["mode"], "auto_pick": bool(s.get("auto_pick")),
            "start_capital": L["start_capital"], "transfers": round(transfers, 2), "capital": round(capital, 2),
            "cash": L["cash"], "free_cash": round(free, 2), "equity": L["equity"],
            "open": [{"symbol": h["symbol"], "cost": h["cost"], "value": h["value"]} for h in L["open"]],
            "release": release, "release_now": can,
            "release_waits_on": (None if can or not release else
                                 f"its cash is in {', '.join(h['symbol'] for h in L['open']) or 'a trade'} "
                                 f"(Rs {free:,.2f} free of the Rs {release:,.2f}): releases after that trade closes"),
            "capital_after": cap_after, "cash_after": round(float(L["cash"]) - moved, 2), "equity_after": equity_after,
            "loss_limit_before": s.get("max_loss_value"), "loss_limit_after": round(cap_after * pct / 100, 2),
            "engine_floor_after": floor_after,
            "below_floor_after": equity_after < floor_after - 0.005,
            "sizing_before": ("risk budget " + ", ".join(f"{k} {a[k]:g}" for k in arms.SIZING_KEYS if a.get(k) is not None))
            if any(a.get(k) is not None for k in arms.SIZING_KEYS) else "whole cash",
            "sizing_after": "whole cash",
            "next_buy_after": round(float(L["cash"]) - moved + sum(float(h["cost"] or 0) for h in L["open"]), 2)})
    rows.sort(key=lambda r: _sid_key(r["session"]))
    cfg = capital_plan.configured() or dict(capital_plan.DEFAULTS)
    h = capital_plan.headroom(conn, cfg)
    spare_after = round(h["spare"] + releasable, 2)
    headroom_after = round(max(0.0, spare_after - h["buffer"]), 2)
    have = _existing_clones(conn)
    todo = [(n, like) for n, like in CLONES if n not in have]
    fit = min(len(todo), int(math.floor(headroom_after / SEED + 1e-9)))
    if cfg.get("max_session_pct") and SEED > h["max_session"] + 0.005:
        fit = 0                                            # a Rs 25,000 session would pass max_session_pct
    nxt = max([_sid_key(_row(r)["id"]) for r in conn.execute("SELECT id FROM trading_sessions").fetchall()
               if _sid_key(_row(r)["id"]) < 10 ** 6] + [0])
    new = []
    for i, (name, like) in enumerate(todo):
        a = {k: v for k, v in (stored.get(like) or {}).items() if k not in arms.SIZING_KEYS}
        new.append({"id": f"S{nxt + 1 + i}" if i < fit else None, "name": name, "like": like, "capital": SEED,
                    "now": i < fit, "arm": arms.describe({**a, "label": name}) if a else None,
                    "loss_limit": round(SEED * pct / 100, 2)})
    waiting = [r["session"] for r in rows if r["release"] and not r["release_now"]]
    n_after = len(rows) + fit
    sessions_cap_after = round(sum(r["capital_after"] for r in rows) + fit * SEED, 2)
    pool_value = float(h["pool"]["value"] or 0) or 1.0
    return {
        "paper": True, "as_of": _now(), "guard_active": capital_plan.configured() is not None, "seed": SEED,
        "loss_limit_pct": pct, "rows": rows, "existing_clones": have,
        "pool": h["pool"], "buffer": h["buffer"], "buffer_pct": h["buffer_pct"], "max_session": h["max_session"],
        "before": {"sessions": len(rows), "sessions_capital": round(sum(r["capital"] for r in rows), 2),
                   "spare": h["spare"], "headroom": h["headroom"]},
        "release_now": round(releasable, 2), "release_waiting": waiting,
        "new_sessions": new, "new_now": fit, "new_later": len(todo) - fit,
        "after": {"sessions": n_after, "sessions_capital": sessions_cap_after,
                  "spare": round(spare_after - fit * SEED, 2), "headroom": round(headroom_after - fit * SEED, 2),
                  "spare_pct": round((spare_after - fit * SEED) / pool_value * 100, 2)},
        "final": {"sessions": len(rows) + len(todo) if not waiting else None,
                  "note": None if not waiting else f"{', '.join(waiting)} release after their trades close; a later run "
                                                   f"then makes the other {len(todo) - fit} session(s)"},
        "below_floor_after": [r["session"] for r in rows if r["below_floor_after"]],
        "warnings": _limits_warnings(len(rows) + len(todo), round(SEED * pct / 100, 2)),
        "stranded_retests": stranded_retests(conn)}


def apply(conn, ack: bool = False, run: bool = False, steps=None, reason: str = "") -> dict:
    """Do every step that can be done now (or `steps`), PAPER only; ack=True is required. run=True starts each new
    session RUNNING in AUTO with auto-pick on (as S1-S10 run); without it they are made PAUSED in CONFIRM."""
    from ops.role import refuse
    refuse("Session restructure")
    if not ack:
        raise ValueError("the restructure moves paper cash and changes every session's sizing: confirm with ack=true")
    if not _paper():
        raise ValueError("the restructure is PAPER only: broker_env is not PAPER")
    steps = tuple(steps or STEPS)
    bad = [s for s in steps if s not in STEPS]
    if bad:
        raise ValueError(f"unknown step(s) {', '.join(bad)}: the steps are {', '.join(STEPS)}")
    from accounting.ledger import transfer
    from orders import arms, sessions
    why = (reason or "").strip() or REASON
    out = {"at": _now(), "steps": list(steps)}
    if "sizing" in steps:
        out["sizing"] = arms.whole_cash(conn, ack=True)
    if "release" in steps:
        done, waits = [], {}
        for r in plan(conn)["rows"]:
            if not r["release"]:
                continue
            if not r["release_now"]:
                waits[r["session"]] = r["release_waits_on"]
                continue
            try:
                t = transfer(conn, r["session"], None, r["release"], why, while_open=True)
                done.append({"session": r["session"], "amount": r["release"], "transfer_id": t["transfer_id"]})
            except (ValueError, LookupError) as e:
                waits[r["session"]] = str(e)
        out["released"], out["release_waiting"] = done, waits
    if "limits" in steps:
        pct, changed = _loss_pct(), []
        for s in sessions.list_sessions(conn)["sessions"]:
            if not s.get("pool"):
                continue
            want = round(float(s["pool"]["capital"]) * pct / 100, 2)
            if want > 0 and abs(float(s.get("max_loss_value") or 0) - want) >= 0.005:
                sessions.update_session(conn, s["id"], {"max_loss_value": want})
                changed.append({"session": s["id"], "from": s.get("max_loss_value"), "to": want})
        out["limits"] = changed
    if "add" in steps:
        p = plan(conn)
        added, skipped = [], {}
        for n in [x for x in p["new_sessions"] if x["now"]]:
            try:
                s = sessions.add_session(conn, n["name"], SEED, n["like"], run=run, ack=run)
                arms.whole_cash(conn, [s["id"]], ack=True)       # the copied arm too, whichever step ran first
                added.append({"session": s["id"], "name": n["name"], "like": n["like"], "capital": SEED,
                              "status": sessions.get_session(conn, s["id"])["status"]})
            except (ValueError, LookupError) as e:
                skipped[n["name"]] = str(e)
                break                                           # the next one would meet the same limit
        out["added"], out["add_skipped"] = added, skipped
        out["add_later"] = [x["name"] for x in p["new_sessions"] if not x["now"]] + list(skipped)
    summary = {k: v for k, v in out.items() if k != "after"}
    sessions._event(conn, None, EVENT, summary)
    _remember(conn, summary)
    return {**out, "after": plan(conn)}


def runs(conn) -> list:
    """Every apply / rollback so far, oldest first (session_settings SETTING)."""
    from orders import sessions
    sessions.ensure_tables(conn)
    r = conn.execute("SELECT value FROM session_settings WHERE name = ?", (SETTING,)).fetchone()
    try:
        v = json.loads(_row(r)["value"]) if r else []
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else [v]


def _remember(conn, summary: dict) -> None:
    hist = runs(conn) + [summary]
    conn.execute("INSERT INTO session_settings (name, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(name) DO UPDATE "
                 "SET value = excluded.value, updated_at = excluded.updated_at", (SETTING, json.dumps(hist), _now()))
    conn.commit()


def rollback(conn, ack: bool = False, reason: str = "") -> dict:
    """Undo what the applies did, from their stored summaries (runs), newest effects first; PAPER only; dry run unless
    ack=True. In this order, so the money exists at each step:
        1. each new session made here: PAUSED, auto-pick off, its pool ended (its cash back to the unallocated pot);
           one that holds a trade is skipped and named -- run rollback again after that trade closes
        2. each released top-up moved back into its session by an SES-03 transfer (the capital plan's guard applies:
           with the money the new sessions lost, the last top-ups may not fit and are named)
        3. each daily loss limit back to what it was
        4. each arm's risk budget put back (the keys whole_cash removed)
    Trades, their legs and the books are not touched; a session's profit stays with it. A second run does only what
    is still left."""
    from ops.role import refuse
    refuse("Session restructure rollback")
    if not _paper():
        raise ValueError("the restructure rollback is PAPER only: broker_env is not PAPER")
    from accounting.ledger import transfer
    from orders import arms, sessions
    hist = [h for h in runs(conn) if not h.get("rollback")]
    undone = {(u["what"], u["key"]) for h in runs(conn) if h.get("rollback") for u in h.get("undone", [])}
    added = [a for h in hist for a in h.get("added", []) if ("added", a["session"]) not in undone]
    released = [d for h in hist for d in h.get("released", []) if ("released", str(d["transfer_id"])) not in undone]
    limits = {}
    for h in hist:                                       # the first "from" of each session is what it had before
        for x in h.get("limits", []):
            limits.setdefault(x["session"], x["from"])
    limits = {k: v for k, v in limits.items() if ("limits", k) not in undone and k not in {a["session"] for a in added}}
    budgets = {}
    for h in hist:
        for x in (h.get("sizing") or {}).get("changed", []):
            budgets.setdefault(x["session"], x["removed"])
    budgets = {k: v for k, v in budgets.items() if ("sizing", k) not in undone}
    todo = {"end_sessions": [a["session"] for a in added], "top_ups": [(d["session"], d["amount"]) for d in released],
            "loss_limits": limits, "budgets": budgets}
    if not ack:
        return {"dry_run": True, "would_undo": todo}
    why = (reason or "").strip() or "restructure 11 Dec 2026 rolled back"
    out, skipped = [], {}
    for sid in todo["end_sessions"]:
        try:
            sessions.update_session(conn, sid, {"auto_pick": False})
            sessions.set_status(conn, sid, "PAUSED", why)
            sessions.end_pool(conn, sid)
            out.append({"what": "added", "key": sid})
        except (ValueError, LookupError) as e:
            skipped[sid] = str(e)
    for d in released:
        try:
            transfer(conn, None, d["session"], d["amount"], f"{why}: the 16 Nov top-up back")
            out.append({"what": "released", "key": str(d["transfer_id"])})
        except (ValueError, LookupError) as e:
            skipped[f"top-up {d['session']}"] = str(e)
    for sid, was in limits.items():
        try:
            if was:
                sessions.update_session(conn, sid, {"max_loss_value": was})
            out.append({"what": "limits", "key": sid})
        except (ValueError, LookupError) as e:
            skipped[f"loss limit {sid}"] = str(e)
    for sid, keys in budgets.items():
        try:
            cur = arms.get(conn, sid)
            if cur is not None:
                arms.set_arm(conn, sid, {**cur, **keys}, why)
            out.append({"what": "sizing", "key": sid})
        except (ValueError, LookupError) as e:
            skipped[f"arm {sid}"] = str(e)
    summary = {"at": _now(), "rollback": True, "undone": out, "skipped": skipped}
    sessions._event(conn, None, EVENT, summary)
    _remember(conn, summary)
    return {**summary, "after": plan(conn)}


def _print(p: dict) -> None:
    if not p.get("paper"):
        print(p.get("reason"))
        return
    pl = p["pool"]
    print(f"Paper pool Rs {pl['value']:,.2f}; buffer {p['buffer_pct']:g} % = Rs {p['buffer']:,.2f}; spare now "
          f"Rs {p['before']['spare']:,.2f}; guard {'ON' if p['guard_active'] else 'OFF (no paper_capital_plan block)'}")
    print(f"{'S':5} {'capital':>10} {'free':>10} {'release':>9} {'now?':5} {'capital→':>10} {'loss→':>7} {'floor→':>9}  "
          f"sizing  open")
    for r in p["rows"]:
        print(f"{r['session']:5} {r['capital']:>10,.0f} {r['free_cash']:>10,.0f} {r['release']:>9,.0f} "
              f"{('yes' if r['release_now'] else ('WAIT' if r['release'] else '-')):5} {r['capital_after']:>10,.0f} "
              f"{r['loss_limit_after']:>7,.0f} {r['engine_floor_after']:>9,.0f}{' !' if r['below_floor_after'] else '  '}"
              f"{r['sizing_before']} -> whole cash  {', '.join(o['symbol'] for o in r['open']) or '-'}")
    print(f"Released now Rs {p['release_now']:,.2f}" + (f"; waiting: {', '.join(p['release_waiting'])}" if p['release_waiting'] else ""))
    for n in p["new_sessions"]:
        print(f"  {'NEW ' + n['id'] if n['now'] else 'LATER':9} {n['name']:<26} like {n['like']:<4} Rs {n['capital']:,.0f}, "
              f"loss limit Rs {n['loss_limit']:,.0f}  {n['arm'] or '(no arm: the source session columns)'}")
    a = p["after"]
    print(f"After this run: {a['sessions']} sessions, Rs {a['sessions_capital']:,.0f} in sessions, spare Rs {a['spare']:,.2f} "
          f"({a['spare_pct']}% of the pool)" + (f"; {p['final']['note']}" if p["final"]["note"] else ""))
    if p["below_floor_after"]:
        print(f"! under the engine floor after the release (session_engine would pause them): {', '.join(p['below_floor_after'])}")
    for w in p["warnings"]:
        print(f"! {w}")
    for d in p["stranded_retests"]:
        print(f"  resting retest {d['session'] or '-'} {d['symbol']} buy {d['buy']:,.2f} since {d['placed']} "
              f"({d['rested_days']} session(s)); price {d['price'] or '-'} ({d['above_pct'] if d['above_pct'] is not None else '-'}% "
              f"above), valid until {d['valid_until']}")


if __name__ == "__main__":
    import argparse
    from db.schema import get_connection
    ap = argparse.ArgumentParser(prog="python -m orders.session_restructure", description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="do the steps that can be done now (PAPER)")
    ap.add_argument("--ack", action="store_true", help="confirm --apply")
    ap.add_argument("--run", action="store_true", help="with --apply: start the new sessions RUNNING in AUTO, auto-pick on")
    ap.add_argument("--steps", help=f"comma-separated subset of {','.join(STEPS)} (default all)")
    ap.add_argument("--reason", default="")
    ap.add_argument("--rollback", action="store_true", help="undo the applies (dry run unless --ack)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--sqlite-ok", action="store_true",
                    help="allow --ack on a SQLite database (live ATIP is PostgreSQL since 17 Nov 2026)")
    a = ap.parse_args()
    from db.schema import describe_target
    target = describe_target()
    # 11 Dec 2026: without the service's ATIP_DATABASE_URL and config gates get_connection() falls back to the
    # app folder's SQLite file -- a run there would change the wrong books and look fine. Say which, refuse --ack.
    print(f"Database: {target}", file=__import__("sys").stderr)
    if a.ack and target.startswith("SQLite") and not a.sqlite_ok:
        raise SystemExit("refused: this would change a SQLite database, not live PostgreSQL -- run it with the "
                         "service's environment (see docs/RUNBOOK_PAPER_RESTRUCTURE_2026-12-11.md), or --sqlite-ok")
    c = get_connection()
    try:
        steps = [x.strip() for x in a.steps.split(",")] if a.steps else None
        if a.rollback:
            print(json.dumps({k: v for k, v in rollback(c, ack=a.ack, reason=a.reason).items() if k != "after"},
                             indent=1, default=str))
            raise SystemExit(0)
        out = apply(c, ack=a.ack, run=a.run, steps=steps, reason=a.reason) if a.apply else plan(c)
        if a.json:
            print(json.dumps(out, indent=1, default=str))
        elif a.apply:
            print(json.dumps({k: v for k, v in out.items() if k != "after"}, indent=1, default=str))
            _print(out["after"])
        else:
            _print(out)
    finally:
        c.close()
