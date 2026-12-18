"""
Fall risk (research/fall_risk.py, 15 Dec 2026), from the 14 Dec 2026 market-fall study: a Low / Normal / High
fall-risk line in the 08:30 brief and a live alert when Nifty is 1.16 % (~300 points) below the previous close.
Both stay silent until the owner turns session_settings fall_risk_alerts ON; the history backfill is a dry run
unless --apply.
"""

import datetime as dt
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from research import fall_risk as FR

STUDY = Path("/Users/agtci/ATIP/.ux_build/market-fall-2026-12-14")
MON = dt.datetime(2026, 12, 14, 8, 30)          # a Monday; the previous session is Fri 11 Dec


# -- synthetic history -----------------------------------------------------------------------------------------------

def synthetic(n=900, end="2026-12-11", seed=7):
    """n business days of every series. Nifty falls follow a big S&P drop the night before, so the model has
    something to find; India VIX sits around 15."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(end=end, periods=n)
    out = {}
    for s in FR.GLOBAL:
        r = rng.normal(0, 0.01, n)
        out[s] = pd.Series(100 * np.exp(np.cumsum(r)), index=days)
    spx_r = np.log(out["sp500"] / out["sp500"].shift()).fillna(0).to_numpy()
    nifty_r = 0.9 * np.r_[0, spx_r[:-1]] + rng.normal(0, 0.006, n)
    out[FR.NIFTY] = pd.Series(20000 * np.exp(np.cumsum(nifty_r)), index=days)
    out[FR.INDIA_VIX] = pd.Series(15 + rng.normal(0, 1.0, n), index=days)
    return out


def store(conn, closes):
    rows = [(s, str(d.date()), float(v)) for s, ser in closes.items() for d, v in ser.items()]
    conn.executemany("INSERT OR REPLACE INTO global_market_history (series, date, close, source) VALUES (?,?,?,'test')",
                     rows)
    conn.commit()


@pytest.fixture
def conn(temp_db):
    from db.schema import get_connection, init_db
    init_db()
    c = get_connection()
    yield c
    c.close()


def turn_on(conn):
    return FR.set_enabled(conn, True, ack=True, reason="test")


# -- the setting -----------------------------------------------------------------------------------------------------

def test_off_by_default(conn):
    assert FR.enabled(conn) is False
    assert FR.brief_line(conn, MON) is None


def test_turning_on_needs_the_owners_ack_and_off_needs_nothing(conn):
    with pytest.raises(PermissionError):
        FR.set_enabled(conn, True)
    assert FR.enabled(conn) is False
    assert turn_on(conn)["on"] is True and FR.enabled(conn) is True
    assert FR.set_enabled(conn, False)["was"] is True
    assert FR.enabled(conn) is False
    ev = conn.execute("SELECT detail FROM session_events WHERE event='SETTING' ORDER BY id").fetchall()
    assert len(ev) == 2 and '"to": "ON"' in ev[0][0] and '"to": "OFF"' in ev[1][0]


def test_a_viewer_cannot_turn_it_on(conn, monkeypatch):
    from ops.role import ViewerRefused
    monkeypatch.setenv("ATIP_ROLE", "viewer")
    with pytest.raises(ViewerRefused):
        turn_on(conn)


# -- the inputs ------------------------------------------------------------------------------------------------------

def test_a_global_close_counts_only_from_the_next_indian_date():
    """The US session dated T closes at 02:30 IST on T+1: it is an input for India's T+1, never for T."""
    days = pd.bdate_range("2026-12-01", periods=6)
    closes = {s: pd.Series(100.0, index=days) for s in FR.MODEL_SERIES}
    closes["sp500"] = pd.Series([100, 100, 100, 90, 100, 100.0], index=days)      # -10 % on 4 Dec
    d = FR.frame(closes)
    assert d.loc["2026-12-04", "spx_r"] == pytest.approx(0)                       # not yet known on 4 Dec
    assert d.loc["2026-12-07", "spx_r"] == pytest.approx(np.log(0.9))             # Monday 7 Dec sees it


def test_closes_on_or_after_the_morning_are_ignored():
    """A part-day Yahoo bar for today (or later) must not leak into the morning's inputs."""
    closes = synthetic(60)
    as_of = pd.Timestamp("2026-12-14")
    closes[FR.NIFTY].loc[as_of] = 1.0                    # a nonsense part-day bar
    closes["sp500"].loc[as_of] = 1.0
    d = FR.frame(closes, as_of)
    assert as_of in d.index and pd.isna(d.loc[as_of, "C"])
    last = closes[FR.NIFTY].loc["2026-12-11"]
    assert d.loc[as_of, "r1"] == pytest.approx(last / closes[FR.NIFTY].loc["2026-12-10"] - 1)
    assert abs(d.loc[as_of, "spx_r"]) < 0.1


def test_the_target_is_a_close_116_pct_below_the_previous_close():
    days = pd.bdate_range("2026-12-01", periods=4)
    closes = {s: pd.Series(100.0, index=days) for s in FR.MODEL_SERIES}
    closes[FR.NIFTY] = pd.Series([10000, 9885, 9770, 9780.0], index=days)     # -1.15 %, -1.16 %, +0.1 %
    d = FR.frame(closes)
    assert list(d["fall"]) == [0.0, 1.0, 0.0]


def test_band_rules():
    assert FR.band(0.20, high_cut=0.15, median_cut=0.05, india_vix=11) == "HIGH"
    assert FR.band(0.03, high_cut=0.15, median_cut=0.05, india_vix=11.9) == "LOW"
    assert FR.band(0.03, high_cut=0.15, median_cut=0.05, india_vix=12.0) == "NORMAL"     # VIX not under 12
    assert FR.band(0.06, high_cut=0.15, median_cut=0.05, india_vix=10) == "NORMAL"       # above the median


# -- the model -------------------------------------------------------------------------------------------------------

@pytest.mark.skipif(not (STUDY / "nifty.csv").exists(), reason="the 14 Dec study's Yahoo CSVs are not on this machine")
def test_matches_the_14_dec_study_walk_forward():
    """study.py: AUC 0.708 on 2,431 mornings; the top 10 % fell 25.4 % of the time against 7.4 %, catching 34.4 %."""
    files = {"sp500": "spx", "nasdaq": "ndx", "us_vix": "usvix", "nikkei": "nikkei", "hangseng": "hsi",
             "crude_brent": "brent", "usd_index": "dxy", "usd_inr": "usdinr", "nifty50": "nifty", "india_vix": "vix"}
    closes = {}
    for s, f in files.items():
        df = pd.read_csv(STUDY / f"{f}.csv", parse_dates=["date"]).set_index("date").sort_index()
        closes[s] = df[~df.index.duplicated()]["Close"].astype(float)
    closes[FR.NIFTY] = closes[FR.NIFTY][closes[FR.NIFTY].index < "2026-12-14"]
    p, y = FR.walk_forward(FR.frame(closes, fall_pct=1.157))          # the study's 300 points at the 11 Dec close
    assert len(p) == 2431
    assert FR.auc(p, y) == pytest.approx(0.708, abs=0.001)
    assert round(100 * y.mean(), 1) == 7.4
    assert FR.top_stats(p, y, 0.10) == {"days": 244, "fell_pct": 25.4, "caught_pct": 34.4}
    res = FR.assess(None, "2026-12-14", closes=closes)
    assert res["status"] == "OK" and res["band"] in ("LOW", "NORMAL", "HIGH") and res["points"] == 301


def test_the_walk_forward_finds_a_planted_signal():
    d = FR.frame(synthetic(900))
    p, y = FR.walk_forward(d)
    assert len(p) == len(d[FR.FEATURES + ["fall"]].dropna()) - FR.WF_START
    assert FR.auc(p, y) > 0.75


def test_too_little_history_says_how_much_is_needed():
    res = FR.assess(None, MON.date(), closes=synthetic(120))
    assert res["status"] == "INSUFFICIENT"
    assert f"needs {FR.MIN_SESSIONS} sessions" in res["reason"] and "backfill --apply" in res["reason"]
    assert "backfill --apply" in FR.format_line(res)


def test_a_reading_for_the_morning():
    closes = synthetic(900)
    res = FR.assess(None, MON.date(), closes=closes)
    assert res["status"] == "OK", res.get("reason")
    assert res["last_close_date"] == "2026-12-11" and res["oos_days"] > FR.MIN_OOS
    assert 0 < res["prob"] < 1 and res["median_cut"] < res["high_cut"]
    assert res["band"] == FR.band(res["prob"], res["high_cut"], res["median_cut"], res["india_vix"])
    assert set(res["inputs"]) == set(FR.LABELS.values())


def test_a_big_us_fall_overnight_reads_high():
    closes = synthetic(900)
    last = closes["sp500"].iloc[-1]
    closes["sp500"].loc[pd.Timestamp("2026-12-11")] = last * 0.95        # the US session dated 11 Dec fell 5 %
    res = FR.assess(None, MON.date(), closes=closes)
    assert res["band"] == "HIGH"
    line = FR.format_line(res)
    assert line.startswith("🔴 <b>Fall risk: HIGH</b>") and "a top-10 % morning" in line
    assert f"{res['top10']['fell_pct']:.0f} % of those fell, against {res['base_pct']:.1f} % of all" in line


def test_a_stale_input_gives_no_band():
    closes = synthetic(900)
    closes["us_vix"] = closes["us_vix"][closes["us_vix"].index < "2026-11-30"]
    res = FR.assess(None, MON.date(), closes=closes)
    assert res["status"] == "STALE" and "us_vix" in res["reason"] and "band" not in res
    closes = synthetic(900)
    closes[FR.NIFTY] = closes[FR.NIFTY].iloc[:-1]                         # Friday's Nifty close missing
    res = FR.assess(None, MON.date(), closes=closes)
    assert res["status"] == "STALE" and "nifty50 close for 2026-12-11" in res["reason"]


@pytest.mark.parametrize("empty", [["us_vix"], [FR.INDIA_VIX], ["us_vix", FR.INDIA_VIX], list(FR.GLOBAL)])
def test_a_series_with_no_rows_at_all_is_reported_not_a_crash(conn, empty):
    """The VPS before its first backfill (19 Dec 2026): no US VIX or India VIX row. An empty pd.Series has no date
    index, so comparing it with the morning's date raised TypeError and `status` crashed."""
    store(conn, {s: c for s, c in synthetic(900).items() if s not in empty})
    res = FR.assess(conn, MON.date())
    assert res["status"] == "INSUFFICIENT" and res["sessions"] == 0
    for s in empty:
        assert s in res["reason"]
    assert "backfill --apply" in FR.format_line(res)


def test_nothing_stored_at_all_is_no_data(conn):
    assert FR.assess(conn, MON.date())["status"] == "NO_DATA"


def test_cli_status_works_before_the_first_backfill(conn, capsys):
    store(conn, {s: c for s, c in synthetic(60).items() if s not in ("us_vix", FR.INDIA_VIX)})
    out = FR.main(["status", "--date", "2026-12-14"])
    assert out["setting"] == "OFF" and out["status"] == "INSUFFICIENT" and "us_vix" in out["line"]


def test_atips_own_rows_fill_a_day_yahoo_has_not_published(conn):
    closes = synthetic(40)
    closes[FR.NIFTY] = closes[FR.NIFTY].iloc[:-1]
    closes[FR.INDIA_VIX] = closes[FR.INDIA_VIX].iloc[:-1]
    store(conn, closes)
    conn.execute("INSERT INTO market_health (date, nifty_close) VALUES ('2026-12-11', 25900.5)")
    conn.execute("INSERT INTO index_levels (date, time, india_vix) VALUES ('2026-12-11', '15:10:00', 99.0)")
    conn.execute("INSERT INTO index_levels (date, time, india_vix) VALUES ('2026-12-11', '15:29:45', 14.6)")
    conn.commit()
    got = FR.load_closes(conn)
    assert got[FR.NIFTY].loc["2026-12-11"] == 25900.5
    assert got[FR.INDIA_VIX].loc["2026-12-11"] == 14.6


# -- the brief -------------------------------------------------------------------------------------------------------

@pytest.fixture
def brief_db(conn):
    conn.execute("INSERT INTO ai_scores (symbol,date,atip_score,`signal`) VALUES ('ACME','2026-12-11',60,'HOLD')")
    conn.execute("INSERT INTO market_health (date,mh_score,regime) VALUES ('2026-12-11',55,'NEUTRAL')")
    conn.commit()
    return conn


def _brief(conn, now=MON):
    from alerts.telegram import send_morning_digest
    assert send_morning_digest(now=now) is True
    return conn.execute("SELECT message FROM alert_log WHERE category='digest' ORDER BY id DESC").fetchone()[0]


def test_the_brief_has_no_fall_risk_line_while_off(brief_db):
    store(brief_db, synthetic(900))
    assert "Fall risk" not in _brief(brief_db)
    assert brief_db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='fall_risk_log'").fetchone()[0] == 0


def test_the_brief_carries_the_line_and_keeps_the_reading(brief_db):
    store(brief_db, synthetic(900))
    turn_on(brief_db)
    body = _brief(brief_db)
    assert "Fall risk" in body and "India VIX" in body
    row = brief_db.execute("SELECT date, status, band, prob, auc FROM fall_risk_log").fetchone()
    assert str(row[0]) == "2026-12-14" and row[1] == "OK" and row[2] in ("LOW", "NORMAL", "HIGH") and row[4] > 0.5


def test_the_brief_says_when_the_history_is_too_short(brief_db):
    store(brief_db, synthetic(60))
    turn_on(brief_db)
    assert "<b>Fall risk:</b> — needs 750 sessions" in _brief(brief_db)


def test_a_broken_model_does_not_cost_the_brief(brief_db, monkeypatch):
    turn_on(brief_db)
    monkeypatch.setattr(FR, "assess", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert "<b>Fall risk:</b> — not computed (boom)" in _brief(brief_db)


# -- the live alert --------------------------------------------------------------------------------------------------

DAY = "2026-12-15"


@pytest.fixture
def live(conn):
    conn.execute("INSERT INTO global_market_history (series,date,close) VALUES ('nifty50','2026-12-14',25900)")
    conn.execute("INSERT INTO global_market_history (series,date,close) VALUES ('india_vix','2026-12-14',14.0)")
    conn.commit()
    return conn


def tick(conn, t, nifty, vix=14.5, chg=None, vix_chg=None, day=DAY):
    conn.execute("INSERT INTO index_levels (date,time,nifty50,nifty50_chg,india_vix,india_vix_chg) VALUES (?,?,?,?,?,?)",
                 (day, t, nifty, chg, vix, vix_chg))
    conn.commit()


def _alerts(conn):
    return conn.execute("SELECT message FROM alert_log WHERE dedupe_key=?", (f"nifty_fall300:{DAY}",)).fetchall()


def test_no_alert_while_off(live):
    from alerts.telegram import check_nifty_fall_alert
    tick(live, "11:42:00", 25500)                               # -1.54 %
    assert check_nifty_fall_alert(DAY) is False and not _alerts(live)


def test_alert_once_a_day_at_minus_116_pct_calm(live):
    from alerts.telegram import check_nifty_fall_alert
    turn_on(live)
    tick(live, "10:00:00", 25650)                               # -0.97 %: not yet
    assert check_nifty_fall_alert(DAY) is False
    tick(live, "11:42:00", 25590, vix=15.0)                     # -1.20 %, VIX +7.1 %
    assert check_nifty_fall_alert(DAY) is True
    tick(live, "12:10:00", 25400, vix=16.0)
    assert check_nifty_fall_alert(DAY) is False                 # once a day
    msgs = _alerts(live)
    assert len(msgs) == 1
    m = msgs[0][0]
    assert "Nifty 300 points down" in m and "Nifty 25,590</b> at 11:42 IST: -310 pts (-1.20 %)" in m
    assert "from 25,900 (2026-12-14 close)" in m and "+7.1 % since its close" in m and "<b>CALM</b>" in m
    assert "higher 5 sessions later 60 %" in m


def test_panic_when_vix_is_up_10_pct(live):
    from alerts.telegram import check_nifty_fall_alert
    turn_on(live)
    tick(live, "13:05:00", 25500, vix=15.4)                     # VIX +10 % exactly
    assert check_nifty_fall_alert(DAY) is True
    m = _alerts(live)[0][0]
    assert "<b>PANIC</b>" in m and "+10.0 % since its close" in m and "tended to continue" in m


def test_pre_open_prints_do_not_count(live):
    from alerts.telegram import check_nifty_fall_alert
    turn_on(live)
    tick(live, "09:08:00", 25000)
    assert check_nifty_fall_alert(DAY) is False


def test_without_a_stored_close_dhans_change_gives_the_previous_close(conn):
    turn_on(conn)
    tick(conn, "11:00:00", 25000, vix=None, chg=-1.5, vix_chg=12.0)
    f = FR.fall_now(conn, DAY)
    assert f["prev_source"] == "Dhan change" and f["pct"] == pytest.approx(-1.5, abs=0.01) and f["fell"]
    assert f["vix_chg_pct"] == 12.0 and f["mood"] == "PANIC"


def test_vix_change_unknown_gives_no_mood(live):
    tick(live, "11:00:00", 25500, vix=None)
    f = FR.fall_now(live, DAY)
    assert f["fell"] and f["vix_chg_pct"] is None and f["mood"] is None
    assert "change unknown" in FR.alert_text(f)


# -- the backfill ----------------------------------------------------------------------------------------------------

def _fake_download(calls):
    def dl(tickers, period=None, **k):
        calls.append((list(tickers) if isinstance(tickers, list) else [tickers], period))
        days = pd.bdate_range(end="2026-12-11", periods=5)
        cols = pd.MultiIndex.from_product([calls[-1][0], ["Close"]])
        return pd.DataFrame(np.full((5, len(cols)), 10.0), index=days, columns=cols)
    return dl


def test_backfill_is_a_dry_run_by_default(conn, monkeypatch):
    calls = []
    monkeypatch.setattr("data.markets._yf_download", _fake_download(calls))
    out = FR.backfill(conn)
    assert out["status"] == "DRY_RUN" and out["plan"]["period"] == "10y" and not calls
    assert {"us_vix", "india_vix", "nifty50", "sp500"} <= set(out["plan"]["tickers"])
    assert conn.execute("SELECT COUNT(*) FROM global_market_history").fetchone()[0] == 0


def test_backfill_apply_fetches_ten_years_of_every_series(conn, monkeypatch):
    calls = []
    monkeypatch.setattr("data.markets._yf_download", _fake_download(calls))
    out = FR.backfill(conn, apply=True)
    assert out["status"] == "SUCCESS" and calls[0][1] == "10y"
    assert {"^VIX", "^INDIAVIX", "^NSEI", "^GSPC"} <= set(calls[0][0])
    after = {r["series"]: r["rows"] for r in out["stored_after"]}
    assert after["us_vix"] == 5 and after["india_vix"] == 5 and after["nifty50"] == 5


def test_backfill_apply_is_refused_on_a_viewer(conn, monkeypatch):
    from ops.role import ViewerRefused
    monkeypatch.setenv("ATIP_ROLE", "viewer")
    monkeypatch.setattr("data.markets._yf_download", _fake_download([]))
    assert FR.backfill(conn)["status"] == "DRY_RUN"
    with pytest.raises(ViewerRefused):
        FR.backfill(conn, apply=True)


def test_the_daily_refresh_fetches_only_the_models_series(monkeypatch, temp_db):
    from db.schema import init_db
    init_db()
    calls = []
    monkeypatch.setattr("data.markets._yf_download", _fake_download(calls))
    assert FR.refresh_history()["status"] == "SUCCESS"
    assert calls[0][1] == "1mo" and len(calls[0][0]) == len(FR.MODEL_SERIES)


def test_cli_backfill_defaults_to_a_dry_run(conn, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr("data.markets._yf_download", _fake_download(calls))
    out = FR.main(["backfill"])
    assert out["status"] == "DRY_RUN" and not calls and '"DRY_RUN"' in capsys.readouterr().out


# -- the scheduler ---------------------------------------------------------------------------------------------------

def test_scheduler_jobs_idle_while_off(conn, monkeypatch):
    from pipeline import scheduler as S
    ran = []
    monkeypatch.setattr(S, "is_market_day", lambda: True)
    monkeypatch.setattr(S, "is_market_hours", lambda: True)
    monkeypatch.setattr(S, "run_job", lambda name, *a, **k: ran.append(name))
    monkeypatch.setattr("data.markets._yf_download", lambda *a, **k: pytest.fail("no fetch while OFF"))
    tick(conn, "11:00:00", 20000)
    S._fall_risk_refresh()
    S._fall_alert_tick()
    assert ran == [] and not conn.execute("SELECT COUNT(*) FROM alert_log").fetchone()[0]
    turn_on(conn)
    S._fall_risk_refresh()
    assert ran == ["fall_risk_history"]


def test_scheduler_registers_both_jobs(monkeypatch):
    import schedule
    from pipeline import scheduler as S
    sched = schedule.Scheduler()
    monkeypatch.setattr(S, "schedule", sched)
    S._schedule_fall_risk_jobs()
    names = {j.job_func.func.__name__ for j in sched.jobs}
    assert names == {"_fall_risk_refresh", "_fall_alert_tick"}
    assert any(j.at_time == dt.time(8, 20) for j in sched.jobs)
