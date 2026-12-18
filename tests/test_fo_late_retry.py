"""
The evening F&O bhavcopy retries (pipeline/scheduler.py run_fo_late, 19 Dec 2026). NSE published 18 Dec's file at
18:47 IST; ATIP had looked for it at 16:45 and 18:40 only, so the session's OI, PCR and option contracts were stored
the next trading day, as for 16 of the 17 sessions before it.
"""

import io
import zipfile
from datetime import date

import pytest

TODAY = date.today()
HEAD = ("TradDt,FinInstrmTp,TckrSymb,XpryDt,StrkPric,OptnTp,ClsPric,SttlmPric,LastPric,UndrlygPric,OpnIntrst,"
        "ChngInOpnIntrst,TtlTradgVol,NewBrdLotQty\n")


def _zip(d):
    """NSE's file for session `d`: NIFTY with one call and one put, PCR 1.5."""
    rows = [f"{d},IDO,NIFTY,2030-01-29,25000,{ot},100,100,100,25000,{oi},10,50,65" for ot, oi in (("CE", 1000), ("PE", 1500))]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("fo.csv", HEAD + "\n".join(rows) + "\n")
    return buf.getvalue()


@pytest.fixture
def night(temp_db, monkeypatch, tmp_path):
    """A trading evening with the FII/DII in. night["published"]: the sessions whose file NSE serves; every other is a
    404. The earlier sessions of the lookback are stored, as they are every evening."""
    import data.derivatives as DV
    import data.nse_api as N
    import data.lake as lake
    from db.schema import get_connection, init_db
    from pipeline import scheduler as S
    from utils import trading_calendar as TC
    init_db()
    state = {"published": set(), "asked": []}

    class Client:
        def content(self, url):
            d = url.split("_0_0_0_")[1][:8]
            state["asked"].append(d)
            return _zip(f"{d[:4]}-{d[4:6]}-{d[6:]}") if d in state["published"] else None
    monkeypatch.setattr(N, "client", lambda *a, **k: Client())
    monkeypatch.setattr(lake, "write", lambda *a, **k: {"rows": 0})
    monkeypatch.setattr(S, "is_market_day", lambda: True)
    monkeypatch.setattr(TC, "is_trading_day", lambda d: d == TODAY)        # only today in the lookback
    monkeypatch.setattr(S, "_last_run", {})
    conn = get_connection()
    conn.execute("INSERT INTO fii_dii_market (date, fii_net_cr, dii_net_cr) VALUES (?, -500, 700)", (str(TODAY),))
    conn.commit()
    state["conn"], state["S"], state["DV"] = conn, S, DV
    yield state
    conn.close()


def _run(night):
    night["S"]._last_run.clear()                                             # the retries are 40+ minutes apart
    night["S"].run_fo_late()


def _runs(night):
    return [r[0] for r in night["conn"].execute("SELECT status FROM pipeline_log WHERE job_name='fo_bhavcopy' AND "
                                                "kind='run' ORDER BY start_time")]


def _stored(night):
    return night["conn"].execute("SELECT pcr_oi FROM fo_underlying_daily WHERE date=? AND symbol='NIFTY'",
                                 (str(TODAY),)).fetchone()


def test_the_retry_that_follows_nses_publication_stores_the_session_the_same_evening(night):
    _run(night)                                                              # 19:20: not out yet
    assert _stored(night) is None and _runs(night) == ["EMPTY"]
    night["published"].add(f"{TODAY:%Y%m%d}")
    _run(night)                                                              # 20:00: it is
    assert _stored(night)[0] == pytest.approx(1.5) and _runs(night) == ["EMPTY", "SUCCESS"]
    assert night["conn"].execute("SELECT COUNT(*) FROM fo_contract_daily WHERE date=?", (str(TODAY),)).fetchone()[0] == 2
    row = night["conn"].execute("SELECT fii_net_cr, dii_net_cr, pcr FROM fii_dii_market WHERE date=?",
                                (str(TODAY),)).fetchone()
    assert tuple(row) == (-500, 700, 1.5)                                    # the flows are kept
    asked = len(night["asked"])
    _run(night)                                                              # 20:45: stored, so nothing at all
    assert len(night["asked"]) == asked and _runs(night) == ["EMPTY", "SUCCESS"]


def test_it_waits_for_the_fii_dii_so_no_pcr_only_row_comes_first(night):
    night["conn"].execute("DELETE FROM fii_dii_market")
    night["conn"].commit()
    night["published"].add(f"{TODAY:%Y%m%d}")
    _run(night)
    assert night["asked"] == [] and _runs(night) == []
    assert night["conn"].execute("SELECT COUNT(*) FROM fii_dii_market").fetchone()[0] == 0


def test_it_never_rescores_or_logs_signals(night, monkeypatch):
    import scores.engine as E
    ran = []
    monkeypatch.setattr(E, "run_scoring_pipeline", lambda *a, **k: ran.append("score"))
    monkeypatch.setattr(night["S"], "_log_session_signals", lambda td: ran.append("log"))
    night["published"].add(f"{TODAY:%Y%m%d}")
    _run(night)
    assert _stored(night) is not None and ran == []


def test_not_on_a_holiday_and_once_in_a_wake_up_burst(night, monkeypatch):
    S = night["S"]
    monkeypatch.setattr(S, "is_market_day", lambda: False)
    _run(night)
    assert night["asked"] == []
    monkeypatch.setattr(S, "is_market_day", lambda: True)
    S._last_run.clear()
    S.run_fo_late(), S.run_fo_late(), S.run_fo_late()                        # a machine waking fires every overdue slot
    assert len(night["asked"]) == 1


def test_a_failure_is_recorded_not_raised(night, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("NSE down")
    monkeypatch.setattr(night["DV"], "run_fo_pipeline", boom)
    _run(night)
    assert _runs(night) == ["FAILED"]


def test_the_times_are_scheduled_after_nse_publishes(temp_db, monkeypatch):
    import ops.jobs as J
    import schedule
    from pipeline import scheduler as S

    class Stop(Exception):
        pass

    def stop(*a, **k):
        raise Stop
    for name in ("run_startup_market_catchup", "run_postmarket_if_missing", "run_fii_dii_watch", "run_morning_catchup",
                 "run_health_check"):
        monkeypatch.setattr(S, name, lambda *a, **k: None)
    monkeypatch.setattr(J, "leader_lease", stop)
    schedule.clear()
    try:
        with pytest.raises(Stop):
            S.start_scheduler()
        at = sorted(j.at_time.strftime("%H:%M") for j in schedule.get_jobs()
                    if getattr(j.job_func, "func", None) is S.run_fo_late)
    finally:
        schedule.clear()
    assert at == ["19:20", "20:00", "20:45"]
    assert all("18:47" < t < "21:00" for t in at)                            # before the 21:00 stop window
