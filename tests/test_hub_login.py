"""
"Sign in with bkesari" (enterprise/hub_login.py): the hub's signed ticket replaces typing the password and nothing
else. Only an email named on the server opens an ATIP account, once per ticket, with ATIP's own status and MFA checks.
"""

import json
import time

import pytest

PASSWORD = "Correct-horse-9battery"
SECRET = "test-only-hub-secret-0123456789abcdef"
BOSS = "boss@example.com"


def ticket(secret=SECRET, email=BOSS, age=0, life=120, jti=None, **over):
    from enterprise import hub_login as H
    now = int(time.time()) - age
    claims = {"email": email, "iat": now, "exp": now + life, "jti": jti or f"j{time.time_ns()}", "next": "/atip/orders",
              **over}
    p = H._b64(json.dumps(claims).encode())
    return f"{p}.{H._sign(p, secret)}"


@pytest.fixture
def app(temp_db, tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from dashboard import security, server
    from db.schema import get_connection, init_db
    from enterprise import config as ecfg
    from enterprise import service, users
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"enterprise": {"enabled": True}}), encoding="utf-8")
    for mod in (ecfg, security):
        monkeypatch.setattr(mod, "CONFIG_PATH", cfg)
    monkeypatch.setattr(security, "TOKEN_PATH", tmp_path / "dashboard_token.txt")
    monkeypatch.setenv("ATIP_HUB_SECRET", SECRET)
    monkeypatch.setenv("ATIP_HUB_LOGINS", f"{BOSS}=owner.admin, viewer@example.com=Owner.Viewer,ghost@example.com=nobody.here")
    monkeypatch.setenv("ATIP_ROOT_PATH", "/atip")
    init_db()
    conn = get_connection()
    service.ensure_seeded(conn)
    users.create_user(conn, "owner.admin", PASSWORD, "default", ["SUPER_ADMIN"], email="someone.else@example.com")
    users.create_user(conn, "owner.viewer", PASSWORD, "default", ["VIEWER"])
    users.create_user(conn, "squatter", PASSWORD, "default", ["VIEWER"], email="unlisted@example.com")
    conn.commit()
    yield {"new": lambda: TestClient(server.app, raise_server_exceptions=False, follow_redirects=False), "conn": conn,
           "users": users}
    conn.close()


def enter(client, t):
    return client.get("/api/auth/hub", params={"ticket": t})


def me(client):
    return client.get("/api/auth/me")


def test_a_ticket_opens_the_named_account_once(app):
    c = app["new"]()
    t = ticket()
    r = enter(c, t)
    assert r.status_code == 200 and "url=/atip/orders" in r.text, r.text[:300]
    assert r.headers["referrer-policy"] == "no-referrer" and "no-store" in r.headers["cache-control"]
    cookie = r.headers["set-cookie"].lower()
    assert "atip_session=" in cookie and "httponly" in cookie and "samesite=strict" in cookie
    assert "atip_refresh" not in cookie, "the hub is asked again when the session ends"
    got = me(c).json()
    assert got["principal"]["username"] == "owner.admin" and got["principal"]["roles"] == ["SUPER_ADMIN"]
    log = app["conn"].execute("SELECT details_json FROM enterprise_audit WHERE action='auth.login' ORDER BY id DESC").fetchone()
    assert "bkesari" in str(log[0]) and BOSS in str(log[0])

    again = app["new"]()
    r = enter(again, t)
    assert r.status_code == 401 and "already used" in r.text and "set-cookie" not in r.headers
    assert me(again).status_code == 401


def test_the_role_is_atips_not_the_hubs(app):
    c = app["new"]()
    assert enter(c, ticket(email="Viewer@example.com", role="SUPER_ADMIN", username="owner.admin")).status_code == 200
    assert me(c).json()["principal"]["roles"] == ["VIEWER"]


@pytest.mark.parametrize("bad", [
    lambda: ticket(secret="another-secret-0123456789abcdef-xxxx"), lambda: ticket(age=121), lambda: ticket(age=-300),
    lambda: ticket(life=3600), lambda: ticket()[:-2], lambda: "x." + ticket().split(".")[1], lambda: "nonsense",
    lambda: ticket(exp="soon"), lambda: ticket(jti="", iat="x"), lambda: "é.é", lambda: "a" * 5000])
def test_a_forged_stale_or_overlong_ticket_opens_nothing(app, bad):
    c = app["new"]()
    r = enter(c, bad())
    assert r.status_code == 401 and "set-cookie" not in r.headers, r.text[:200]
    assert me(c).status_code == 401


def test_only_an_email_named_on_the_server_gets_in(app):
    """The email on an ATIP account is typed by its holder, so it links nothing; and no account is created."""
    n = app["conn"].execute("SELECT count(*) FROM enterprise_user").fetchone()[0]
    for email, code in (("unlisted@example.com", 401), ("someone.else@example.com", 401), ("ghost@example.com", 401)):
        r = enter(app["new"](), ticket(email=email))
        assert r.status_code == code and "set-cookie" not in r.headers, (email, r.status_code)
    assert app["conn"].execute("SELECT count(*) FROM enterprise_user").fetchone()[0] == n


def test_a_disabled_account_stays_shut(app):
    uid = app["users"].by_username(app["conn"], "owner.admin")["user_id"]
    app["users"].set_status(app["conn"], uid, "DISABLED")
    r = enter(app["new"](), ticket())
    assert r.status_code == 401 and "DISABLED" in r.text and "set-cookie" not in r.headers


def test_mfa_is_still_asked_for(app, monkeypatch):
    from enterprise import mfa
    app["conn"].execute("UPDATE enterprise_user SET mfa_enabled=1 WHERE username='owner.admin'")
    app["conn"].commit()
    monkeypatch.setattr(mfa, "verify", lambda conn, uid, code: code == "123456")
    c = app["new"]()
    t = ticket()
    r = enter(c, t)
    assert r.status_code == 401 and "id='otp'" in r.text and "set-cookie" not in r.headers
    r = c.post("/api/auth/hub", json={"ticket": t, "otp": "000000"})
    assert r.status_code == 401 and "invalid MFA code" in r.text and "set-cookie" not in r.headers
    assert c.post("/api/auth/hub", json={"ticket": t, "otp": ""}).status_code == 401
    assert c.post("/api/auth/hub", json={"ticket": t, "otp": "123456"}).status_code == 200
    assert me(c).status_code == 200
    other = app["new"]()
    assert other.post("/api/auth/hub", data={"ticket": ticket(), "otp": "123456"}).status_code == 415, "JSON only"
    # Wrong codes lock the account, as at the password login.
    for _ in range(6):
        enter_ = app["new"]().post("/api/auth/hub", json={"ticket": ticket(), "otp": "000000"})
    assert "LOCKED" in enter_.text


@pytest.mark.parametrize("bad", ["https://evil.example/", "//evil.example", "/atip\\evil", "/edu/", "/atip/a b", "/atipx",
                                 "javascript:alert(1)", '/atip/"><script>'])
def test_it_never_sends_anyone_out_of_atip(app, bad):
    r = enter(app["new"](), ticket(next=bad))
    assert r.status_code == 200 and "evil" not in r.text and "alert" not in r.text
    # Whatever stays inside /atip is escaped, so it cannot end the attribute it is in.
    assert 'content="0;url=/atip/"' in r.text or "url=/atip/&quot;&gt;&lt;script&gt;" in r.text, r.text[:400]


def test_the_button_and_the_way_to_the_hub(app, monkeypatch):
    c = app["new"]()
    assert "Continue with bkesari.com" in c.get("/login").text
    r = c.get("/api/auth/hub", params={"next": "/atip/orders?x=1"})
    assert r.status_code == 302 and r.headers["location"] == "https://bkesari.com/hub/atip?next=%2Fatip%2Forders%3Fx%3D1"
    for name in ("ATIP_HUB_SECRET", "ATIP_HUB_LOGINS"):
        with monkeypatch.context() as m:
            m.setenv(name, "short" if name.endswith("SECRET") else "")
            assert "Continue with bkesari.com" not in c.get("/login").text
            assert enter(app["new"](), ticket()).status_code == 404, name


def test_off_in_single_user_mode(app, tmp_path):
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    assert enter(app["new"](), ticket()).status_code == 404


def test_the_password_login_is_as_before(app):
    c = app["new"]()
    assert c.post("/api/auth/login", json={"username": "owner.admin", "password": "wrong"}).status_code == 401
    r = c.post("/api/auth/login", json={"username": "owner.admin", "password": PASSWORD})
    assert r.status_code == 200 and "atip_refresh" in r.headers["set-cookie"]


def test_a_ticket_made_by_the_hub_is_understood(app):
    """The exact bytes portal/access.js signs (bkesari-platform tests/access.pg.test.js pins the same vector)."""
    from enterprise import hub_login as H
    t = ("eyJlbWFpbCI6ImJvc3NAZXhhbXBsZS5jb20iLCJpYXQiOjE4MDAwMDAwMDAsImV4cCI6MTgwMDAwMDEyMCwianRpIjoidmVjdG9y"
         "LTEiLCJuZXh0IjoiL2F0aXAvIn0."
         "UoXJySUc8tycqLtcEI3ISYmkkRfolt4fO3gdJVQnn9A")
    c = H.read_ticket(t, now=1800000001)
    assert c == {"email": BOSS, "jti": "vector-1", "next": "/atip/"}
