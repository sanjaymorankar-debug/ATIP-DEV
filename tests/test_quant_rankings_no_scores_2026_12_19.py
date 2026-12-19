"""
Quant scores are off by default, so a server can have none. /api/quant/rankings then asked PostgreSQL for the
date "None" and the /quant page showed "Could not load the rankings" instead of saying there are no scores
(17 Dec 2026). SQLite hid it: there as_of is text, and 'None' is merely a date that matches nothing.

So every request here is also checked for the statements it sends, and the same tests run on a live PostgreSQL
server when ATIP_TEST_POSTGRES_URL is set (as in CI).
"""

import os

import pytest

pytest.importorskip("fastapi")

LIVE_URL = os.environ.get("ATIP_TEST_POSTGRES_URL")
KEY = "mom_3m@1"
DAY = "2026-12-18"


def _fresh_postgres():
    psycopg = pytest.importorskip("psycopg")
    from urllib.parse import urlparse, urlunparse
    u = urlparse(LIVE_URL)
    name = (u.path or "/atip_test").lstrip("/")
    with psycopg.connect(urlunparse(u._replace(path="/postgres")), autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        c.execute(f'CREATE DATABASE "{name}"')


@pytest.fixture(params=["sqlite", "postgres"])
def quant(request, temp_db, monkeypatch):
    """(client, get_connection): the quant routes alone, on an ATIP database without any quant score."""
    import db.schema as schema
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from dashboard import quant_routes
    from dashboard.server import json_safe
    sent = []
    if request.param == "postgres":
        if not LIVE_URL:
            pytest.skip("set ATIP_TEST_POSTGRES_URL to run live PostgreSQL tests")
        from db import postgres as pg
        _fresh_postgres()
        monkeypatch.setattr(schema, "_PG_URL", [LIVE_URL])
        connect = lambda: pg.PgConnection(LIVE_URL)                                                   # noqa: E731
        monkeypatch.setattr(schema, "get_connection", connect)
    else:
        plain = schema.get_connection

        def connect():
            c = plain()
            c.set_trace_callback(sent.append)
            return c
    schema.init_db()
    app = FastAPI()
    quant_routes.register(app, [], Request, connect, json_safe)
    yield TestClient(app, raise_server_exceptions=False), connect
    assert not [s for s in sent if "'None'" in s], "None went to the database as a date"


def _score(connect, n=4):
    c = connect()
    try:
        for i in range(n):
            c.execute("INSERT INTO quant_factor_score (as_of, symbol, factor_key, kind, raw, score, `rank`, sector, "
                      "sector_rank, universe_size) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (DAY, f"S{i}", KEY, "factor", 1.0 - i / 10, 90.0 - i, i + 1, "IT", i + 1, n))
        c.commit()
    finally:
        c.close()


@pytest.mark.parametrize("extra", [{}, {"top": 25}, {"bottom": 5}, {"sector": "IT"}, {"by": "sector"}])
def test_rankings_are_empty_while_nothing_has_been_scored(quant, extra):
    client, _ = quant
    r = client.get("/api/quant/rankings", params={"key": KEY, **extra})
    assert (r.status_code, r.json()) == (200, [])            # [] is what the page turns into "No scores yet"


def test_status_and_scores_also_answer_without_any_score(quant):
    client, _ = quant
    s = client.get("/api/quant/status")
    assert s.status_code == 200 and s.json()["latest_scores"] is None and s.json()["coverage"] == []
    r = client.get("/api/quant/scores", params={"key": KEY})
    assert (r.status_code, r.json()) == (200, [])


def test_a_portfolio_without_scores_is_refused_with_the_reason(quant):
    client, connect = quant
    r = client.post("/api/quant/portfolios", json={"name": "P", "key": KEY, "top_n": 2})
    assert r.status_code == 400 and "no quant scores are stored yet" in r.json()["error"]
    c = connect()
    try:
        assert c.execute("SELECT COUNT(*) FROM quant_portfolio").fetchone()[0] == 0
    finally:
        c.close()


def test_rankings_use_the_latest_scores_or_the_date_asked_for(quant):
    client, connect = quant
    _score(connect)
    get = lambda **p: client.get("/api/quant/rankings", params={"key": KEY, **p}).json()             # noqa: E731
    assert [x["symbol"] for x in get()] == ["S0", "S1", "S2", "S3"]
    assert [x["symbol"] for x in get(top=2)] == ["S0", "S1"] and [x["symbol"] for x in get(bottom=1)] == ["S3"]
    assert len(get(as_of=DAY)) == 4 and get(as_of="2026-12-17") == []
    assert get(by="sector") == [{"sector": "IT", "mean_score": 88.5, "members": 4, "rank": 1}]


@pytest.mark.parametrize("path", ["rankings", "scores"])
@pytest.mark.parametrize("bad", ["None", "yesterday", "2026-13-40"])
def test_something_that_is_not_a_date_is_refused_not_an_internal_error(quant, path, bad):
    client, _ = quant
    r = client.get(f"/api/quant/{path}", params={"key": KEY, "as_of": bad})
    assert r.status_code == 400 and "YYYY-MM-DD" in r.json()["error"]
