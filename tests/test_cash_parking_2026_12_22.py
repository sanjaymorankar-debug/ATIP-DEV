"""Cash parking (owner 22 Dec 2026, "use idle cash to increase profit", Phase 1): orders/cash_parking.py.

    what may be parked      spare paper cash less the capital plan's buffer less `keep`; never a session's cash
    parking                 MARKET CNC buys tagged ATIP-PARK through orders/broker (order_log, risk limits, kill
                            switch), split under max_order, dry run unless ack
    retiring flat sessions  end_pool only for a session with auto-pick off, no open trade and no waiting entry
    the daily run           off unless enabled; PAPER only; halted -> nothing
    the books               the holding and its income from its own fills; the P&L page keeps the parking trip out
                            of its win rate; the ledger shows the parked value; reconciliation explains the fills

Phase 2 (sweep_sessions): the cash in hand above `keep` is parked, the sessions' idle cash included; parked money
counts as spare cash; a PAPER buy that finds the cash in hand short sells just enough of it first (orders/broker).

Orders run orders.broker -> orders.paper for real on a throwaway database (the `paper` fixture)."""

import json

import pytest

from tests.test_w39_qa_suite import paper  # noqa: F401  (pytest fixture)

SYM = "LIQUIDCASE"


@pytest.fixture
def cp(paper, tmp_path, monkeypatch):
    """The paper fixture (Rs 1,00,000, no charges, no slippage) plus a security id and a quote for LIQUIDCASE, and a
    cash_parking block the test can rewrite with set_cfg()."""
    import orders.broker as B
    import orders.cash_parking as CP
    from orders import rules

    def security_id(symbol):
        return {"security_id": "500001", "exchange": "NSE_EQ"} if str(symbol).upper() in {"ACME", SYM} else None

    monkeypatch.setattr(rules, "get_security_id", security_id)
    monkeypatch.setattr(B, "get_security_id", security_id)
    cfg = tmp_path / "cash-parking.json"
    monkeypatch.setattr(CP, "CONFIG_PATH", cfg)

    def set_cfg(**block):
        cfg.write_text(json.dumps({"cash_parking": {"symbol": SYM, "keep": 0, "min_order": 1000, **block}}),
                       encoding="utf-8")

    set_cfg()
    paper.prices[SYM] = 100.0
    _close(SYM, 100.0)
    paper.set_cfg = set_cfg
    return paper


def _conn():
    from db.schema import get_connection
    return get_connection()


def _do(fn, *a, **k):
    c = _conn()
    try:
        return fn(c, *a, **k)
    finally:
        c.close()


def _close(sym, px):
    from datetime import date
    c = _conn()
    c.execute("INSERT OR REPLACE INTO prices_daily (symbol, date, open, high, low, close, volume, series) "
              "VALUES (?, ?, ?, ?, ?, ?, 1000, 'EQ')", (sym, str(date.today()), px, px, px, px))
    c.commit()
    c.close()


def _pools(n=2, capital=25000.0, auto_pick=False):
    from orders import sessions
    c = _conn()
    try:
        sessions.setup_pools(c, capital, total=capital * n)
        for i in range(1, n + 1):
            sessions.update_session(c, f"S{i}", {"auto_pick": auto_pick})
        c.commit()
    finally:
        c.close()


def _spare():
    from orders import sessions
    return _do(sessions.spare_paper_cash)


# -- settings and what may be parked -----------------------------------------------------------------------------------

def test_settings_defaults_and_bad_figures(cp):
    import orders.cash_parking as CP
    cp.set_cfg()
    s = CP.settings()
    assert s["enabled"] is False and s["symbol"] == SYM and s["max_order"] == 95000.0 and s["retire_when_flat"] == []
    cp.set_cfg(keep="lots")
    with pytest.raises(ValueError, match="keep"):
        CP.settings()
    cp.set_cfg(keep=-1)
    with pytest.raises(ValueError, match="negative"):
        CP.settings()
    cp.set_cfg(min_order=5000, max_order=1000)
    with pytest.raises(ValueError, match="max_order"):
        CP.settings()
    cp.set_cfg(retire_when_flat="s1, s5")
    assert CP.settings()["retire_when_flat"] == ["S1", "S5"]


def test_parkable_is_the_spare_cash_less_keep_never_a_sessions_money(cp):
    import orders.cash_parking as CP
    _pools(2)                                   # S1, S2 own Rs 50,000 of the Rs 1,00,000
    cp.set_cfg(keep=20000)
    p = _do(CP.parkable)
    assert p["spare"] == 50000 and p["buffer"] == 0 and p["keep"] == 20000 and p["parkable"] == 30000
    cp.set_cfg(keep=60000)
    assert _do(CP.parkable)["parkable"] == 0


def test_the_capital_plan_buffer_is_left_in_cash(cp, tmp_path, monkeypatch):
    import orders.capital_plan as CPL
    import orders.cash_parking as CP
    plan = tmp_path / "plan.json"
    _pools(2)                                   # before the plan: its 10 % session cap would refuse Rs 25,000
    plan.write_text(json.dumps({"paper_capital_plan": {"cash_buffer_pct": 10}}), encoding="utf-8")
    monkeypatch.setattr(CPL, "CONFIG_PATH", plan)
    p = _do(CP.parkable)
    assert p["buffer"] == 10000 and p["parkable"] == 40000      # 50,000 spare - 10 % of the 1,00,000 pool


# -- parking -----------------------------------------------------------------------------------------------------------

def test_dry_run_places_nothing(cp):
    import orders.cash_parking as CP
    _pools(2)
    plan = _do(CP.park)
    assert plan["orders"] and all(o["status"] == "DRY_RUN" for o in plan["orders"])
    assert _do(CP.holding)["qty"] == 0 and _spare()["spare"] == 50000


def test_park_buys_with_the_spare_cash_only_and_logs_it(cp):
    import orders.cash_parking as CP
    _pools(2)
    cp.set_cfg(keep=10000)
    before = _spare()
    plan = _do(CP.park, ack=True)
    o = plan["orders"][0]
    assert o["status"] == "PLACED" and o["filled"] == 398 and o["price"] == 100.0   # floor(40,000 / 100.3)
    h = _do(CP.holding)
    assert h["qty"] == 398 and h["cost"] == 39800.0 and h["value"] == 39800.0 and h["income"] == 0.0
    after = _spare()
    assert after["sessions"] == before["sessions"]                    # no session's cash moved
    assert after["paper_balance"] == pytest.approx(100000 - 39800) and after["parked"] == 39800.0
    assert after["spare"] == pytest.approx(50000)                     # parked money is still spare cash (Phase 2)
    assert _do(CP.parkable)["parkable"] < 1000                        # and is not parked twice (Rs 200 rounding)
    c = _conn()
    try:
        tag = c.execute("SELECT tag FROM paper_order WHERE symbol = ?", (SYM,)).fetchone()[0]
        log = c.execute("SELECT status, session_id FROM order_log WHERE symbol = ?", (SYM,)).fetchone()
        row = c.execute("SELECT action, status, qty FROM cash_parking_log").fetchone()
    finally:
        c.close()
    assert tag == "ATIP-PARK" and tuple(log) == ("PLACED", "PARK") and tuple(row) == ("PARK", "PLACED", 398)


def test_large_amounts_split_under_max_order(cp):
    import orders.cash_parking as CP
    cp.set_cfg(max_order=30000)
    plan = _do(CP.park, ack=True)                       # no pools: all Rs 1,00,000 is spare
    assert [o["filled"] for o in plan["orders"]] == [299, 299, 299, 100]      # the last: 10,030.90 / 100.3
    assert _do(CP.holding)["qty"] == 997 and _spare()["spare"] >= 0


def test_under_the_minimum_waits(cp):
    import orders.cash_parking as CP
    _pools(4)                                           # Rs 1,00,000 all in sessions: nothing spare
    plan = _do(CP.park, ack=True)
    assert plan["orders"] == [] and "minimum" in plan["skipped"]


def test_no_price_skips(cp):
    import orders.cash_parking as CP
    cp.set_cfg(symbol="NOPRICE")
    plan = _do(CP.park, ack=True)
    assert plan["orders"] == [] and "no price" in plan["skipped"]


def test_paper_only(cp, monkeypatch):
    import orders.cash_parking as CP
    monkeypatch.setattr(CP, "_paper", lambda: False)
    with pytest.raises(ValueError, match="PAPER only"):
        _do(CP.park, ack=True)
    with pytest.raises(ValueError, match="PAPER only"):
        _do(CP.unpark, all_=True, ack=True)
    cp.set_cfg(enabled=True)
    assert CP.run_scheduled()["status"] == "SKIPPED"


def test_a_halt_stops_the_run(cp, tmp_path):
    import orders.cash_parking as CP
    import orders.risk as R
    R.HALT_FLAG.write_text("test halt", encoding="utf-8")
    cp.set_cfg(enabled=True)
    out = CP.run_scheduled()
    assert out["status"] == "SKIPPED" and "halted" in out["reason"]
    assert _do(CP.holding)["qty"] == 0


# -- unparking and the holding's income -----------------------------------------------------------------------------

def test_unpark_and_income(cp):
    import orders.cash_parking as CP
    cp.set_cfg(max_order=95000)
    _do(CP.park, 10030, ack=True)                       # 100 units at 100
    _close(SYM, 101.0)
    cp.prices[SYM] = 101.0
    h = _do(CP.holding)
    assert h["qty"] == 100 and h["unrealised"] == pytest.approx(100.0) and h["income"] == pytest.approx(100.0)
    with pytest.raises(ValueError, match="how much"):
        _do(CP.unpark, ack=True)
    out = _do(CP.unpark, 5000, ack=True)                # 50 units
    assert out["orders"][0]["filled"] == 50
    out = _do(CP.unpark, all_=True, ack=True)
    assert out["orders"][0]["filled"] == 50
    h = _do(CP.holding)
    assert h["qty"] == 0 and h["realised"] == pytest.approx(100.0) and h["income"] == pytest.approx(100.0)
    assert _do(CP.unpark, all_=True, ack=True)["skipped"] == "nothing is parked"


# -- retiring flat sessions ----------------------------------------------------------------------------------------

def test_retire_only_a_flat_session_with_auto_pick_off(cp):
    import orders.cash_parking as CP
    from orders import sessions
    _pools(2)
    c = _conn()
    try:
        sessions.update_session(c, "S2", {"auto_pick": True})
        c.commit()
    finally:
        c.close()
    dry = _do(CP.retire_flat, ["S1", "S2", "S9"])
    st = {r["session"]: r for r in dry}
    assert st["S1"]["ready"] and not st["S1"].get("ended")
    assert not st["S2"]["ready"] and "auto-pick" in st["S2"]["why"]
    assert not st["S9"]["ready"]                         # no pool
    assert _spare()["spare"] == 50000                    # the dry run ended nothing
    done = _do(CP.retire_flat, ["S1", "S2"], ack=True)
    assert [r["session"] for r in done if r.get("ended")] == ["S1"]
    assert _spare()["spare"] == 75000
    again = _do(CP.retire_flat, ["S1"], ack=True)[0]
    assert again.get("done") and not again.get("ended")


def test_a_session_holding_a_trade_is_not_retired(cp, monkeypatch):
    import orders.cash_parking as CP
    from orders import sessions
    _pools(1)
    monkeypatch.setattr(sessions, "_has_open_trade", lambda *a, **k: True)
    st = _do(CP.retire_flat, ["S1"], ack=True)[0]
    assert not st["ready"] and "open trade" in st["why"] and _spare()["spare"] == 75000


def test_the_daily_run_retires_then_parks(cp):
    import orders.cash_parking as CP
    _pools(2)
    cp.set_cfg(enabled=True, keep=0, retire_when_flat=["S1"])
    out = CP.run_scheduled()
    assert out["status"] == "SUCCESS" and out["retired"] == ["S1"]
    assert out["rows"] == 747                            # floor(75,000 / 100.3)
    assert _do(CP.holding)["qty"] == 747
    cp.set_cfg(enabled=False)
    assert CP.run_scheduled()["status"] == "SKIPPED"


# -- the books --------------------------------------------------------------------------------------------------------

def test_the_pnl_page_keeps_parking_out_of_the_win_rate(cp):
    import orders.cash_parking as CP
    from portfolio import paper_report
    _do(CP.park, 10030, ack=True)
    _close(SYM, 99.0)
    cp.prices[SYM] = 99.0
    _do(CP.unpark, all_=True, ack=True)                 # a closed losing parking trip
    r = _do(paper_report.report)
    assert r["closed"] == 0 and r["wins"] == 0 and r["win_rate_pct"] is None and r["trade_list"] == []
    assert r["parking"]["trips"] == 1 and r["parking"]["booked"] == pytest.approx(-100.0)
    assert r["booked"] == pytest.approx(-100.0)         # still in the money figures


def test_ledger_funds_show_the_parked_money(cp):
    import orders.cash_parking as CP
    from accounting import ledger
    _do(CP.park, 10030, ack=True)
    v = _do(ledger.funds)["VIRTUAL"]
    assert v["parked_symbol"] == SYM and v["parked_value"] == 10000.0 and v["parking_income"] == 0.0


def test_reconciliation_explains_the_parking_fills(cp):
    import orders.cash_parking as CP
    from execution.reconcile import reconcile_paper
    _do(CP.park, 10030, ack=True)
    out = _do(reconcile_paper)
    assert not [b for b in out["breaks"] if b.get("symbol") == SYM]


def test_status_reports_everything(cp):
    import orders.cash_parking as CP
    _pools(1)
    cp.set_cfg(retire_when_flat=["S1"])
    st = _do(CP.status)
    assert st["env_paper"] and st["holding"]["qty"] == 0 and st["cash"]["spare"] == 75000
    assert st["retire"][0]["session"] == "S1" and st["retire"][0]["ready"]


def test_the_scheduler_runs_it_at_15_20():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "pipeline" / "scheduler.py").read_text()
    assert 'schedule.every().day.at("15:20").do(_cash_parking)' in src
    assert 'run_job("cash_parking", run_scheduled)' in src


# -- Phase 2: the sessions' idle cash -----------------------------------------------------------------------------------

def _sweep(cp, keep=10000, pools=True):
    import orders.cash_parking as CP
    if pools:
        _pools(2)                                       # S1, S2: Rs 25,000 each of the Rs 1,00,000
    cp.set_cfg(sweep_sessions=True, keep=keep)
    room = _do(CP.parkable)
    assert room["mode"] == "sweep" and room["parkable"] == 100000 - keep
    plan = _do(CP.park, ack=True)
    assert sum(o["filled"] for o in plan["orders"]) == 897            # floor(90,000 / 100.3)
    return CP


def test_sweep_parks_the_sessions_idle_cash_and_their_books_do_not_move(cp):
    from orders import sessions
    _pools(2)
    before = {sid: _do(sessions.ledger, sid)["cash"] for sid in ("S1", "S2")}
    _sweep(cp, pools=False)
    sp = _spare()
    assert sp["paper_balance"] == pytest.approx(100000 - 89700) and sp["parked"] == 89700.0
    assert sp["spare"] == pytest.approx(50000) and sp["over_allocated"] == 0
    assert {sid: _do(sessions.ledger, sid)["cash"] for sid in ("S1", "S2")} == before


def test_a_session_buy_sells_parked_cash_first(cp):
    from orders.broker import place_buy_order
    CP = _sweep(cp)
    cp.prices["ACME"] = 100.0
    r = place_buy_order("ACME", 240, order_type="LIMIT", price=100.0, confirm=True, tag="ATIP-S1",
                        reference_price=100.0)                     # Rs 24,000: more than the Rs 10,300 in hand
    assert r["status"] == "PLACED"
    c = _conn()
    try:
        buy = c.execute("SELECT status, filled_qty FROM paper_order WHERE symbol = 'ACME'").fetchone()
        raise_row = c.execute("SELECT action, status, qty FROM cash_parking_log WHERE action = 'RAISE'").fetchone()
        sells = c.execute("SELECT COUNT(*) FROM paper_order WHERE symbol = ? AND transaction_type = 'SELL'",
                          (SYM,)).fetchone()[0]
    finally:
        c.close()
    assert tuple(buy) == ("TRADED", 240) and sells == 1
    assert raise_row[0] == "RAISE" and raise_row[1] == "PLACED" and raise_row[2] == 140   # ceil((24,196 - 10,300) / 99.7)
    h = _do(CP.holding)
    assert h["qty"] == 897 - 140
    c = _conn()
    try:                                    # the buy is S1's (its book counts it once a rule of S1 places it)
        assert c.execute("SELECT session_id FROM order_log WHERE symbol = 'ACME'").fetchone()[0] == "S1"
    finally:
        c.close()
    assert _spare()["over_allocated"] == 0


def test_no_sale_when_the_cash_in_hand_is_enough(cp):
    from orders.broker import place_buy_order
    _sweep(cp)
    cp.prices["ACME"] = 100.0
    r = place_buy_order("ACME", 50, order_type="LIMIT", price=100.0, confirm=True, tag="ATIP-S1", reference_price=100.0)
    assert r["status"] == "PLACED"
    c = _conn()
    try:
        assert c.execute("SELECT COUNT(*) FROM cash_parking_log WHERE action = 'RAISE'").fetchone()[0] == 0
    finally:
        c.close()


def test_ensure_cash_does_nothing_without_a_reason(cp, monkeypatch):
    import orders.cash_parking as CP
    assert CP.ensure_cash("ACME", 50000) is None                     # nothing parked
    _sweep(cp)
    assert CP.ensure_cash(SYM, 50000) is None                        # the parking ETF itself
    assert CP.ensure_cash("ACME", 0) is None
    assert CP.ensure_cash("ACME", 5000) is None                      # cash in hand covers it
    monkeypatch.setattr(CP, "_paper", lambda: False)
    assert CP.ensure_cash("ACME", 50000) is None                     # not PAPER


def test_a_failed_sale_leaves_the_funds_check_to_refuse(cp, monkeypatch):
    import orders.broker as B
    _sweep(cp)
    cp.prices["ACME"] = 100.0
    monkeypatch.setattr(B, "place_sell_order", lambda *a, **k: {"status": "FAILED", "error": "test"})
    r = B.place_buy_order("ACME", 240, order_type="LIMIT", price=100.0, confirm=True, tag="ATIP-S1",
                          reference_price=100.0)
    assert r["status"] == "BLOCKED_INSUFFICIENT_FUNDS"
    c = _conn()
    try:
        assert tuple(c.execute("SELECT action, status FROM cash_parking_log WHERE action = 'RAISE'").fetchone()) \
            == ("RAISE", "FAILED")
    finally:
        c.close()


def test_the_funds_page_counts_parked_money_outside_the_pools(cp):
    from accounting import ledger
    _sweep(cp)
    v = _do(ledger.funds)["VIRTUAL"]
    assert v["parked_value"] == 89700.0 and v["outside_pools_cash"] == pytest.approx(50000)


def test_end_to_end_a_session_entry_buys_its_whole_cash_after_the_sweep(cp):
    """A real session rule (orders.rules -> orders.broker -> orders.paper): S1's entry fires with only Rs 10,300 in
    hand, the parking ETF is sold first, S1 buys with its whole Rs 25,000 and its book is exactly as without parking."""
    import orders.cash_parking as CP
    from orders import rules
    from tests.test_session_pools import _entry, _ledger, _pool, _tick
    _pool("S1")
    cp.set_cfg(sweep_sessions=True, keep=10000)
    _do(CP.park, ack=True)
    assert _spare()["paper_balance"] == pytest.approx(100000 - 89700)
    r = _entry()
    _tick(cp, ACME=100.0)
    e = rules.get_rule(r["id"])
    assert e["status"] == rules.EXECUTED and e["execution_quantity"] == 250            # 25,000 / 100: whole cash
    L = _ledger()
    assert L["cash"] == 0 and L["open"][0]["qty"] == 250
    assert _do(CP.holding)["qty"] < 897                                               # some ETF was sold for it
    _tick(cp, ACME=103.0)                                                            # the target: all 250 go
    L = _ledger()
    assert L["open"] == [] and L["cash"] == 25750 and (L["closed"], L["wins"]) == (1, 1)
