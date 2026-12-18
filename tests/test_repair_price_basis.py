"""tools/repair_price_basis.py: which rows are put back on one basis, which are left alone, and the undo."""
import sqlite3
from datetime import date, timedelta

import pytest

from tools import repair_price_basis as T


@pytest.fixture
def db():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE prices_daily (id INTEGER PRIMARY KEY, symbol, date, open REAL, high REAL, low REAL, close REAL, "
              "volume INTEGER, delivery_qty INTEGER, series DEFAULT 'EQ', source)")
    c.execute("CREATE TABLE corporate_actions (id INTEGER PRIMARY KEY, symbol, ex_date, status, price_factor REAL, "
              "price_rows INTEGER, volume_rows INTEGER, note, reconciled_at)")
    return c


def add(c, nse, sym, d, raw, ratio, vratio=1.0, source="dhan", in_nse=True):
    px = [raw * 0.99, raw * 1.02, raw * 0.97, raw]
    c.execute("INSERT INTO prices_daily (symbol,date,open,high,low,close,volume,source) VALUES (?,?,?,?,?,?,?,?)",
              (sym, d, *(round(x * ratio, 2) for x in px), int(1000 * vratio), source))
    if in_nse:
        nse[(sym, d)] = dict(zip((*T.PX, "volume"), (*px, 1000.0)))


def days(end, n):
    e = date.fromisoformat(end)
    return [str(e - timedelta(days=n - i)) for i in range(n)]


def cupid(c, nse, hole_in_nse=True):
    ds = days("2026-03-09", 20)
    for i, d in enumerate(ds):              # 10 adjusted Dhan rows, then 10 raw archive rows
        add(c, nse, "CUPID", d, 300 + i, 0.2 if i < 10 else 1.0, source="dhan" if i < 10 else "bhavcopy_archive",
            in_nse=not (hole_in_nse and i in (4, 14)))
    add(c, nse, "CUPID", "2026-03-09", 64, 1.0)
    c.execute("INSERT INTO corporate_actions (symbol,ex_date,status) VALUES ('CUPID','2026-03-09','no_data')")
    return ds


def closes(c, sym):
    return [r[0] for r in c.execute("SELECT close FROM prices_daily WHERE symbol=? ORDER BY date", (sym,))]


def test_raw_rows_before_a_bonus_are_scaled_once_and_undone(db, tmp_path):
    nse = {}
    cupid(db, nse)
    before = db.execute("SELECT * FROM prices_daily").fetchall(), db.execute("SELECT * FROM corporate_actions").fetchall()
    p = T.plan(db, nse)
    assert sum("close" in c["new"] for c in p["changes"]) == 10          # the day NSE lacks goes with its neighbours
    assert T.apply(db, T.code(p), tmp_path / "u.json", nse)["rows"] == 20
    assert closes(db, "CUPID") == pytest.approx([(300 + i) * 0.2 for i in range(20)] + [64], abs=0.01)
    assert db.execute("SELECT DISTINCT volume FROM prices_daily WHERE date<'2026-03-09'").fetchall() == [(5000,)]
    assert db.execute("SELECT status, price_factor FROM corporate_actions").fetchone() == ("adjusted", 0.2)
    assert not T.plan(db, nse)["changes"]
    T.undo(db, tmp_path / "u.json")
    assert before == (db.execute("SELECT * FROM prices_daily").fetchall(), db.execute("SELECT * FROM corporate_actions").fetchall())


def test_another_plan_is_refused(db, tmp_path):
    nse = {}
    cupid(db, nse)
    with pytest.raises(SystemExit):
        T.apply(db, "000000000000", tmp_path / "u.json", nse)
    assert closes(db, "CUPID")[10] == 310 and not (tmp_path / "u.json").exists()


def test_an_unsettled_split_row_blocks_the_write(db, tmp_path):
    nse = {}
    ds = cupid(db, nse)
    db.execute("UPDATE prices_daily SET close=close*0.5 WHERE date=?", (ds[12],))       # on neither basis
    p = T.plan(db, nse)
    assert any(u["blocks"] for u in p["unconfirmed"])
    with pytest.raises(SystemExit):
        T.apply(db, T.code(p), tmp_path / "u.json", nse)


def test_rights_rows_need_nse(db):
    nse = {}
    for i, d in enumerate(days("2026-10-13", 12)):
        add(db, nse, "OLAELEC", d, 50, 1.0 if i in (3, 5) else 0.982063, in_nse=i != 5)
    p = T.plan(db, nse)
    assert [c["new"]["close"] for c in p["changes"]] == [49.1]
    assert [u["blocks"] for u in p["unconfirmed"] if u["symbol"] == "OLAELEC"] == [False]


def test_odd_days_are_rewritten_and_real_moves_are_not(db):
    nse = {}
    ds = days("2022-10-01", 40)
    for i, d in enumerate(ds):
        add(db, nse, "SHRIPISTON", d, 120, 0.6667 * (0.667 if i in (15, 16, 30) else 1.0))
        add(db, nse, "GLENMARK", d, 520 if i in (15, 16) else 409, 1.0)                  # rose 27 % and NSE agrees
    p = T.plan(db, nse)
    assert [(c["symbol"], c["date"]) for c in p["changes"]] == [("SHRIPISTON", ds[i]) for i in (15, 16, 30)]
    assert all(c["new"]["close"] == pytest.approx(80.0, abs=0.02) for c in p["changes"])


def test_rows_before_an_older_split_follow_their_neighbours(db, tmp_path):
    nse = {}
    ds = cupid(db, nse)
    for i, d in enumerate(days(ds[0], 5)):          # raw 20 x higher before a split the stored history already carries
        add(db, nse, "CUPID", d, 6000 + i, 0.2 * 0.05)
    p = T.plan(db, nse)
    assert not [u for u in p["unconfirmed"] if u.get("blocks")]
    assert sum("close" in c["new"] for c in p["changes"]) == 10


def test_motherson_takes_the_level_of_its_correct_days(db):
    nse = {}
    ds = days("2022-01-14", 10)
    for i, d in enumerate(ds):                       # only day 4 already has the 2025 bonus
        add(db, nse, "MOTHERSON", d, 234.8, 0.36901 if i == 4 else 0.4983, vratio=1.5 if i == 4 else 3.0)
    nse = {("MOTHERSUMI", d): v for (_, d), v in nse.items()}
    del nse[("MOTHERSUMI", ds[7])]                   # a day NSE's store lacks: its neighbours decide
    add(db, nse, "MOTHERSON", "2024-04-29", 130, 1.0)
    add(db, nse, "MOTHERSON", "2024-04-30", 130, 2 / 3)
    new = {c["date"]: c["new"] for c in T.plan(db, nse)["changes"]}
    assert new[ds[0]]["close"] == pytest.approx(86.65, abs=0.02)
    assert new[ds[7]]["close"] == pytest.approx(86.65, abs=0.05)
    assert new[ds[4]] == {"volume": 3000}
    assert new["2024-04-29"]["close"] == pytest.approx(86.67, abs=0.01) and "2024-04-30" not in new
