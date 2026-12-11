"""
Options builder, 11 Dec 2026 (docs/reports/2026-12-11-options-swing-strategies): the 9 swing structures the audit
found missing, strikes picked by delta, and the later expiry calendars and diagonals buy.
"""
import datetime as dt
import re

import pytest

from quant import options_strategy as O
from quant.derivatives import bs_price

TODAY = dt.date(2026, 10, 7)
EXP = "2026-10-29"
FAR = "2026-11-26"
SPOT = 24130.0
NEW = ("calendar_spread", "call_diagonal", "collar", "risk_reversal", "synthetic_long", "jade_lizard",
       "call_ratio_backspread", "put_ratio_backspread", "put_broken_wing_butterfly")


def _chain(iv=0.16, step=50, exps=(EXP, FAR)):
    """A stored-chain look-alike: {(expiry, strike, kind): {price, iv, source}} priced with Black-Scholes."""
    out = {}
    for e in exps:
        T = (dt.date.fromisoformat(e) - TODAY).days / 365
        for i in range(-60, 61):
            K = float(round(SPOT / step) * step + i * step)
            for kind in ("CE", "PE"):
                out[(e, K, kind)] = {"price": round(bs_price(SPOT, K, T, O.RISK_FREE, iv,
                                                             "call" if kind == "CE" else "put"), 2),
                                     "iv": iv, "source": "test chain"}
    return out


def _analysed(key, method="delta", quotes=None):
    quotes = quotes if quotes is not None else _chain()
    legs = O.price_legs(O.build(key, SPOT, EXP, symbol="NIFTY", method=method, quotes=quotes, as_of=TODAY), quotes)
    return legs, O.analyse(legs, SPOT, lot_size=65, as_of=TODAY)


def test_the_nine_swing_structures_are_templates():
    for key in NEW:
        assert key in O.TEMPLATES and key in O.DELTA_LEGS, key
    listed = {t["key"]: t for t in O.templates()}
    assert set(NEW) <= set(listed) and len(listed) == len(O.TEMPLATES) == 27
    assert {k for k, t in listed.items() if t["expiries"] == 2} == {"calendar_spread", "call_diagonal"}
    assert set(O.DELTA_LEGS) == set(O.TEMPLATES), "every template can be built by delta"


@pytest.mark.parametrize("method", O.STRIKE_METHODS)
def test_every_template_builds_and_analyses_both_ways(method):
    for key in O.TEMPLATES:
        legs, a = _analysed(key, method)
        assert len(legs) == len(O.DELTA_LEGS[key]), key
        assert 0 <= a["probability_of_profit_pct"] <= 100, key
        assert all(l["strike"] is None or l["strike"] % 50 == 0 for l in legs), key


def test_delta_strikes_hit_their_targets():
    legs, _ = _analysed("iron_condor")
    lp, sp, sc, lc = (l["strike"] for l in legs)
    assert lp < sp < SPOT < sc < lc
    for leg, target in zip(legs, (0.10, 0.20, 0.20, 0.10)):
        got = float(re.search(r"\|Δ\| ([\d.]+)", leg["pick"]).group(1))
        assert abs(got - target) <= 0.03, leg
    legs, _ = _analysed("short_strangle")
    assert all("(target 0.16)" in l["pick"] for l in legs)


def test_delta_strikes_come_from_the_listed_chain():
    q = _chain(step=100)                                                     # only every 100 points listed
    legs = O.build("bull_put_spread", SPOT, EXP, symbol="NIFTY", method="delta", quotes=q, as_of=TODAY)
    assert all((EXP, l["strike"], l["kind"]) in q for l in legs)
    assert legs[1]["strike"] < legs[0]["strike"], "the bought put is further out than the sold one"


def test_steps_method_is_unchanged():
    assert O.build("iron_condor", SPOT, EXP, symbol="NIFTY") == O.build("iron_condor", SPOT, EXP, symbol="NIFTY",
                                                                       method="steps")
    legs = O.build("iron_condor", SPOT, EXP, symbol="NIFTY", width_steps=3)
    assert [l["strike"] for l in legs] == [23850, 24000, 24300, 24450]


def test_far_expiry_rules():
    assert O.far_expiry_for(EXP, ["2026-11-03", "2026-11-10", "2026-11-26"]) == "2026-11-26"   # first >= 21 days on
    assert O.far_expiry_for(EXP, ["2026-11-03", "2026-11-10"]) == "2026-11-10"                 # else the last one
    assert O.far_expiry_for(EXP, []) == "2026-11-26"                                           # else +28 days
    legs = O.build("calendar_spread", SPOT, EXP, symbol="NIFTY", quotes=_chain())
    assert [l["expiry"] for l in legs] == [EXP, FAR] and legs[0]["strike"] == legs[1]["strike"]
    legs = O.build("call_diagonal", SPOT, EXP, symbol="NIFTY", far_expiry="2026-12-31")
    assert legs[0]["expiry"] == "2026-12-31" and legs[0]["strike"] < legs[1]["strike"]
    with pytest.raises(O.StrategyError):
        O.build("calendar_spread", SPOT, EXP, far_expiry="2026-10-20")
    with pytest.raises(O.StrategyError):
        O.build("calendar_spread", SPOT, EXP, method="gamma")


def test_calendar_and_diagonal_are_covered_and_bounded():
    for key in ("calendar_spread", "call_diagonal"):
        legs, a = _analysed(key)
        assert a["first_expiry"] == EXP and not a["unlimited_loss"], key
        assert O.suitability(a["legs"], a)["tier"] != "Advanced", key        # the later call covers the sold one
    legs, _ = _analysed("call_diagonal")
    assert "(target 0.75)" in legs[0]["pick"] and legs[0]["strike"] < SPOT


def test_jade_lizard_credit_covers_the_call_spread():
    legs, a = _analysed("jade_lizard")
    ps, cs, cb = legs
    credit = ps["premium"] + cs["premium"] - cb["premium"]
    assert cb["strike"] > cs["strike"] and credit >= cb["strike"] - cs["strike"]
    assert a["payoff"]["expiry"][-1] >= 0, "no loss on a big rally"
    assert O.suitability(a["legs"], a)["tier"] == "Advanced", "the sold put is naked"


def test_risk_profiles_of_the_new_structures():
    expect = {"call_ratio_backspread": (True, False), "collar": (False, False), "synthetic_long": (True, False),
              "risk_reversal": (True, False), "put_broken_wing_butterfly": (False, False)}
    for key, (profit, loss) in expect.items():
        _, a = _analysed(key)
        assert a["unlimited_profit"] is profit, key
        assert a["unlimited_loss"] is loss, key
    legs, _ = _analysed("put_broken_wing_butterfly")
    top, mid, low = (l["strike"] for l in legs)
    assert legs[1]["lots"] == 2 and (mid - low) > (top - mid), "the lower wing is the wider one"
    for key in ("call_ratio_backspread", "put_ratio_backspread"):
        legs, a = _analysed(key)
        assert [l["lots"] for l in legs] == [1, 2] and O.suitability(a["legs"], a)["tier"] != "Advanced", key


def test_option_overlays_keep_their_templates():
    from strategy_engine import option_overlay as OV
    assert set(OV.SUPPORTED) <= set(O.TEMPLATES) and not set(OV.SUPPORTED) & set(NEW)
    assert OV.LEG_ROLES["iron_condor"][0]["role"] == "far"


@pytest.fixture
def api(tmp_path, monkeypatch, temp_db):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from dashboard import security, server
    from db.schema import init_db
    init_db()
    monkeypatch.setattr(security, "TOKEN_PATH", tmp_path / "dashboard_token.txt")
    monkeypatch.setattr(security, "CONFIG_PATH", tmp_path / "config.json")
    return TestClient(server.app), {security.TOKEN_HEADER: security.token()}


def test_build_api_takes_the_strike_method_and_later_expiry(api):
    client, h = api
    t = {x["key"]: x for x in client.get("/api/options/templates").json()}
    assert t["calendar_spread"]["expiries"] == 2 and t["jade_lizard"]["expiries"] == 1
    near = str(dt.date.today() + dt.timedelta(days=14))
    far = str(dt.date.today() + dt.timedelta(days=49))
    r = client.post("/api/options/build", headers=h, json={"template": "calendar_spread", "symbol": "NIFTY",
                                                          "spot": 24000, "expiry": near, "far_expiry": far,
                                                          "strike_method": "delta", "lot_size": 65})
    assert r.status_code == 200, r.text
    legs = r.json()["legs"]
    assert [l["expiry"] for l in legs] == [near, far] and all(l["premium"] > 0 for l in legs)
    r = client.post("/api/options/build", headers=h, json={"template": "iron_condor", "symbol": "NIFTY",
                                                          "spot": 24000, "expiry": near, "strike_method": "delta"})
    assert r.status_code == 200 and all("|Δ|" in l["pick"] for l in r.json()["legs"])
    bad = client.post("/api/options/build", headers=h, json={"template": "iron_condor", "spot": 24000,
                                                            "expiry": near, "strike_method": "gamma"})
    assert bad.status_code == 400 and "strike method" in bad.json()["error"]


def test_the_page_offers_the_strike_method_and_later_expiry():
    from dashboard import w39_page
    h = w39_page.render_options("t")
    for fid, text in (("sm", "Pick strikes by"), ("fe", "Later expiry")):
        assert re.search(rf'<label for="{fid}">{re.escape(text)}', h), fid
    assert '<option value="delta" selected>' in h
    assert "strike_method:val('sm')" in h and "far_expiry:val('fe')" in h
    assert "l.pick" in h and "delete l.pick" in h
