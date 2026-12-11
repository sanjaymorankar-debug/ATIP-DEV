"""PAPER restructure of 11 Dec 2026 (owner, VPS session: "18 sessions x ₹25k (Recommended)"): orders/session_restructure.py,
the whole-cash arms (orders/arms.py whole_cash), the SES-03 transfer out of a session that holds a trade
(accounting/ledger.py while_open), add_session's loss limit on capital, the board with a free retest session, the
pages with 18 sessions, and the optional stale-retest re-pick switch (orders/algo_gtt.py, OFF by default).

Orders run orders.rules -> orders.broker -> orders.paper for real on a throwaway database (the `paper` fixture, here with
a Rs 1,50,000 account): S3 (retest K1, the 2.5 % risk budget it had until today) and S5 (the control, whole cash) start
with Rs 25,000 and the 16 Nov Rs 20,000 top-up, as on the VPS; S3 buys half its cash, S5 all of it."""

import json
from datetime import date, datetime, timedelta

import pytest

from tests.test_kite_formula_fix_2026_11_16 import (YDAY, _breadth, _do, _no_dhan, _scan,  # noqa: F401
                                                    _sessions)
from tests.test_session_pools import api  # noqa: F401  (pytest fixture)
from tests.test_w39_qa_suite import _rule, paper  # noqa: F401  (pytest fixture)

PLAN = {"cash_buffer_pct": 10, "max_session_pct": 50, "sessions": "running", "round_to": 1000,
        "session_loss_limit_pct": 6, "pool": "equity"}


@pytest.fixture
def rs(paper, tmp_path, monkeypatch):
    """The paper fixture with a Rs 1,50,000 account and the owner's capital plan block, read by the capital plan, the
    session engine, the sessions module and the re-pick switch from the test's own config.json."""
    from orders import algo_gtt, capital_plan, session_engine, sessions
    p = tmp_path / "config.json"
    c = json.loads(p.read_text())
    c.update(paper_opening_balance=150000.0, paper_capital_plan=PLAN)
    p.write_text(json.dumps(c))
    for mod in (capital_plan, session_engine, sessions, algo_gtt):
        monkeypatch.setattr(mod, "CONFIG_PATH", p)
    return paper


def _cfg(tmp_path, **kw):
    p = tmp_path / "config.json"
    c = json.loads(p.read_text())
    c.update(kw)
    p.write_text(json.dumps(c))


def _tick(feed, **prices):
    from orders import rules
    feed.prices.update(prices)
    return rules.check_triggers()


def _buy(feed, sid, symbol, price=100.0):
    from orders import rules, sessions
    r = _rule(symbol=symbol, trigger_value=price, require_confirmation=False)
    _do(sessions.link_rule, sid, r["id"])
    _tick(feed, **{symbol: price})
    return rules.get_rule(r["id"])


def _vps_like(feed):
    """S3 and S5 as on the VPS on 11 Dec: Rs 25,000 + the Rs 20,000 top-up, S3 on its 16 Nov risk-budget arm holding
    ACME bought with about half its cash, S5 (control) holding BETA with all of it. S4 and S9 have their arms (the
    clones copy them)."""
    from accounting.ledger import transfer
    from orders import arms, sessions
    _sessions("S3", "S5")
    _do(arms.set_arm, "S3", {**arms.ARMS["S3"], "risk_budget_pct": arms.RISK_BUDGET_PCT})
    _do(arms.set_arm, "S5", arms.ARMS["S5"])
    _do(arms.set_arm, "S4", {**arms.ARMS["S4"], "risk_budget_pct": arms.RISK_BUDGET_PCT})
    _do(arms.set_arm, "S9", {**arms.ARMS["S9"], "risk_budget_pct": arms.RISK_BUDGET_PCT})
    for sid in ("S3", "S5"):
        _do(transfer, None, sid, 20000, "capital plan 16 Nov 2026: idle paper cash to the sessions")
        _do(sessions.update_session, sid, {"max_loss_value": 2700})
    a = _buy(feed, "S3", "ACME")
    b = _buy(feed, "S5", "BETA")
    assert a["status"] == "EXECUTED" and b["status"] == "EXECUTED"
    return a, b


def _events(event):
    return _do(lambda c: [dict(r) for r in c.execute("SELECT * FROM session_events WHERE event = ? ORDER BY id",
                                                    (event,)).fetchall()])


# -- the plan and the steps ------------------------------------------------------------------------------------------------

def test_the_plan_releases_what_each_session_can_and_says_who_waits(rs):
    from orders import session_restructure as R
    from orders import sessions
    _vps_like(rs)
    L3, L5 = _do(sessions.ledger, "S3"), _do(sessions.ledger, "S5")
    assert 22000 <= L3["open"][0]["cost"] <= 22500 and L3["cash"] >= 20000          # half the cash: 2.5 % / 5 % stop
    assert L5["open"][0]["cost"] >= 44000 and L5["cash"] < 1000                     # the control: all of it
    p = _do(R.plan)
    rows = {r["session"]: r for r in p["rows"]}
    assert (rows["S3"]["release"], rows["S3"]["release_now"], rows["S3"]["capital_after"]) == (20000.0, True, 25000.0)
    assert (rows["S5"]["release"], rows["S5"]["release_now"], rows["S5"]["capital_after"]) == (20000.0, False, 45000.0)
    assert "BETA" in rows["S5"]["release_waits_on"] and p["release_waiting"] == ["S5"]
    assert rows["S3"]["sizing_before"].startswith("risk budget") and rows["S5"]["sizing_before"] == "whole cash"
    assert (rows["S3"]["loss_limit_after"], rows["S5"]["loss_limit_after"]) == (1500.0, 2700.0)
    # spare Rs 60,000 + S3's Rs 20,000; buffer 10 % of the Rs 1,50,000 pool -> Rs 65,000 headroom: two Rs 25,000 sessions
    assert p["buffer"] == 15000.0 and p["before"]["spare"] == 60000.0 and p["release_now"] == 20000.0
    assert p["new_now"] == 2 and p["new_later"] == 6
    now = [n for n in p["new_sessions"] if n["now"]]
    assert [(n["id"], n["name"], n["like"]) for n in now] == [("S11", "Breakouts (retest K1) #2", "S3"),
                                                              ("S12", "Swing (retest K4) #2", "S4")]
    assert "at risk" not in now[0]["arm"] and "Kite retest" in now[0]["arm"]
    assert p["after"]["spare"] == 30000.0 and p["after"]["spare"] >= p["buffer"]
    assert p["below_floor_after"] == [] and p["stranded_retests"] == []
    with pytest.raises(ValueError, match="ack=true"):
        _do(R.apply)
    assert _events(R.EVENT) == []                                                   # the plan wrote nothing


def test_apply_moves_the_top_ups_strips_the_budgets_and_adds_the_clones(rs):
    from orders import arms, session_restructure as R
    from orders import sessions
    a, _ = _vps_like(rs)
    out = _do(R.apply, ack=True, run=True)
    assert sorted(c["session"] for c in out["sizing"]["changed"]) == ["S3", "S4", "S9"]
    assert all(k not in _do(arms.get, s) for s in ("S3", "S4", "S9") for k in arms.SIZING_KEYS)
    assert [d["session"] for d in out["released"]] == ["S3"] and list(out["release_waiting"]) == ["S5"]
    tf = _do(lambda c: [dict(r) for r in c.execute("SELECT * FROM session_transfers ORDER BY id").fetchall()])
    assert (tf[-1]["from_sid"], tf[-1]["to_sid"], tf[-1]["amount"]) == ("S3", None, 20000.0)
    L3 = _do(sessions.ledger, "S3")
    assert (L3["start_capital"], L3["transfers"], L3["capital"]) == (25000.0, 0.0, 25000.0)
    assert L3["open"] and L3["open"][0]["symbol"] == "ACME"                          # the trade is untouched
    legs = _do(lambda c: [dict(r) for r in c.execute("SELECT role, status FROM order_rules WHERE parent_rule_id = ?",
                                                     (a["id"],)).fetchall()])
    assert {"STOP"} <= {g["role"] for g in legs if g["status"] == "ACTIVE"}           # its stop still stands
    loss = {s["id"]: s["max_loss_value"] for s in _do(sessions.list_sessions)["sessions"] if s.get("pool")}
    assert (loss["S3"], loss["S5"]) == (1500.0, 2700.0)                              # S5 still holds Rs 45,000
    assert [(x["session"], x["name"], x["status"]) for x in out["added"]] == \
        [("S11", "Breakouts (retest K1) #2", "RUNNING"), ("S12", "Swing (retest K4) #2", "RUNNING")]
    for sid, like in (("S11", "S3"), ("S12", "S4")):
        s = _do(sessions.get_session, sid)
        assert (s["start_capital"], s["max_loss_value"], s["mode"], s["auto_pick"], s["max_occurrences"]) == \
            (25000.0, 1500.0, "AUTO", 1, 500)
        arm = _do(arms.get, sid)
        src = arms.ARMS[like]
        assert arm["label"] == s["name"] and arm["entry"] == src["entry"] and arm["stop"] == src["stop"]
        assert not any(k in arm for k in arms.SIZING_KEYS)
    assert out["after"]["after"]["spare"] == 30000.0 and _do(sessions.spare_paper_cash)["spare"] == 30000.0
    ev = _events(R.EVENT)
    assert len(ev) == 1 and json.loads(ev[0]["detail"])["released"][0]["session"] == "S3"
    # a second run now changes nothing: S5 still holds BETA, and Rs 15,000 above the buffer is no Rs 25,000 session
    again = _do(R.apply, ack=True, run=True)
    assert again["sizing"]["changed"] == [] and again["released"] == [] and again["added"] == []
    assert again["limits"] == [] and list(again["release_waiting"]) == ["S5"]


def test_after_its_trade_closes_s5_releases_and_the_next_clone_is_made(rs):
    from orders import session_restructure as R
    from orders import sessions
    _vps_like(rs)
    _do(R.apply, ack=True, run=True)
    _tick(rs, BETA=104.0)                                     # the control's trail starts at +3 %
    _tick(rs, BETA=102.5)                                     # and its stop (1 % under the 104 high) sells everything
    assert not _do(sessions.ledger, "S5")["open"]
    out = _do(R.apply, ack=True, run=True)
    assert [d["session"] for d in out["released"]] == ["S5"] and out["release_waiting"] == {}
    assert [(x["session"], x["name"]) for x in out["added"]] == [("S13", "Bracket 3/6 #2")]
    L5 = _do(sessions.ledger, "S5")
    assert L5["capital"] == 25000.0 and L5["cash"] > 25000.0                         # its profit stays in S5
    assert _do(sessions.get_session, "S5")["max_loss_value"] == 1500.0
    assert out["after"]["final"]["note"] is None and out["after"]["release_waiting"] == []


def test_every_session_now_buys_with_its_whole_cash(rs):
    from orders import arms, session_restructure as R
    from orders import sessions
    _sessions("S3", "S9")
    for sid in ("S3", "S9"):
        _do(arms.set_arm, sid, {**arms.ARMS[sid], "risk_budget_pct": arms.RISK_BUDGET_PCT})
    before = _do(sessions.pool_quantity, "S3", 100.0, stop_pct=5.0)
    assert before["risk_capped"] and before["quantity"] == 125                       # Rs 625 / 5 % on Rs 25,000
    dry = _do(arms.whole_cash)
    assert dry["dry_run"] and dry["would_change"] == {"S3": {"risk_budget_pct": 2.5}, "S9": {"risk_budget_pct": 2.5}}
    assert _do(arms.get, "S3")["risk_budget_pct"] == 2.5                             # a dry run writes nothing
    _do(R.apply, ack=True, steps=["sizing"])
    after = _do(sessions.pool_quantity, "S3", 100.0, stop_pct=5.0)
    assert not after["risk_capped"] and after["quantity"] == 250 and after["budget"] == 25000.0
    s9 = _do(sessions.pool_quantity, "S9", 100.0, stop_pct=3.0)
    assert s9["quantity"] == 250
    a3 = _do(arms.get, "S3")
    assert (a3["min_buy_value"], a3["stop"], a3["target_pct"], a3["max_days"]) == (10000.0, {"type": "pct", "value": 5.0},
                                                                                   10.0, 20)
    assert "at risk" not in arms.describe(a3)
    assert all(k not in a for a in arms.ARMS.values() for k in arms.SIZING_KEYS)     # the defaults: whole cash too
    s = _do(sessions.get_session, "S3")
    assert s["compound_basis"] in (None, "CASH_AFTER_CHARGES") and s["max_occurrences"] == 500


def test_a_whole_cash_session_buy_passes_the_paper_funds_check(rs):
    from orders import arms
    from orders import sessions
    _sessions("S3")
    _do(arms.set_arm, "S3", arms.ARMS["S3"])                                          # whole cash, min buy Rs 10,000
    r = _buy(rs, "S3", "ACME", 100.0)
    assert r["status"] == "EXECUTED" and r["execution_quantity"] == 250
    L = _do(sessions.ledger, "S3")
    assert L["cash"] == 0.0 and L["open"][0]["cost"] == 25000.0
    assert _do(sessions.get_session, "S3")["min_buy_value"] == 10000.0


# -- the transfer out of a session that holds a trade ----------------------------------------------------------------------

def test_while_open_moves_only_the_free_cash_and_the_pages_rule_is_unchanged(rs):
    from accounting.ledger import transfer
    _vps_like(rs)
    with pytest.raises(ValueError, match="holds an open trade"):
        _do(transfer, "S3", None, 1000, "the pages' form")                          # the stricter rule stays
    with pytest.raises(ValueError, match="free"):
        _do(transfer, "S5", None, 20000, "restructure", while_open=True)            # S5's cash is in BETA
    t = _do(transfer, "S3", None, 20000, "restructure", while_open=True)
    assert t["amount"] == 20000.0 and t["from"] == "S3" and t["to"] == "unallocated"


def test_a_new_sessions_loss_limit_is_a_share_of_its_capital(rs, tmp_path):
    from accounting.ledger import transfer
    from orders import sessions
    _sessions("S3")
    _do(transfer, None, "S3", 20000, "16 Nov top-up")
    _do(sessions.update_session, "S3", {"max_loss_value": 2700})
    s = _do(sessions.add_session, "K1 copy", 25000, "S3")
    assert s["max_loss_value"] == 1500.0                                              # 6 % of Rs 25,000, not Rs 2,700
    _cfg(tmp_path, paper_capital_plan={**PLAN, "session_loss_limit_pct": None})
    s = _do(sessions.add_session, "K1 copy 2", 20000, "S3")
    assert s["max_loss_value"] == 1200.0                                              # S3's 2,700 on 45,000, scaled


# -- 18 sessions on the pages ----------------------------------------------------------------------------------------------

def test_eighteen_sessions_show_on_the_board_and_the_pages(rs, api, tmp_path):
    from orders import session_board, session_restructure as R, sessions
    client, h = api
    _cfg(tmp_path, paper_opening_balance=600000.0)
    _sessions(*[f"S{i}" for i in range(1, 11)])
    out = _do(R.apply, ack=True, run=True)
    assert [x["session"] for x in out["added"]] == [f"S{i}" for i in range(11, 19)]
    ids = [s["id"] for s in _do(sessions.list_sessions)["sessions"]]
    assert ids == [f"S{i}" for i in range(1, 19)]
    b = _do(session_board.board)
    assert b["target"] == 18 and len(b["rows"]) == 18 and "of 18 sessions filled" in b["message"]
    page = client.get("/sessions")
    assert page.status_code == 200 and "S18" in page.text
    r = client.get("/api/sessions/board", headers=h)
    assert r.status_code == 200 and len(r.json()["rows"]) == 18
    assert client.get("/api/sessions", headers=h).json()["sessions"][-1]["id"] == "S18"


def test_a_free_retest_session_no_longer_takes_the_board_down(rs, monkeypatch):
    from orders import arms, session_board
    _scan(monkeypatch, [{"symbol": "ACME", "breakoutDate": str(YDAY), "currentPrice": 104.0, "buy_price": 100.0,
                         "stop_price": 95.0, "tick_size": 0.01}])
    _sessions("S3")
    _do(arms.set_arm, "S3", arms.ARMS["S3"])
    _breadth(80.7, 56.8)
    b = _do(session_board.board)                                    # raised KeyError 'status' before 11 Dec 2026
    row = next(r for r in b["rows"] if r["session"] == "S3")
    assert (row["symbol"], row["status"], row["entry"], row["stoploss"], row["source"]) == \
        ("ACME", "NEXT PICK", 100.0, 95.0, "KITE-RETEST")


# -- the optional re-pick switch (OFF by default) --------------------------------------------------------------------------

def _resting(monkeypatch, rows, sid="S3"):
    """S3 rests a retest buy on the first setup of `rows` (auto-pick, as on the VPS)."""
    from orders import arms
    from tests.test_kite_formula_fix_2026_11_16 import _pick
    _scan(monkeypatch, rows)
    _sessions(sid)
    _do(arms.set_arm, sid, arms.ARMS["S3"])
    _breadth(80.7, 56.8)
    e = _pick()[sid]
    assert e["type"] == "PICKED"
    return e


def _age(dummy_id, created):
    _do(lambda c: (c.execute("UPDATE algo_dummy_gtt SET created_at = ? WHERE id = ?", (created, dummy_id)), c.commit()))


def _placed(n):
    """A 10:00 placement time whose dummy has rested exactly n trading sessions by today (today's included)."""
    from orders.algo_gtt import rested_sessions
    d = date.today()
    for _ in range(40):
        if rested_sessions(f"{d}T10:00:00") == n:
            return f"{d}T10:00:00"
        d -= timedelta(days=1)
    raise AssertionError(f"no day {n} sessions back")


SETUPS = [{"symbol": "ACME", "breakoutDate": str(YDAY), "currentPrice": 104.0, "buy_price": 100.0,
           "stop_price": 95.0, "tick_size": 0.01},
          {"symbol": "GAMMA", "breakoutDate": str(YDAY), "currentPrice": 52.0, "buy_price": 50.0,
           "stop_price": 47.5, "tick_size": 0.01}]


def test_the_switch_is_off_by_default_and_a_resting_buy_keeps_resting(rs, monkeypatch):
    from orders import algo_gtt
    e = _resting(monkeypatch, SETUPS)
    assert algo_gtt.repick_settings()["on"] is False
    _age(e["dummy_id"], _placed(4))
    assert _do(algo_gtt.maintain) == []
    d = _do(lambda c: dict(c.execute("SELECT status FROM algo_dummy_gtt WHERE id = ?", (e["dummy_id"],)).fetchone()))
    assert d["status"] == "ACTIVE"


def test_after_n_sessions_the_buy_is_cancelled_and_another_setup_is_picked(rs, monkeypatch, tmp_path):
    from orders import algo_gtt, rules
    from tests.test_kite_formula_fix_2026_11_16 import _pick
    e = _resting(monkeypatch, SETUPS)
    assert e["symbol"] == "ACME"
    _cfg(tmp_path, retest_repick={"enabled": True, "max_sessions": 3})
    _age(e["dummy_id"], _placed(3))                                    # rested 3 sessions, today's included
    assert _do(algo_gtt.maintain) == []
    _age(e["dummy_id"], _placed(4))                                    # 4: past its 3
    ev = _do(algo_gtt.maintain)
    assert [(x["event"], x["symbol"]) for x in ev] == [("REPICK", "ACME")] and "3 trading session(s)" in ev[0]["reason"]
    assert rules.get_rule(e["rule_id"])["status"] == "CANCELLED"
    note = _events("RETEST_REPICK")
    assert len(note) == 1 and note[0]["session_id"] == "S3"
    nxt = _pick()["S3"]
    assert (nxt["type"], nxt["symbol"]) == ("PICKED", "GAMMA")                     # the same ACME breakout is not rested again


def test_a_price_far_above_the_buy_cancels_it_from_the_next_session_only(rs, monkeypatch, tmp_path):
    from orders import algo_gtt
    from tests.test_kite_formula_fix_2026_11_16 import _ltp
    e = _resting(monkeypatch, SETUPS)
    _cfg(tmp_path, retest_repick={"enabled": True, "max_above_pct": 8})
    _ltp("ACME", 109.0)                                                # 9 % above the 100 buy, on the day it was placed
    assert _do(algo_gtt.maintain) == []
    _age(e["dummy_id"], f"{date.today() - timedelta(days=1)}T10:00:00")
    _ltp("ACME", 107.0)                                                # 7 %: under the 8 %
    assert _do(algo_gtt.maintain) == []
    _ltp("ACME", 108.5)
    ev = _do(algo_gtt.maintain)
    assert [(x["event"], x["symbol"]) for x in ev] == [("REPICK", "ACME")] and "8.5% above" in ev[0]["reason"]


def test_with_the_switch_on_a_setup_already_far_above_its_buy_is_not_rested(rs, monkeypatch, tmp_path):
    from tests.test_kite_formula_fix_2026_11_16 import _ltp
    _cfg(tmp_path, retest_repick={"enabled": True, "max_above_pct": 8})
    _ltp("ACME", 110.0)
    _ltp("GAMMA", 52.0)
    e = _resting(monkeypatch, SETUPS)
    assert e["symbol"] == "GAMMA"


def test_rested_sessions_counts_like_the_validity(rs):
    from orders.algo_gtt import _valid_until, rested_sessions
    from utils.trading_calendar import is_trading_day
    d = date.today()
    while not is_trading_day(d):
        d -= timedelta(days=1)
    assert rested_sessions(f"{d}T10:00:00", d) == 1
    assert rested_sessions(f"{d}T16:00:00", d) == 0                     # made after the close: starts the next session
    last = date.fromisoformat(_valid_until(d, 3, datetime.combine(d, datetime.min.time()).replace(hour=10)))
    assert rested_sessions(f"{d}T10:00:00", last) == 3
    assert rested_sessions("not a time") == 0


def test_the_plan_lists_the_stranded_retest_buys(rs, monkeypatch):
    from orders import session_restructure as R
    from tests.test_kite_formula_fix_2026_11_16 import _ltp
    e = _resting(monkeypatch, SETUPS)
    _age(e["dummy_id"], _placed(4))
    _ltp("ACME", 105.0)
    st = _do(R.plan)["stranded_retests"]
    assert [(x["session"], x["symbol"], x["buy"], x["rested_days"], x["above_pct"]) for x in st] == \
        [("S3", "ACME", 100.0, 4, 5.0)]


def test_the_restructure_refuses_outside_paper_and_on_the_viewer(rs, monkeypatch):
    import orders.environment as E
    from orders import session_restructure as R
    monkeypatch.setattr(E, "broker_env", lambda: "LIVE")
    assert _do(R.plan)["paper"] is False
    with pytest.raises(ValueError, match="PAPER"):
        _do(R.apply, ack=True)
    monkeypatch.setattr(E, "broker_env", lambda: "PAPER")
    with pytest.raises(ValueError, match="unknown step"):
        _do(R.apply, ack=True, steps=["everything"])
    from ops import role
    monkeypatch.setattr(role, "is_viewer", lambda: True)
    with pytest.raises(Exception, match="Session restructure"):
        _do(R.apply, ack=True)


def test_the_command_line_plan_prints_each_session_and_the_new_ones(rs, monkeypatch, capsys):
    from orders import session_restructure as R
    _vps_like(rs)
    R._print(_do(R.plan))
    out = capsys.readouterr().out
    assert "S3" in out and "WAIT" in out and "NEW S11" in out and "Breakouts (retest K1) #2" in out
    assert "LATER" in out and "S5 release after their trades close" in out
    R._print(_do(R.apply, ack=True)["after"])
    assert "NEW S13" not in capsys.readouterr().out                    # nothing more fits until S5 releases


def test_rollback_ends_the_new_sessions_and_puts_the_top_ups_limits_and_budgets_back(rs):
    from orders import arms, session_restructure as R
    from orders import sessions
    _vps_like(rs)
    _do(R.apply, ack=True, run=True)
    dry = _do(R.rollback)
    assert dry["dry_run"] and dry["would_undo"]["end_sessions"] == ["S11", "S12"]
    assert dry["would_undo"]["top_ups"] == [("S3", 20000.0)] and dry["would_undo"]["loss_limits"] == {"S3": 2700.0}
    assert set(dry["would_undo"]["budgets"]) == {"S3", "S4", "S9"}
    assert _do(sessions.get_session, "S11")["status"] == "RUNNING"                 # a dry run writes nothing
    out = _do(R.rollback, ack=True)
    assert out["skipped"] == {}
    for sid in ("S11", "S12"):
        s = _do(sessions.get_session, sid)
        assert (s["status"], s["auto_pick"], s["start_capital"]) == ("PAUSED", 0, None)
    L3 = _do(sessions.ledger, "S3")
    assert (L3["capital"], L3["transfers"]) == (45000.0, 20000.0) and L3["open"][0]["symbol"] == "ACME"
    assert _do(sessions.get_session, "S3")["max_loss_value"] == 2700.0
    assert all(_do(arms.get, s)["risk_budget_pct"] == 2.5 for s in ("S3", "S4", "S9"))
    assert _do(sessions.spare_paper_cash)["spare"] == 60000.0                      # as before the apply
    again = _do(R.rollback, ack=True)
    assert again["undone"] == [] and again["skipped"] == {}
    assert len(_do(R.runs)) == 3 and _do(R.runs)[-1]["rollback"]


def test_the_command_refuses_to_change_a_sqlite_database(tmp_path):
    """Live ATIP is PostgreSQL: run without the service's environment, the command would fall back to the app folder's
    SQLite file. It says which database it reads, and --ack there is refused before anything connects."""
    import os
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if k not in ("ATIP_DATABASE_URL", "DATABASE_URL")}
    env["PYTHONPATH"] = str(root)
    (tmp_path / "atip_data").mkdir()
    r = subprocess.run([sys.executable, "-m", "orders.session_restructure", "--apply", "--ack"], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode != 0 and "Database: SQLite" in r.stderr and "refused" in r.stderr
    assert not (tmp_path / "atip_data" / "atip.db").exists()                       # nothing was opened
