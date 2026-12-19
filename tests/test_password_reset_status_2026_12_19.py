"""
A password reset sets a password; it does not decide whether the account may be used (19 Dec 2026).

reset_password() wrote status='ACTIVE' for every account, so a reset code activated an account still PENDING
(waiting for an administrator), one an administrator had DISABLED and one locked by hand. Only the automatic
lock after too many wrong passwords ends with a reset.
"""

import json

import pytest

OLD, NEW = "Correct-horse-9battery", "Fresh-staple-7ladder"


@pytest.fixture
def accounts(temp_db, tmp_path, monkeypatch):
    from db.schema import get_connection, init_db
    from enterprise import config as ecfg
    from enterprise import service, users
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"enterprise": {"enabled": True}}), encoding="utf-8")
    monkeypatch.setattr(ecfg, "CONFIG_PATH", cfg)
    init_db()
    conn = get_connection()
    service.ensure_seeded(conn)

    def make(status="ACTIVE"):
        u = users.create_user(conn, "reset.user", OLD, "default", ["VIEWER"], status="ACTIVE")
        return u["user_id"] if status == "ACTIVE" else users.set_status(conn, u["user_id"], status)["user_id"]

    yield conn, users, make
    conn.close()


def _reset(conn, users, uid):
    users.reset_password(conn, users.issue_reset(conn, uid, actor="admin")["reset_token"], NEW)


@pytest.mark.parametrize("status", ["PENDING", "DISABLED", "LOCKED"])
def test_a_reset_does_not_open_an_account_an_administrator_keeps_closed(accounts, status):
    conn, users, make = accounts
    uid = make(status)
    _reset(conn, users, uid)
    assert users.get(conn, uid)["status"] == status
    with pytest.raises(users.AuthError, match=f"account is {status}"):
        users.login(conn, "reset.user", NEW)
    users.set_status(conn, uid, "ACTIVE", actor="admin")          # the administrator's decision opens it
    assert users.login(conn, "reset.user", NEW)["token"]          # with the password the user chose


def test_a_code_issued_before_the_account_was_disabled_does_not_bring_it_back(accounts):
    conn, users, make = accounts
    uid = make()
    code = users.issue_reset(conn, uid, actor="self-service")["reset_token"]
    users.set_status(conn, uid, "DISABLED", actor="admin")
    users.reset_password(conn, code, NEW)
    assert users.get(conn, uid)["status"] == "DISABLED"


def test_a_reset_still_ends_the_lock_from_wrong_passwords(accounts):
    conn, users, make = accounts
    uid = make()
    for _ in range(int(users.settings()["max_failed_logins"])):
        with pytest.raises(users.AuthError):
            users.login(conn, "reset.user", "Wrong-guess-1234")
    assert users.get(conn, uid)["status"] == "LOCKED"
    _reset(conn, users, uid)
    u = users.get(conn, uid)
    assert (u["status"], u["failed_logins"], u["locked_until"]) == ("ACTIVE", 0, None)
    assert users.login(conn, "reset.user", NEW)["token"]


def test_an_active_account_stays_active_and_a_code_works_once(accounts):
    conn, users, make = accounts
    uid = make()
    code = users.issue_reset(conn, uid, actor="admin")["reset_token"]
    users.reset_password(conn, code, NEW)
    assert users.get(conn, uid)["status"] == "ACTIVE"
    with pytest.raises(users.AuthError):
        users.login(conn, "reset.user", OLD)
    with pytest.raises(users.AuthError, match="invalid or expired"):
        users.reset_password(conn, code, OLD)
