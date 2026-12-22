"""
Shared test fixtures.

The single most important thing here is that no test ever touches the real
atip_data/atip.db. `db.schema.DB_PATH` is a module-level Path, so redirecting it
to a tmp_path for the duration of a test is enough to isolate every module that
calls get_connection() — which is all of them.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db.schema as schema  # noqa: E402

# A daemon thread a test started (a feed supervisor sleeping 30 s) can outlive its test, and monkeypatch then puts
# DB_PATH back. Back to this throwaway file, never to atip_data/atip.db: on 2026-10-31 one such thread wrote a
# live_feed_status row into the real database after its test had ended.
import tempfile  # noqa: E402

schema.DB_PATH = Path(tempfile.mkdtemp(prefix="atip-tests-")) / "outside-any-test.db"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """Every test, even one that does not ask for temp_db: its own database,
    and no Telegram call. Alerts are now recorded in alert_log on every send,
    so a test that halts trading or fails a job would otherwise write to the
    real atip.db -- or message a configured bot."""
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "isolated.db")
    # The 21:00-06:00 IST stop window (pipeline/operating_schedule.py) closes the kill switch and the
    # job runner; a suite run after 21:00 must not see orders refused for the time of day. The
    # operating-schedule tests switch it back on with a fixed clock.
    monkeypatch.setenv("ATIP_OPERATING_SCHEDULE", "off")
    # With the schedule off, a dashboard TestClient's order monitor would auto-pick and fire triggers every 30 s in
    # market hours -- into whichever test's database is current (VF5-07, 5 Nov 2026). Never start it in a test;
    # tests/test_viewer_role.py switches it back on where it checks that a trader starts one.
    monkeypatch.setenv("ATIP_ORDER_MONITOR", "off")
    # The 08:45 pre-open gate (ops/preopen_health.py) would run its real checks from 08:45 IST -- Dhan unreachable
    # in a test -- and hold every auto-pick pass. Off for every test; tests/test_instruments_preopen_bhav.py turns it on.
    monkeypatch.setenv("ATIP_PREOPEN_GATE", "off")
    # KGF-03's "no new swing entry after 14:45 IST" reads the real clock: every suite run after 14:45 on the machine's
    # clock (20:15 IST on GitHub's UTC runners) failed 30 auto-pick, board and report tests (until 19 Dec 2026).
    # "24:00" is never reached; tests/test_kite_formula_fix_2026_11_16.py puts the real cut-off back and checks it.
    import orders.arms as arms
    monkeypatch.setattr(arms, "_real_no_entry_after", arms.NO_ENTRY_AFTER, raising=False)
    monkeypatch.setattr(arms, "NO_ENTRY_AFTER", "24:00")
    # The paper capital plan (orders/capital_plan.py) reads atip_data/config.json relative to the working directory:
    # since 16 Nov 2026 the live file has a plan block, and its 10 % cap refused the fixtures' Rs 25,000 sessions on a
    # Rs 1,00,000 test pool (90 failed + 11 errors, 17 Nov 04:01 IST). No plan unless a test writes one
    # (tests/test_capital_plan_2026_11_16.py does).
    monkeypatch.setattr("orders.capital_plan.CONFIG_PATH", tmp_path / "no-capital-plan" / "config.json")
    # The session engine (18 Nov 2026) reads its block from the same file: its defaults unless a test writes one.
    monkeypatch.setattr("orders.session_engine.CONFIG_PATH", tmp_path / "no-session-engine" / "config.json")
    # Strategy v2 (19 Nov 2026 loss RCA) is OFF unless config.json turns it on: never the live file in a test.
    monkeypatch.setattr("orders.strategy_v2.CONFIG_PATH", tmp_path / "no-strategy-v2" / "config.json")
    monkeypatch.setattr("orders.price_guard.CONFIG_PATH", tmp_path / "no-price-guard" / "config.json")
    # Cash parking (22 Dec 2026) is OFF unless config.json turns it on: never the live file in a test.
    monkeypatch.setattr("orders.cash_parking.CONFIG_PATH", tmp_path / "no-cash-parking" / "config.json")
    monkeypatch.setattr("orders.rotation.CONFIG_PATH", tmp_path / "no-rotation" / "config.json")
    # The after-fall options playbook (15 Dec 2026) is OFF unless config.json turns it on: never the live file in a test.
    monkeypatch.setattr("strategy.after_fall_options.CONFIG_PATH", tmp_path / "no-after-fall" / "config.json")
    # The dashboard's state file is relative to the working directory: a test that rebuilds the
    # dashboard, run from the project folder on the Mac, replaced the live atip_data/dashboard_state.json
    # with its fixture rows (2026-10-26).
    monkeypatch.setattr("dashboard.server.STATE_PATH", tmp_path / "dashboard_state.json")
    # The dashboard's session quotes are shared for 15 s and Dhan calls wait for their turn (1.1 s apart
    # for quotes): neither may carry from one test to the next. tests/test_dhan_pacing.py turns them on.
    monkeypatch.setattr("dashboard.server._live_quotes_cache", {"date": None, "data": {}, "at": 0.0})
    monkeypatch.setattr("dashboard.server._live_feeds_cache", {"data": None, "at": 0.0})
    monkeypatch.setattr("data.dhan.PACE_SECONDS", {"quote": 0.0, "data": 0.0})
    monkeypatch.setattr("data.dhan._next_call", {})
    import alerts.telegram as tg
    monkeypatch.setattr(tg, "_real_deliver_telegram", tg._deliver_telegram, raising=False)
    monkeypatch.setattr(tg, "_deliver_telegram", lambda message, parse_mode="HTML": (False, "test"))


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """A throwaway SQLite database for one test."""
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "test.db")
    yield tmp_path / "test.db"


@pytest.fixture
def cfg():
    """Strategy defaults with the feature switched on, isolated from config.json."""
    from strategy.aggressive import DEFAULTS, validate_config
    c = dict(DEFAULTS)
    c["aggressive_enabled"] = True
    return validate_config(c)


@pytest.fixture
def position(temp_db, cfg):
    """A filled 100-share long in ACME at 100.00, before target 1."""
    from strategy.positions import open_position
    return open_position("ACME", entry_price=100.0, quantity=100,
                         atr_pct=1.5, cfg=cfg)
