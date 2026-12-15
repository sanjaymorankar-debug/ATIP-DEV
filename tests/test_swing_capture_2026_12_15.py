"""Swing capture (15 Dec 2026): swing detection, the ATR exits and half-booking in the simulator and in the order path,
the price-basis guard, rotation advice, the stored missed-swing view, and no look-ahead in the signals. Orders run
orders.rules -> orders.broker -> orders.paper on a throwaway database (the `paper` fixture)."""

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from tests.test_session_pools import _conn, _do, _pool, _tick
from tests.test_w39_qa_suite import _rule, paper  # noqa: F401  (pytest fixture)

from research.swing_capture import data as D, sim as S, strategies as T, swings as SW


def _days(n, start="2025-01-01"):
    return [str(d.date()) for d in pd.bdate_range(start, periods=n)]


def _panel(closes: dict, spread=1.0, volume=1e6):
    n = len(next(iter(closes.values())))
    idx = _days(n)
    c = pd.DataFrame(closes, index=idx, dtype=float)
    return {"open": c.copy(), "high": c + spread, "low": c - spread, "close": c,
            "volume": pd.DataFrame(volume, index=idx, columns=c.columns)}


def _random_panel(n=300, syms=6, seed=7):
    rng = np.random.default_rng(seed)
    idx = _days(n)
    cols = [f"S{i}X" for i in range(syms)]
    c = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0.001, 0.025, (n, syms)), axis=0)), index=idx, columns=cols)
    o = c.shift(1).fillna(c) * (1 + rng.normal(0, 0.005, (n, syms)))
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.01, (n, syms))))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.01, (n, syms))))
    v = pd.DataFrame(rng.integers(5e5, 3e6, (n, syms)).astype(float), index=idx, columns=cols)
    return {"open": o, "high": h, "low": l, "close": c, "volume": v}


# -- swing detection ------------------------------------------------------------------------------------------------

def test_a_known_up_swing_is_found_once_with_its_ends():
    path = [100.0] * 30 + [99, 98, 97, 96, 95] + [97, 99, 101, 103, 105, 107, 109, 111] + [110.0] * 20
    p = _panel({"UP": path}, spread=0.5, volume=2e6)
    ind = D.indicators(p)
    f = SW.find(p, ind, SW.SETTINGS["B"], sides=(1,))
    assert len(f) == 1
    s = f.iloc[0]
    assert s["start_price"] == 94.5 and s["end_price"] == 111.5 and s["move_pct"] == pytest.approx(17.99, abs=0.01)
    assert 3 <= s["days"] <= 20
    assert not len(SW.find(p, ind, SW.SwingConfig("X", min_pct=30, mode="both"), sides=(1,)))     # threshold holds
    thin = _panel({"UP": path}, spread=0.5, volume=100)
    assert not len(SW.find(thin, D.indicators(thin), SW.SETTINGS["B"], sides=(1,)))               # illiquid: not counted


# -- ATR stop, trailing stop and half-booking -----------------------------------------------------------------------

def _run(closes, exit_, spread=1.0):
    p = _panel({"A": closes}, spread=spread)
    ind = D.indicators(p)
    P = {k: p[k].to_numpy(float) for k in ("open", "high", "low", "close")}
    I = {k: ind[k].to_numpy(float) for k in ("atr", "sma5")}
    orders = {19: [S.Order(0, 19, 0.0, kind="open", exit=exit_, max_gap=5.0)]}
    return S.simulate(P, I, orders, 19, len(closes), slots=1, slippage_bps=0)["trades"]


def test_the_atr_stop_is_two_atr_under_the_fill():
    t = _run([100.0] * 21 + [97, 94, 92, 92, 92], T.ATR_EXIT)          # ATR 2 % -> stop 4 %: 96, hit on the day's low
    assert len(t) == 1 and t.iloc[0]["why"] == "stop" and t.iloc[0]["exit"] == pytest.approx(96.0)
    gap = _run([100.0] * 21 + [92, 92, 92], T.ATR_EXIT)                # opens under the stop: filled at the open
    assert gap.iloc[0]["exit"] == pytest.approx(92.0)


def test_the_trail_keeps_most_of_a_run_up():
    path = [100.0] * 21 + [103, 106, 109, 112, 115, 118, 112, 108, 104, 100]
    t = _run(path, T.ATR_EXIT)
    r = t.iloc[0]
    assert r["why"] == "trail" and r["gross_pct"] > 8                   # trails 3 x ATR (6 %) under the 119 high
    assert r["exit"] == pytest.approx(119 * 0.94, rel=0.02)


def test_half_is_booked_at_two_atr_and_the_rest_runs():
    path = [100.0] * 21 + [103, 106, 109, 112, 100, 95, 95]
    whole, half = _run(path, T.ATR_EXIT), _run(path, T.ATR_PARTIAL)
    assert len(half) == 1 and half.iloc[0]["qty"] == whole.iloc[0]["qty"]
    assert half.iloc[0]["net"] != pytest.approx(whole.iloc[0]["net"])


def test_the_arm_has_the_same_atr_levels_as_the_backtest(temp_db):
    from db.schema import init_db
    from orders import arms
    init_db()
    c = _conn()
    for d in _days(20):
        c.execute("INSERT INTO prices_daily (symbol, date, open, high, low, close, volume, series) "
                  "VALUES ('A', ?, 100, 102, 98, 100, 1000, 'EQ')", (d,))
    c.commit()
    atrp = arms.atr_pct(c, "A", _days(20)[-1])
    x = arms.exit_params(c, arms.ATR_SWING, "A", _days(20)[-1])
    c.close()
    e = T.ATR_EXIT
    assert atrp == pytest.approx(4.0)
    assert x["stop_pct"] == S.atr_spec(e.stop_atr, atrp) == 8.0
    assert x["trail_after_pct"] == S.atr_spec(e.trail_after_atr, atrp) == 8.0
    assert x["trail_pct"] == S.atr_spec(e.trail_atr, atrp) == 12.0
    assert x["max_days"] == e.max_days == 20 and x["partial_pct"] is None


def test_partial_needs_a_level_and_cannot_go_with_a_target():
    from orders import arms
    ok = dict(arms.ATR_SWING, partial={"at": {"type": "atr", "mult": 2, "min": 3, "max": 20}, "split": 0.5})
    arms._validate(ok)
    with pytest.raises(ValueError, match="partial"):
        arms._validate(dict(ok, target_pct=10))
    with pytest.raises(ValueError, match="split"):
        arms._validate(dict(ok, partial={"at": {"type": "pct", "value": 5}, "split": 1}))


def _bars(sym, n=20, close=100.0):
    c = _conn()
    for i in range(n, 0, -1):
        d = str(date.today() - timedelta(days=i))
        c.execute("INSERT OR REPLACE INTO prices_daily (symbol, date, open, high, low, close, volume, series) "
                  "VALUES (?, ?, ?, ?, ?, ?, 1000, 'EQ')", (sym, d, close, close + 2, close - 2, close))
    c.commit(); c.close()


def test_a_partial_arm_sells_half_and_keeps_a_stop_on_the_rest(paper):
    from orders import arms, rules, sessions
    _pool("S1")
    _bars("ACME")
    arm = dict(arms.ATR_SWING, partial={"at": {"type": "pct", "value": 5}, "split": 0.5}, regime_gate=None,
               min_buy_value=1000)
    _do(arms.set_arm, "S1", arm)
    r = _rule(symbol="ACME", trigger_value=100.0, require_confirmation=False)
    _do(sessions.link_rule, "S1", r["id"])
    assert rules.get_rule(r["id"])["bracket_partial"] == 1
    _tick(paper, ACME=100.0)
    qty = rules.get_rule(r["id"])["execution_quantity"]
    legs = {l["role"]: l for l in rules.list_rules() if l.get("parent_rule_id") == r["id"]}
    assert legs["TARGET"]["quantity_value"] == int(qty * 0.5) and legs["STOP"]["quantity_value"] == qty
    assert sum(1 for l in rules.list_rules() if l.get("parent_rule_id") == r["id"]) == 2    # no second target
    _tick(paper, ACME=105.0)
    held = _do(sessions.ledger, "S1")["open"][0]
    assert held["qty"] == qty - int(qty * 0.5)
    stop = next(l for l in rules.list_rules() if l.get("parent_rule_id") == r["id"] and l["role"] == "STOP"
                and l["status"] == "ACTIVE")
    assert stop["quantity_value"] == held["qty"]


def test_atr_swing_is_a_dry_run_and_refuses_retest_sessions(paper):
    from orders import arms, sessions
    _do(sessions.seed)
    _do(arms.apply_defaults)
    out = _do(arms.apply_atr_swing, ["S1"])
    assert out["dry_run"] and "S1" in out["would_change"]
    assert _do(arms.get, "S1")["label"] != arms.ATR_SWING["label"] or _do(arms.get, "S1").get("max_days") != 20
    with pytest.raises(ValueError, match="retest"):
        _do(arms.apply_atr_swing, ["S3"], ack=True)
    assert _do(arms.apply_atr_swing, ["S1"], ack=True)["changed"] == ["S1"]
    assert _do(arms.get, "S1")["max_days"] == 20


# -- price-basis guard ----------------------------------------------------------------------------------------------

def _insert(sym, closes, source="nse"):
    c = _conn()
    for d, px in zip([str(date.today() - timedelta(days=len(closes) - i)) for i in range(len(closes))], closes):
        c.execute("INSERT OR REPLACE INTO prices_daily (symbol, date, open, high, low, close, volume, series, source) "
                  "VALUES (?, ?, ?, ?, ?, ?, 1000, 'EQ', ?)", (sym, d, px, px, px, px, source))
    c.commit(); c.close()


def test_the_guard_holds_a_mixed_price_basis_not_a_real_move(temp_db, tmp_path, monkeypatch):
    import json
    from db.schema import init_db
    from orders import price_guard
    init_db()
    _insert("SAW", [100.0] * 20 + [66.0] + [100.0] * 5)          # one row on another basis
    _insert("SPLIT", [500.0] * 20 + [50.0] * 5)                  # a split left unadjusted
    _insert("CRASH", [100.0] * 20 + [72.0] * 5)                  # a real 28 % fall
    c = _conn()
    assert "sawtooth" in price_guard.check(c, "SAW")
    assert "level shift" in price_guard.check(c, "SPLIT")
    assert price_guard.check(c, "CRASH") is None and price_guard.check(c, "NOSUCH") is None
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"price_basis_guard": {"enabled": False}}))
    monkeypatch.setattr(price_guard, "CONFIG_PATH", cfg)
    assert price_guard.check(c, "SPLIT") is None
    c.close()


# -- rotation advice ------------------------------------------------------------------------------------------------

def test_rotation_pairs_the_weakest_loser_and_sells_nothing():
    from orders.rotation import suggest
    pos = [{"session": "S1", "symbol": "A", "score": 55, "days": 9, "pnl_pct": -1.0},
           {"session": "S2", "symbol": "B", "score": 52, "days": 2, "pnl_pct": -2.0},     # too new
           {"session": "S3", "symbol": "C", "score": 50, "days": 9, "pnl_pct": 1.0}]      # in profit
    cands = [{"symbol": "A", "score": 70}, {"symbol": "D", "score": 66}]
    out = suggest(pos, cands, 5, 5)
    assert [(o["out"], o["in"]) for o in out] == [("A", "D")]
    assert suggest(pos, [{"symbol": "D", "score": 58}], 5, 5) == []


# -- the stored missed-swing view -----------------------------------------------------------------------------------

def test_a_run_is_stored_and_the_page_shows_it(temp_db):
    from db.schema import init_db
    from dashboard.swings_routes import card_html, page_html
    from research.swing_capture import live
    init_db()
    path = [100.0] * 30 + [99, 98, 97, 96, 95] + [97, 99, 101, 103, 105, 107, 109, 111] + [110.0] * 20
    days = [str(date.today() - timedelta(days=len(path) - i)) for i in range(len(path))]
    c = _conn()
    for d, px in zip(days, path):
        c.execute("INSERT INTO prices_daily (symbol, date, open, high, low, close, volume, series, source) "
                  "VALUES ('UPCO', ?, ?, ?, ?, ?, 2000000, 'EQ', 'nse')", (d, px, px + .5, px - .5, px))
        c.execute("INSERT INTO ai_scores (symbol, date, atip_score, `signal`) VALUES ('UPCO', ?, 45, 'WAIT')", (d,))
    c.commit()
    res = live.build(c, "B", since=days[0])
    run = live.store(c, res)
    d = live.latest(c, "B")
    assert d["run"] == run and d["summary"]["swings_up"] == 1 and d["rows"][0]["symbol"] == "UPCO"
    assert d["rows"][0]["stage"] == "b2"                              # ATIP under 50 while it ran
    html = page_html(c)
    assert "UPCO" in html and "Open positions" in html and "advice only" in html
    assert "0 of 1" in card_html(c)
    c.close()


# -- no look-ahead, and live picks match the backtest ---------------------------------------------------------------

def _books(p):
    ind = D.indicators(p)
    rank = ind["ret60"]
    scores = pd.DataFrame(60.0, index=p["close"].index, columns=p["close"].columns)
    masks = {"breakout": T.breakout(p, ind), "pullback": T.pullback(p, ind), "squeeze": T.squeeze(p, ind),
             "mean": T.mean_reversion(p, ind), "fill": T.rank_fill_mask(p, ind, scores, scores - 20)}
    return ind, masks, {k: T.orders(m, rank, T.ATR_EXIT, atr_pct=ind["atr_pct"]) for k, m in masks.items()}


def test_signals_up_to_a_day_do_not_change_when_later_data_does():
    p = _random_panel()
    cut = 220
    rng = np.random.default_rng(1)
    bad = {k: v.copy() for k, v in p.items()}
    for v in bad.values():
        v.iloc[cut + 1:] = v.iloc[cut + 1:] * rng.uniform(0.2, 5.0, v.iloc[cut + 1:].shape)
    a_ind, a_masks, a_books = _books(p)
    b_ind, b_masks, b_books = _books(bad)
    for k in a_ind:
        pd.testing.assert_frame_equal(a_ind[k].iloc[:cut + 1], b_ind[k].iloc[:cut + 1], check_names=False) \
            if isinstance(a_ind[k], pd.DataFrame) else \
            pd.testing.assert_series_equal(a_ind[k].iloc[:cut + 1], b_ind[k].iloc[:cut + 1], check_names=False)
    for k in a_masks:
        pd.testing.assert_frame_equal(a_masks[k].iloc[:cut + 1], b_masks[k].iloc[:cut + 1])
        key = lambda b: {t: [(o.sym, o.max_gap) for o in v] for t, v in b.items() if t <= cut}
        assert key(a_books[k]) == key(b_books[k])


def test_ten_sessions_fill_and_the_faulty_price_history_is_passed_over(paper, monkeypatch):
    import data.dhan
    from orders import sessions
    from tests.test_kite_formula_fix_2026_11_16 import _ltp, _pick, _sessions, _signals
    monkeypatch.setattr(data.dhan, "fetch_live_quotes", lambda *a, **k: None)
    from orders import broker, rules
    for mod in (rules, broker):
        monkeypatch.setattr(mod, "get_security_id", lambda sym: "1000")
    names = [f"SW{i:02d}" for i in range(12)]
    for i, sym in enumerate(names):                              # twenty clean earlier bars each; SW00 has a split
        _insert(sym, [100.0] * 20 if i else [1000.0] * 20)
    _sessions(*[f"S{i}" for i in range(1, 11)])
    _signals(**{sym: (90 - i, "BUY", 100.0) for i, sym in enumerate(names)})
    out = _pick()
    bought = sorted(e["symbol"] for e in out.values() if e.get("symbol"))
    assert bought == names[1:11], out                            # ten filled by rank; SW00 skipped, SW11 not needed
    assert len(_do(sessions.list_sessions)["sessions"]) >= 10


def test_the_backtest_ranks_the_stocks_the_live_picker_ranks(temp_db):
    from db.schema import init_db
    from orders import autopick
    init_db()
    days = [str(date.today() - timedelta(days=i)) for i in range(25, 0, -1)]
    rng = np.random.default_rng(3)
    atip = {f"M{i:02d}": float(a) for i, a in enumerate(rng.permutation(np.arange(50, 80)))}
    cri = {s: (80.0 if i % 7 == 0 else 40.0) for i, s in enumerate(atip)}
    c = _conn()
    for s in atip:
        for d in days:
            c.execute("INSERT INTO prices_daily (symbol, date, open, high, low, close, volume, series) "
                      "VALUES (?, ?, 100, 101, 99, 100, 1000000, 'EQ')", (s, d))
        c.execute("INSERT INTO ai_scores (symbol, date, atip_score, cri, `signal`) VALUES (?, ?, ?, ?, 'HOLD')",
                  (s, days[-1], atip[s], cri[s]))
    c.execute("INSERT OR REPLACE INTO session_settings (key, value) VALUES ('autopick_rank_fill', 'on')") \
        if not autopick.rank_fill_enabled(c) else None
    c.commit()
    live = [r["symbol"] for r in autopick.candidates(c, date.today())["rows"]][:10]
    p = D.load_panel(c, list(atip), clean=False)
    c.close()
    frame = lambda m: pd.DataFrame([m] * len(p["close"]), index=p["close"].index)[list(p["close"].columns)]
    mask = T.rank_fill_mask(p, D.indicators(p), frame(atip), frame(cri))
    book = T.orders(mask, frame(atip), T.ATR_EXIT)[len(p["close"]) - 1]
    assert live == [p["close"].columns[o.sym] for o in book][:10]
