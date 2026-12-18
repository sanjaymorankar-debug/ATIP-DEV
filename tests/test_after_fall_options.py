"""
The after-fall options playbook (strategy/after_fall_options.py, 15 Dec 2026): PAPER only, OFF by default. On a
1.16 %+ NIFTY fall at 15:15 it builds a 14-day put spread by delta with ATIP's own builder -- a bull put spread when
India VIX is up under 10 %, a bear put spread at 10 % or more -- sized 1 lot, skipped when its max loss is above the
spare paper cash, filled through the W40 paper strategy book, closed after 5 sessions or on the expiry day, every
decision logged.

The seeded market: NIFTY closed at 25,400 on the previous session (the EOD bhavcopy, lot 65) and is at 25,000 at
15:15 (-1.57 %): a fall. Three listed expiries 6, 13 and 20 days out; the 15:15 snapshot is Black-Scholes at 15 % IV,
so every |delta| is known. The paper options book itself is OFF (options.enabled false), as it ships.
"""

import json
from datetime import date, datetime, timedelta

import pytest

NOW = datetime.now().replace(microsecond=0)
TODAY = NOW.date()
E1, E2, E3 = (str(TODAY + timedelta(days=n)) for n in (6, 13, 20))
SPOT, PREV_CLOSE, LOT, IV = 25000.0, 25400.0, 65, 0.15
CALM_Q = {"nifty50": {"ltp": SPOT, "prev_close": PREV_CLOSE}, "india_vix": {"ltp": 15.5, "prev_close": 14.6}}
PANIC_Q = {"nifty50": {"ltp": SPOT, "prev_close": PREV_CLOSE}, "india_vix": {"ltp": 16.5, "prev_close": 14.6}}
FLAT_Q = {"nifty50": {"ltp": 25300.0, "prev_close": PREV_CLOSE}, "india_vix": {"ltp": 14.0, "prev_close": 14.6}}
CASH = 1_000_000.0


def _prev():
    from utils.trading_calendar import last_trading_day
    return last_trading_day(TODAY - timedelta(days=1))


def _bs(spot, k, exp, ot, iv=IV, on=TODAY):
    from quant.derivatives import bs_price
    return bs_price(spot, k, max(1e-6, (date.fromisoformat(exp) - on).days / 365.0), 0.065, iv,
                    "call" if ot == "CE" else "put")


def _eod(conn, spot=PREV_CLOSE, on=None, expiries=(E1, E2, E3)):
    on = on or _prev()
    for exp in expiries:
        for k in range(22000, 28001, 50):
            for ot in ("CE", "PE"):
                px = round(max(0.05, _bs(spot, k, exp, ot, on=on)), 2)
                conn.execute("INSERT OR REPLACE INTO fo_contract_daily (date,symbol,instrument,expiry,strike,option_type,"
                             "close,settle,oi,volume,underlying,lot_size,iv) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (str(on), "NIFTY", "IDO", exp, float(k), ot, px, px, 1000.0, 100.0, spot, LOT, IV * 100))
    conn.commit()


def _snap(conn, spot=SPOT, expiries=(E1, E2, E3), lo=22000, hi=28000, ts=None, iv=IV):
    ts = ts or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for exp in expiries:
        for k in range(lo, hi + 1, 50):
            for ot in ("CE", "PE"):
                mid = max(0.05, _bs(spot, k, exp, ot, iv))
                conn.execute("INSERT OR REPLACE INTO option_chain_snapshot (ts,symbol,expiry,strike,option_type,ltp,iv,"
                             "oi,volume,bid,ask,underlying) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                             (ts, "NIFTY", exp, float(k), ot, round(mid, 2), iv * 100, 5000.0, 900.0,
                              round(mid * 0.995, 2), round(mid * 1.005, 2), spot))
    conn.commit()


@pytest.fixture
def env(temp_db, tmp_path, monkeypatch):
    """Rs 10 lakh of paper cash and no session pools; the playbook ON; the options book OFF; Dhan replaced: the
    expiry list is E1-E3 and a "snapshot" stores the 15:15 chain (calls recorded in CTX["snapshots"])."""
    from db.schema import get_connection, init_db
    from execution import options_paper as O
    from orders.paper import ensure_tables
    import ops.role
    import orders.sessions
    import strategy.after_fall_options as AF
    cfg = tmp_path / "after-fall.json"
    monkeypatch.setattr(AF, "CONFIG_PATH", cfg)
    monkeypatch.setattr(O, "settings", lambda: dict(O.DEFAULTS))          # the book ships OFF
    monkeypatch.setattr(ops.role, "is_viewer", lambda: False)
    monkeypatch.setattr(orders.sessions, "_paper", lambda: True)
    monkeypatch.setattr(AF, "trading_day", lambda d: True)
    calls = []

    def snapshot(conn, expiries):
        calls.append(sorted(expiries))
        if CTX.get("snapshot_fails"):
            return "chain snapshot failed: Dhan unreachable"
        _snap(conn, **CTX.get("snap", {}))
        return None
    monkeypatch.setattr(AF, "take_snapshot", snapshot)
    monkeypatch.setattr(AF, "listed_expiries", lambda conn, today: [E1, E2, E3])
    CTX.clear()

    def write(**kw):
        cfg.write_text(json.dumps({"after_fall_options": {"enabled": True, **kw}}), encoding="utf-8")
    write()
    init_db()
    conn = get_connection()
    ensure_tables(conn)
    AF.ensure_tables(conn)
    conn.execute("INSERT OR REPLACE INTO paper_account (id, balance, opened_at) VALUES (1, ?, ?)",
                 (CASH, str(datetime.now())))
    conn.commit()
    _eod(conn)
    CTX.update(snapshots=calls, write=write)
    yield conn
    conn.close()


CTX = {}


def _run(conn, quotes=CALM_Q, **kw):
    from strategy import after_fall_options as AF
    return AF.run(conn, now=datetime.now(), quotes=quotes, **kw)


def _log(conn):
    from strategy.after_fall_options import TABLE
    return [dict(r) for r in conn.execute(f"SELECT * FROM {TABLE} ORDER BY at, rowid")]


def _cash(conn):
    return conn.execute("SELECT balance FROM paper_account WHERE id=1").fetchone()[0]


def _age(conn, pid, days):
    """Move an open position's opening back `days` calendar days (its exit clock), legs untouched."""
    then = datetime.now() - timedelta(days=days)
    conn.execute("UPDATE paper_option_strategy_position SET opened_at=? WHERE position_id=?", (then, pid))
    conn.commit()


# ── the switch, the rule's pieces ────────────────────────────────────────────────────────────────

def test_off_by_default_and_the_1515_job(temp_db, monkeypatch):
    import schedule
    from pipeline import scheduler as S
    from strategy import after_fall_options as AF
    assert AF.settings()["enabled"] is False and AF.DEFAULTS["enabled"] is False
    assert AF.run()["status"] == "SKIPPED" and "off" in AF.run()["reason"]
    schedule.clear()
    S._schedule_w29_jobs()
    jobs = [(j.at_time.strftime("%H:%M"), j.job_func.func.__name__) for j in schedule.get_jobs() if j.at_time]
    schedule.clear()
    assert ("15:15", "_after_fall_options") in jobs
    ran = []
    monkeypatch.setattr(S, "is_market_day", lambda: True)
    monkeypatch.setattr(S, "run_job", lambda name, fn, *a, **k: ran.append(name))
    S._after_fall_options()
    assert ran == []                                                          # off: not even a pipeline_log row


def test_settings_refuse_bad_figures(env):
    from strategy import after_fall_options as AF
    CTX["write"](calm_template="long_straddle_typo")
    with pytest.raises(ValueError, match="not an options-builder template"):
        AF.settings()
    CTX["write"](lots=0)
    with pytest.raises(ValueError, match="lots"):
        AF.settings()
    CTX["write"](enabled="yes")                                          # only a real true turns it on
    assert AF.settings()["enabled"] is False


def test_the_expiry_nearest_14_days():
    from strategy.after_fall_options import pick_expiry
    t = date(2026, 12, 15)                                                    # a Tuesday expiry day
    assert pick_expiry(["2026-12-15", "2026-12-22", "2026-12-29", "2027-01-05"], t) == "2026-12-29"
    assert pick_expiry(["2026-12-18", "2026-12-25"], date(2026, 12, 14)) == "2026-12-25"   # 4 vs 11 days
    assert pick_expiry(["2026-12-22", "2027-01-05"], t) == "2027-01-05"      # 7 / 21: a tie takes the later
    assert pick_expiry(["2026-12-15", "2026-12-01"], t) is None              # nothing after today


def test_calm_and_panic_by_the_vix_move():
    from strategy.after_fall_options import DEFAULTS, regime
    s = dict(DEFAULTS)
    assert regime({"nifty_chg_pct": -1.16, "vix_chg_pct": 9.99}, s) == "CALM"
    assert regime({"nifty_chg_pct": -2.0, "vix_chg_pct": 10.0}, s) == "PANIC"
    assert regime({"nifty_chg_pct": -1.15, "vix_chg_pct": 20.0}, s) is None   # not a 1.16 % fall
    assert regime({"nifty_chg_pct": -1.5, "vix_chg_pct": None}, s) == "UNKNOWN"


# ── entries ──────────────────────────────────────────────────────────────────────────────────────

def test_a_calm_fall_opens_a_bull_put_spread_by_delta(env):
    from execution import options_paper as O
    from quant.options_strategy import build
    from data.derivatives_store import chain_on
    r = _run(env)
    assert r["status"] == "SUCCESS" and r["actions"] == ["OPENED"], r
    assert CTX["snapshots"] == [[E2]]                                            # the 13-day expiry, in the snapshot
    (row,) = _log(env)
    assert (row["action"], row["regime"], row["template"], str(row["expiry"])) == ("OPENED", "CALM",
                                                                                    "bull_put_spread", E2)
    assert row["nifty_chg_pct"] == pytest.approx(-1.575, abs=1e-3) and row["vix_chg_pct"] == pytest.approx(6.16, abs=0.01)
    assert row["days_to_expiry"] == 13 and row["lots"] == 1 and row["lot_size"] == LOT
    (pos,) = O.open_positions(env, "AFTER_FALL")
    assert pos["position_id"] == row["position_id"] and pos["template"] == "bull_put_spread"
    assert (pos["symbol"], pos["underlying"], pos["lots"], pos["lot_size"]) == ("NIFTY50", "NIFTY", 1, LOT)
    # the legs are the builder's own delta picks on the 15:15 chain: sell the ~0.30 put, buy the ~0.15 put below it
    want = build("bull_put_spread", SPOT, E2, symbol="NIFTY", method="delta",
                 quotes=chain_on(env, "NIFTY", fresh_minutes=30)["quotes"], as_of=TODAY)
    got = [(l["side"], l["option_type"], l["strike"]) for l in pos["legs"]]
    assert got == [(w["side"], w["kind"], w["strike"]) for w in want]
    assert got[0][:2] == ("SELL", "PE") and got[1][:2] == ("BUY", "PE") and got[1][2] < got[0][2] < SPOT
    legs = json.loads(row["legs_json"])
    assert "target 0.30" in legs[0]["pick"] and "target 0.15" in legs[1]["pick"]
    assert all(l["source"].startswith("option chain") for l in legs)        # priced at 15:15, not yesterday's EOD
    # a credit spread: max loss = (width - credit) x 65 + opening fees, its margin blocked out of the paper cash
    width = (got[0][2] - got[1][2]) * LOT
    assert pos["net_premium"] > 0 and pos["max_loss"] == pytest.approx(-(width - pos["net_premium"]), abs=0.01)
    assert row["max_loss"] == pytest.approx(width - pos["net_premium"] + pos["fees"], abs=0.02)
    assert _cash(env) == pytest.approx(CASH + pos["net_premium"] - pos["fees"] - pos["margin_blocked"], abs=0.02)
    assert env.execute("SELECT COUNT(*) FROM paper_option_strategy_trade WHERE position_id=?",
                       (pos["position_id"],)).fetchone()[0] == 2
    assert row["spare_cash"] == pytest.approx(CASH)
    # the book's own switch is untouched: options.enabled is still off for everything else
    assert O.settings()["enabled"] is False
    assert O.place_multileg(env, {"order_id": "X", "strategy_id": "other", "quantity": 1},
                            {"symbol": "NIFTY50", "underlying": "NIFTY", "legs": []})["status"] == "REJECTED"


def test_a_panic_fall_opens_a_bear_put_spread(env):
    from execution import options_paper as O
    r = _run(env, PANIC_Q)
    assert r["actions"] == ["OPENED"], r
    row = _log(env)[0]
    assert (row["regime"], row["template"]) == ("PANIC", "bear_put_spread") and row["vix_chg_pct"] >= 10
    (pos,) = O.open_positions(env, "AFTER_FALL")
    (buy, sell) = pos["legs"]
    assert (buy["side"], buy["option_type"], sell["side"], sell["option_type"]) == ("BUY", "PE", "SELL", "PE")
    assert buy["strike"] == 25000.0 and sell["strike"] < buy["strike"]      # buy the ATM put, sell the 0.30 below
    assert pos["net_premium"] < 0                                            # a debit: the max loss is what it paid
    assert row["max_loss"] == pytest.approx(-pos["net_premium"] + pos["fees"], abs=0.02)


def test_an_empty_panic_template_stays_out(env):
    CTX["write"](panic_template="")
    r = _run(env, PANIC_Q)
    (row,) = _log(env)
    assert row["action"] == "SKIPPED" and row["regime"] == "PANIC" and "stays out" in row["reason"]
    assert CTX["snapshots"] == [] and r["rows"] == 1


def test_no_fall_logs_one_row_and_asks_dhan_nothing(env):
    r = _run(env, FLAT_Q)
    (row,) = _log(env)
    assert r["actions"] == ["NO_FALL"] and row["regime"] is None and "-0.39 %" in row["reason"]
    assert CTX["snapshots"] == []
    assert env.execute("SELECT COUNT(*) FROM paper_option_strategy_position").fetchone()[0] == 0


def test_no_live_quote_is_logged_not_guessed(env):
    r = _run(env, {})
    (row,) = _log(env)
    assert r["actions"] == ["SKIPPED"] and "cannot be measured" in row["reason"]


def test_max_loss_above_the_spare_cash_skips(env):
    env.execute("UPDATE paper_account SET balance=5000 WHERE id=1")
    env.commit()
    r = _run(env)
    (row,) = _log(env)
    assert r["actions"] == ["SKIPPED"] and row["regime"] == "CALM"
    assert f"max loss Rs {row['max_loss']:,.0f} is more than the Rs 5,000 of paper cash outside the sessions" \
        in row["reason"]
    assert row["max_loss"] > 5000 and row["spare_cash"] == 5000 and row["template"] == "bull_put_spread"
    assert len(json.loads(row["legs_json"])) == 2                            # what it would have traded
    assert env.execute("SELECT COUNT(*) FROM paper_option_strategy_position").fetchone()[0] == 0
    assert _cash(env) == 5000


def test_the_sessions_cash_is_not_spare(env, monkeypatch):
    import orders.sessions as SS
    monkeypatch.setattr(SS, "spare_paper_cash", lambda conn: {"paper_balance": CASH, "sessions_cash": CASH - 4000,
                                                             "spare": 4000.0, "over_allocated": 0.0, "sessions": {}})
    _run(env)
    (row,) = _log(env)
    assert row["action"] == "SKIPPED" and row["spare_cash"] == 4000 and "Rs 4,000 of paper cash" in row["reason"]


def test_the_capital_plans_cash_buffer_is_kept(env, monkeypatch):
    from orders import capital_plan
    from strategy import after_fall_options as AF
    monkeypatch.setattr(capital_plan, "configured", lambda: {"cash_buffer_pct": 10.0})
    monkeypatch.setattr(capital_plan, "headroom", lambda conn, cp: {"headroom": 3000.0, "buffer": 100000.0})
    sp = AF.spare_cash(env, AF.settings())
    assert sp["spare"] == 3000 and sp["buffer"] == 100000 and "10 % cash buffer" in sp["pool"]
    _run(env)
    assert "above the 10 % cash buffer" in _log(env)[0]["reason"]
    CTX["write"](respect_cash_buffer=False)                              # the owner may let it use the buffer
    assert AF.spare_cash(env, AF.settings())["spare"] == pytest.approx(CASH)


def test_no_fresh_chain_means_no_trade_on_yesterdays_prices(env):
    CTX["snapshot_fails"] = True
    r = _run(env)
    (row,) = _log(env)
    assert r["actions"] == ["SKIPPED"] and "no NIFTY chain from the last 30 minutes" in row["reason"]
    assert "Dhan unreachable" in row["reason"] and "yesterday's prices" in row["reason"]
    assert env.execute("SELECT COUNT(*) FROM paper_option_strategy_position").fetchone()[0] == 0


def test_a_leg_outside_the_1515_chain_skips(env):
    CTX["snap"] = {"lo": 24600, "hi": 25600}                                 # the 0.15 put is only in yesterday's EOD
    r = _run(env)
    (row,) = _log(env)
    assert r["actions"] == ["SKIPPED"] and "BUY" in row["reason"] and "not in the 15:15 chain" in row["reason"]
    assert env.execute("SELECT COUNT(*) FROM paper_option_strategy_position").fetchone()[0] == 0


def test_one_position_at_a_time_and_once_a_day(env):
    _run(env)
    _run(env)                                                                 # a second run the same day
    rows = _log(env)
    assert [r["action"] for r in rows] == ["OPENED", "HELD", "SKIPPED"] and "already opened" in rows[2]["reason"]
    pid = rows[0]["position_id"]
    env.execute("DELETE FROM paper_option_after_fall_log")                   # as if the next day: a fall again
    env.commit()
    _age(env, pid, 1)
    _run(env)
    rows = _log(env)
    assert [r["action"] for r in rows] == ["HELD", "SKIPPED"] and "still open: one position at a time" in rows[1]["reason"]


def test_dry_run_trades_and_logs_nothing(env):
    from strategy import after_fall_options as AF
    r = AF.run(env, quotes=CALM_Q, dry_run=True)
    assert r["status"] == "DRY_RUN" and r["rows"] == 0
    (d,) = r["decisions"]
    assert d["action"] == "DRY_RUN" and "would open bull_put_spread" in d["reason"]
    assert _log(env) == [] and _cash(env) == CASH
    assert env.execute("SELECT COUNT(*) FROM paper_option_strategy_position").fetchone()[0] == 0


def test_viewer_and_live_never_run(env, monkeypatch):
    import ops.role
    import orders.sessions
    monkeypatch.setattr(ops.role, "is_viewer", lambda: True)
    assert "viewer" in _run(env)["reason"]
    monkeypatch.setattr(ops.role, "is_viewer", lambda: False)
    monkeypatch.setattr(orders.sessions, "_paper", lambda: False)
    assert "PAPER only" in _run(env)["reason"]
    assert _log(env) == []


# ── exits ────────────────────────────────────────────────────────────────────────────────────────

def test_held_and_marked_then_closed_after_5_sessions(env):
    from execution import options_paper as O
    from strategy import after_fall_options as AF
    _run(env)
    pid = _log(env)[0]["position_id"]
    cash_open = _cash(env)
    _age(env, pid, 2)
    CTX["snap"] = {"spot": 25300.0}                                          # the bounce: the short put spread gains
    _run(env, FLAT_Q)
    rows = _log(env)[1:]
    assert [r["action"] for r in rows] == ["HELD", "NO_FALL"] and rows[0]["position_id"] == pid
    mk = env.execute("SELECT * FROM paper_option_strategy_mark WHERE position_id=? AND date=?",
                     (pid, str(TODAY))).fetchone()
    assert mk is not None and mk["complete"] == 1 and mk["unrealized"] > 0 and mk["strategy_id"] == "AFTER_FALL"
    assert O.get_position(env, pid)["status"] == "OPEN"
    _age(env, pid, 14)                                                        # 14 calendar days: 5+ sessions
    r = _run(env, FLAT_Q)
    rows = _log(env)[3:]
    assert [x["action"] for x in rows] == ["CLOSED", "NO_FALL"], r
    p = O.get_position(env, pid)
    assert p["status"] == "CLOSED" and p["exit_reason"] == "HOLD_SESSIONS"
    assert rows[0]["realized_pnl"] == pytest.approx(p["realized_pnl"]) and p["realized_pnl"] > 0
    assert "sessions held (hold_sessions 5)" in rows[0]["reason"]
    # all the cash is back: the margin released and the spread bought back
    assert _cash(env) == pytest.approx(CASH + p["realized_pnl"], abs=0.05) and _cash(env) > cash_open
    t = AF.trial(env)
    calm = t["by_regime"]["CALM"]
    assert (t["fall_days"], t["opened"], calm["trades"], calm["closed"], calm["win_pct"]) == (1, 1, 1, 1, 100.0)
    assert calm["avg_pnl_per_lot"] == pytest.approx(p["realized_pnl"]) and calm["backtest"]["avg_pnl_per_lot"] == 642
    assert calm["avg_vs_backtest"] == pytest.approx(p["realized_pnl"] - 642, abs=0.01)
    assert t["by_regime"]["PANIC"]["trades"] == 0 and t["by_regime"]["PANIC"]["backtest"]["avg_pnl_per_lot"] == 1123


def test_the_expiry_day_comes_first(env):
    from execution import options_paper as O
    _run(env)
    pid = _log(env)[0]["position_id"]
    env.execute("DELETE FROM paper_option_after_fall_log")
    # as if it had been opened on an expiry 0 days away: the legs now expire today
    env.execute("UPDATE paper_option_strategy_leg SET expiry=? WHERE position_id=?", (str(TODAY), pid))
    env.execute("UPDATE paper_option_strategy_position SET expiry=? WHERE position_id=?", (str(TODAY), pid))
    env.commit()
    _age(env, pid, 1)
    CTX["snap"] = {"expiries": (str(TODAY), E1, E2, E3)}
    _run(env, FLAT_Q)
    rows = _log(env)
    assert rows[0]["action"] == "CLOSED" and rows[0]["reason"].startswith(f"expiry day {TODAY}")
    assert CTX["snapshots"][-1] == [str(TODAY)]
    assert O.get_position(env, pid)["exit_reason"] == "EXPIRY_DAY"


def test_a_missed_expiry_settles_at_intrinsic_value(env):
    from execution import options_paper as O
    _run(env)
    pid = _log(env)[0]["position_id"]
    pos = O.get_position(env, pid)
    exp = _prev()
    env.execute("DELETE FROM paper_option_after_fall_log")
    env.execute("UPDATE paper_option_strategy_leg SET expiry=? WHERE position_id=?", (str(exp), pid))
    env.execute("UPDATE paper_option_strategy_position SET expiry=? WHERE position_id=?", (str(exp), pid))
    short_k = pos["legs"][0]["strike"]
    settle = short_k + 100                                                    # NIFTY closed above both strikes
    env.execute("INSERT OR REPLACE INTO prices_daily (symbol,date,open,high,low,close,volume,source) VALUES "
                "('NIFTY50',?,?,?,?,?,0,'nse_index')", (str(exp), settle, settle, settle, settle))
    env.commit()
    _age(env, pid, 3)
    _run(env, FLAT_Q)
    rows = _log(env)
    assert rows[0]["action"] == "SETTLED" and rows[0]["position_id"] == pid
    p = O.get_position(env, pid)
    assert p["status"] == "SETTLED" and p["exit_reason"] == "EXPIRY"
    assert all(l["exit_price"] == 0 for l in p["legs"])                       # both puts expired worthless
    assert rows[0]["realized_pnl"] == pytest.approx(pos["net_premium"] - pos["fees"], abs=0.02)


# ── the pieces it reuses ─────────────────────────────────────────────────────────────────────────

def test_the_snapshot_takes_an_extra_listed_expiry(monkeypatch):
    from data import derivatives_store as DS
    monkeypatch.setattr(DS, "_expiries", {})
    asked = []

    class Dhan:
        def expiry_list(self, *a):
            return {"status": "success", "data": {"data": [E1, E2, E3]}}

        def option_chain(self, sid, seg, exp):
            asked.append(exp)
            return {"status": "success", "data": {"data": {"last_price": SPOT, "oc": {"25000.000000": {
                "pe": {"last_price": 100.0, "top_bid_price": 99.5, "top_ask_price": 100.5, "oi": 10, "volume": 5}}}}}}
    rows = DS._dhan_rows("NIFTY", Dhan(), "2026-12-15 15:15:00", 2, [E3])
    assert asked == [E1, E2, E3] and {r[2] for r in rows} == {E1, E2, E3}
    asked.clear()
    DS._dhan_rows("NIFTY", Dhan(), "2026-12-15 15:15:00", 2)                 # the regular snapshot: unchanged
    assert asked == [E1, E2]


def test_the_log_table_is_classified_and_owner_scoped():
    from enterprise.privacy import classify
    from enterprise import scoping
    c = classify("paper_option_after_fall_log")
    assert c["class"] == "financial" and c["source"] == "explicit"
    assert "paper_option_after_fall_log" in scoping._O.split()
