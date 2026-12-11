"""
11 Dec 2026: Dhan refused all 4 login codes (06:30 and 08:00 IST), the day's cap stopped the retries, and the
token -- made at 06:30 the day before -- ran out at 06:30, so Dhan data was down all morning. Fixes:

  * an evening run (18:10 IST, ATIP's scheduler) renews while the old token still works: from 18:00 a token must
    last past tomorrow's 18:00, so a refused code leaves the night and the three morning runs to recover;
  * the cap counts refused codes in a row across days (Dhan locks after 5 in a row; the count used to restart at
    midnight, so 4 refusals today could be followed by codes 5 and 6 at the next 06:30), and restarts after a
    success or when the saved token was issued after the refusals (a token made by hand);
  * RenewToken is skipped for an expired token (Dhan answers 401) but still tried first for a live one;
  * each code's log line says when it went out and how long Dhan took.

No test here reaches Dhan: http() is stubbed.
"""
import json
import sys
from datetime import datetime, timedelta

from tests.test_dhan_token_refresh import PIN_TOTP, _dhan, _jwt, _sandbox, _token_status
from tests.test_vps_deploy import at, vd


def _log_lines(dtr, *lines):
    """Log lines as (datetime, message)."""
    dtr.LOG.write_text("".join(f"{t:%Y-%m-%d %H:%M:%S}  {m}\n" for t, m in lines))


REFUSED = "generateAccessToken failed: HTTP 200 Invalid TOTP"


# ── the margin: renew in the evening, not at the expiry ──────────────────────────────────────────────────

def test_from_18_00_a_token_must_last_past_tomorrows_18_00(monkeypatch, tmp_path):
    dtr, _ = _sandbox(tmp_path, monkeypatch, {})
    monkeypatch.setattr(dtr, "token_valid", lambda cid, tok: True)
    evening = datetime(2026, 12, 10, 18, 10)
    assert dtr.needed_until(evening) == datetime(2026, 12, 11, 18, 0)
    assert dtr.needed_until(datetime(2026, 12, 10, 6, 30)) == datetime(2026, 12, 10, 18, 0)
    assert not dtr.lasts_the_day("c", _jwt(datetime(2026, 12, 11, 6, 30)), now=evening), \
        "this morning's token runs out at 06:30 tomorrow: renew tonight"
    assert dtr.lasts_the_day("c", _jwt(datetime(2026, 12, 11, 18, 10)), now=evening), "renewed already tonight"
    assert dtr.lasts_the_day("c", _jwt(datetime(2026, 12, 11, 18, 10)), now=datetime(2026, 12, 11, 6, 30)), \
        "after an evening renewal the 06:30 / 08:00 / 09:00 runs have nothing to do"


def test_the_evening_run_renews_a_working_token(monkeypatch, tmp_path):
    tok = _jwt(datetime.now() + timedelta(hours=12), iat=datetime.now() - timedelta(hours=12))
    dtr, path = _sandbox(tmp_path, monkeypatch, {**PIN_TOTP, "dhan_access_token": tok})
    sent = _dhan(dtr, monkeypatch, [{"accessToken": "generated"}])
    monkeypatch.setattr(dtr, "needed_until", lambda now=None: datetime.now() + timedelta(hours=24))   # 18:10
    monkeypatch.setattr(dtr, "token_valid", lambda cid, t: t in (tok, "generated"))
    assert dtr.main() == 0 and len(sent) == 1
    assert json.loads(path.read_text())["dhan_access_token"] == "generated"


def test_the_evening_job_runs_the_tool_at_its_time(monkeypatch):
    from pipeline import w39_jobs

    class Sched:
        def __init__(self):
            self.jobs = []

        def every(self):
            return self

        @property
        def day(self):
            return self

        def at(self, t):
            self.t = t
            return self

        def do(self, fn, name, *a):
            self.jobs.append((self.t, name))

    s = Sched()
    lines = w39_jobs.schedule_jobs(s, lambda *a: None)
    assert ("18:10", "dhan_token_evening") in s.jobs and any("dhan_token_evening daily 18:10 IST" in x for x in lines)
    monkeypatch.setattr(w39_jobs, "config", lambda: {"dhan_token_evening": {"enabled": False}})
    s = Sched()
    w39_jobs.schedule_jobs(s, lambda *a: None)
    assert not any(name == "dhan_token_evening" for _, name in s.jobs), "the off switch"


def test_a_failed_evening_run_is_not_alerted_twice(monkeypatch):
    from ops import preopen_health
    from pipeline import w39_jobs
    monkeypatch.setattr(preopen_health, "_renew_token", lambda: {"ok": False, "detail": "Invalid TOTP"})
    assert w39_jobs.dhan_token_evening_run() == {"status": "NOT_RENEWED", "reason": "Invalid TOTP"}
    monkeypatch.setattr(preopen_health, "_renew_token", lambda: {"ok": True, "detail": "OK: saved"})
    assert w39_jobs.dhan_token_evening_run()["status"] == "SUCCESS"


def test_no_restart_begins_during_the_evening_renewal():
    for hhmm in ("18:11", "18:12", "18:07"):                  # (may a restart begin?, why not)
        ok, why = vd.window_check(at(hhmm, 0))
        assert not ok and "evening Dhan token renewal" in why, hhmm
    assert vd.window_check(at("18:16", 0))[0], "free again after it"


# ── the cap: refused codes in a row, across days ─────────────────────────────────────────────────────────

def test_yesterdays_four_refusals_stop_this_mornings_codes(monkeypatch, tmp_path):
    """The 11 -> 12 Dec case: without a token made by hand, 06:30 must not send codes 5 and 6 in a row."""
    old = _jwt(datetime.now() - timedelta(hours=1), iat=datetime.now() - timedelta(days=2))
    dtr, _ = _sandbox(tmp_path, monkeypatch, {**PIN_TOTP, "dhan_access_token": old})
    y = datetime.now() - timedelta(days=1)
    _log_lines(dtr, *[(y.replace(hour=6, minute=30, second=i), REFUSED) for i in range(4)])
    sent = _dhan(dtr, monkeypatch, [{"accessToken": "generated"}])
    assert dtr.main() == 1 and sent == []
    assert "no login code sent: Dhan has rejected 4 in a row" in dtr.LOG.read_text()


def test_a_token_made_by_hand_after_the_refusals_restarts_the_count(monkeypatch, tmp_path):
    now = datetime.now()
    by_hand = _jwt(now - timedelta(minutes=1), iat=now - timedelta(hours=2))      # saved after the refusals
    dtr, path = _sandbox(tmp_path, monkeypatch, {**PIN_TOTP, "dhan_access_token": by_hand})
    _log_lines(dtr, *[(now - timedelta(hours=3, seconds=i), REFUSED) for i in range(4)])
    assert dtr.rejected_in_a_row() == 4 and dtr.rejected_in_a_row(dtr.issued_at(by_hand)) == 0
    sent = _dhan(dtr, monkeypatch, [{"accessToken": "generated"}])
    assert dtr.main() == 0 and len(sent) == 1
    assert json.loads(path.read_text())["dhan_access_token"] == "generated"


def test_the_banner_counts_the_same_way(monkeypatch, tmp_path):
    now = datetime.now()
    s = _token_status(monkeypatch, tmp_path, _jwt(now - timedelta(hours=1), iat=now - timedelta(days=2)),
                      now, log=["generateAccessToken failed: HTTP 200 Invalid TOTP"] * 4)
    assert s["state"] == "EXPIRED" and s["rejected_in_a_row"] == 4 and s["next_try"] is None
    after = now.replace(hour=6, minute=31, second=0, microsecond=0)               # the log lines are 06:30:0x today
    s = _token_status(monkeypatch, tmp_path, _jwt(after + timedelta(hours=24), iat=after),
                      now, log=["generateAccessToken failed: HTTP 200 Invalid TOTP"] * 4)
    assert s["rejected_in_a_row"] == 0, "a token issued after the refusals"


# ── RenewToken: skipped for an expired token, first for a live one ───────────────────────────────────────

def test_an_expired_token_goes_straight_to_pin_and_totp(monkeypatch, tmp_path):
    dead = _jwt(datetime.now() - timedelta(hours=2), iat=datetime.now() - timedelta(hours=26))
    dtr, _ = _sandbox(tmp_path, monkeypatch, {**PIN_TOTP, "dhan_access_token": dead})
    calls = []

    def fake_http(method, url, headers=None):
        calls.append(url.split("?")[0])
        return 200, {"accessToken": "generated"}

    monkeypatch.setattr(dtr, "http", fake_http)
    monkeypatch.setattr(dtr, "token_valid", lambda cid, tok: tok == "generated")
    assert dtr.main() == 0
    assert calls == ["https://auth.dhan.co/app/generateAccessToken"]
    assert "RenewToken needs a live one, so PIN + TOTP" in dtr.LOG.read_text()


def test_a_live_token_made_by_hand_is_renewed_without_a_login_code(monkeypatch, tmp_path):
    live = _jwt(datetime.now() + timedelta(hours=3), iat=datetime.now() - timedelta(hours=21))
    dtr, path = _sandbox(tmp_path, monkeypatch, {**PIN_TOTP, "dhan_access_token": live})
    calls = []

    def fake_http(method, url, headers=None):
        calls.append(url.split("?")[0])
        return 200, {"accessToken": "renewed"}

    monkeypatch.setattr(dtr, "http", fake_http)
    monkeypatch.setattr(dtr, "token_valid", lambda cid, tok: tok == "renewed")
    assert dtr.main() == 0 and calls == ["https://api.dhan.co/v2/RenewToken"]
    assert json.loads(path.read_text())["dhan_access_token"] == "renewed"


# ── the log: when each code went out and how long Dhan took ──────────────────────────────────────────────

def test_each_code_logs_when_it_was_sent_and_how_long_dhan_took(monkeypatch, tmp_path):
    dtr, _ = _sandbox(tmp_path, monkeypatch, dict(PIN_TOTP))
    _dhan(dtr, monkeypatch, [{"message": "Invalid TOTP"}, {"accessToken": "generated"}])
    assert dtr.main() == 0
    log = dtr.LOG.read_text()
    assert "Invalid TOTP (code 1 of 2) [sent " in log and "s into its 30-s window, answered in " in log
    assert "generateAccessToken: code 2 accepted [sent " in log
    assert dtr.rejected_in_a_row() == 0, "the OK after it restarts the count"


# ── a Dhan Web token: renewed early, with hours to spare (docs.dhanhq.co: RenewToken renews active Web tokens) ──

def _renew_only(dtr, monkeypatch, status, body):
    calls = []

    def fake_http(method, url, headers=None):
        calls.append(url.split("?")[0])
        return (status, body) if "RenewToken" in url else (200, {"accessToken": "generated"})

    monkeypatch.setattr(dtr, "http", fake_http)
    return calls


def test_a_dhan_web_token_is_renewed_while_hours_remain(monkeypatch, tmp_path):
    web = _jwt(datetime.now() + timedelta(hours=12), iat=datetime.now() - timedelta(hours=12))
    dtr, path = _sandbox(tmp_path, monkeypatch, {**PIN_TOTP, "dhan_access_token": web})
    monkeypatch.setattr(dtr, "needed_until", lambda now=None: datetime.now() + timedelta(hours=1))   # it lasts
    monkeypatch.setattr(dtr, "token_valid", lambda cid, tok: tok in (web, "renewed"))
    calls = _renew_only(dtr, monkeypatch, 200, {"accessToken": "renewed"})
    assert dtr.main() == 0 and calls == ["https://api.dhan.co/v2/RenewToken"]
    assert json.loads(path.read_text())["dhan_access_token"] == "renewed"


def test_a_pin_and_totp_token_that_lasts_sends_no_code_early(monkeypatch, tmp_path):
    totp_made = _jwt(datetime.now() + timedelta(hours=12), iat=datetime.now() - timedelta(hours=12))
    dtr, path = _sandbox(tmp_path, monkeypatch, {**PIN_TOTP, "dhan_access_token": totp_made})
    monkeypatch.setattr(dtr, "needed_until", lambda now=None: datetime.now() + timedelta(hours=1))
    monkeypatch.setattr(dtr, "token_valid", lambda cid, tok: tok == totp_made)
    calls = _renew_only(dtr, monkeypatch, 500, {"errorMessage": "Renewal of token not allowed for this token type"})
    assert dtr.main() == 0 and calls == ["https://api.dhan.co/v2/RenewToken"], "no login code"
    assert "not renewed early" in dtr.LOG.read_text() and dtr.alerts == []
    assert json.loads(path.read_text())["dhan_access_token"] == totp_made


def test_a_token_with_more_than_18_hours_left_is_left_alone(monkeypatch, tmp_path):
    fresh = _jwt(datetime.now() + timedelta(hours=22), iat=datetime.now() - timedelta(hours=2))
    dtr, _ = _sandbox(tmp_path, monkeypatch, {**PIN_TOTP, "dhan_access_token": fresh})
    monkeypatch.setattr(dtr, "needed_until", lambda now=None: datetime.now() + timedelta(hours=1))
    monkeypatch.setattr(dtr, "token_valid", lambda cid, tok: True)
    calls = _renew_only(dtr, monkeypatch, 200, {"accessToken": "renewed"})
    assert dtr.main() == 0 and calls == [] and "nothing to do" in dtr.LOG.read_text()


def test_the_web_chain_renews_twice_a_day_with_hours_to_spare():
    """Renewed at 06:30 and 18:10; the 08:00 / 09:00 runs see more than 18 hours left."""
    from tests.test_dhan_token_refresh import _load
    dtr = _load()
    d = datetime(2026, 12, 14)
    exp = d.replace(hour=18, minute=10)                  # renewed at 18:10 yesterday: runs out at 18:10 today
    for hh, mm, due in ((6, 30, True), (8, 0, False), (9, 0, False), (18, 10, True)):
        now = d.replace(hour=hh, minute=mm)
        assert dtr.renew_early(_jwt(exp), now) is due, (hh, mm)
        if due:
            assert exp - now > timedelta(hours=11), "hours to spare, never at the expiry"
            exp = now + timedelta(hours=24)
