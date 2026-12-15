"""
The missed-swing funnel on ATIP's OWN scores and trades, stored for the dashboard and the apps (tables
missed_swing_runs, missed_swings). Reads prices_daily, ai_scores and session_trades; writes only its two tables.

    python -m research.swing_capture                      # print the funnel since 29 Oct 2026
    python -m research.swing_capture --store              # and keep it (what the page and the apps show)
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd

from research.swing_capture import data as D, funnel as F, swings as SW

log = logging.getLogger("atip.swing_capture")

SINCE = "2026-10-29"          # the day the cash-pool sessions began
WARMUP_DAYS = 430             # calendar days of bars before `since`, for the 200-day average
IST = timezone(timedelta(hours=5, minutes=30))


def ensure_tables(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS missed_swing_runs (run_id TEXT PRIMARY KEY, created_at_ist TEXT, "
                 "setting TEXT, since TEXT, upto TEXT, top_n INTEGER, summary TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS missed_swings (run_id TEXT, symbol TEXT, side TEXT, start_date TEXT, "
                 "end_date TEXT, start_price REAL, end_price REAL, move_pct REAL, days INTEGER, atr_pct REAL, "
                 "stage TEXT, stage_label TEXT, best_rank INTEGER, weakest TEXT, exit_why TEXT, captured_pct REAL, "
                 "swing_rs REAL, mech_rs REAL)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_missed_swings_run ON missed_swings (run_id, stage)")


def session_trades(conn, p: dict) -> pd.DataFrame:
    """The sessions' trades in the funnel's shape: symbol index, entry / exit day index, gross %, why."""
    from research.swing_capture.baseline import _read
    dates = list(p["close"].index)
    col = {s: j for j, s in enumerate(p["close"].columns)}
    try:
        t = _read(conn, "SELECT session_id, symbol, buy_price, sell_price, status, opened_at_ist, closed_at_ist "
                        "FROM session_trades")
    except Exception:
        return pd.DataFrame(columns=["sym", "entry_i", "exit_i", "gross_pct", "why", "session"])
    idx = lambda ts: next((i for i, d in enumerate(dates) if d >= str(ts)[:10]), len(dates) - 1)
    rows = []
    for r in t.itertuples():
        if r.symbol not in col:
            continue
        closed = r.status == "CLOSED"
        last = p["close"][r.symbol].dropna()
        sell = float(r.sell_price) if closed else float(last.iloc[-1])
        rows.append({"sym": col[r.symbol], "session": r.session_id, "entry_i": idx(r.opened_at_ist),
                     "exit_i": idx(r.closed_at_ist) if closed else len(dates),
                     "gross_pct": (sell / float(r.buy_price) - 1) * 100, "why": "sold" if closed else "open"})
    return pd.DataFrame(rows, columns=["sym", "entry_i", "exit_i", "gross_pct", "why", "session"])


def no_free_slot(trades: pd.DataFrame, p: dict, created: dict) -> pd.Series:
    """True on the days every session that existed held a stock."""
    dates = list(p["close"].index)
    out = np.zeros(len(dates), bool)
    for i, d in enumerate(dates):
        alive = [s for s, born in created.items() if str(born)[:10] <= d]
        busy = set(trades[(trades["entry_i"] <= i) & (trades["exit_i"] > i)]["session"]) if len(trades) else set()
        out[i] = bool(alive) and all(s in busy for s in alive)
    return pd.Series(out)


def stored_scores(conn, p: dict) -> dict:
    from research.swing_capture.baseline import _read
    df = _read(conn, "SELECT symbol, date, atip_score, cri, vpi, mri, rri, zpi FROM ai_scores WHERE date >= ?",
               (p["close"].index[0],))
    df["date"] = df["date"].astype(str).str[:10]
    df = df.rename(columns={"atip_score": "atip"}).drop_duplicates(["symbol", "date"], keep="last")
    return {k: df.pivot(index="date", columns="symbol", values=k).reindex(index=p["close"].index,
            columns=p["close"].columns).astype(float) for k in ("atip", "cri", "vpi", "mri", "rri", "zpi")}


def build(conn, setting: str = "B", since: str = SINCE, p: dict | None = None) -> dict:
    cfg = SW.SETTINGS[setting]
    start = (date.fromisoformat(since) - timedelta(days=WARMUP_DAYS)).isoformat()
    p = p or D.load_panel(conn, start=start)
    ind = D.indicators(p)
    found = SW.find(p, ind, cfg, start=since)
    trades = session_trades(conn, p)
    try:
        created = {r[0]: r[1] for r in conn.execute(
            "SELECT id, COALESCE(created_at_ist, created_at) FROM trading_sessions").fetchall()}
    except Exception:
        created = {}
    top_n = len(created) or 10
    traced = F.trace(p, ind, stored_scores(conn, p), found, trades, top_n=top_n,
                     no_free_slot=no_free_slot(trades, p, created)) if len(found) else found
    table = F.table(traced).to_dict("records") if len(found) else []
    up = traced[traced["side"] == "UP"] if len(found) else found
    summary = {"funnel": table, "swings_up": int(len(up)), "swings_down": int(len(found) - len(up)),
               "traded": int(up["stage"].isin(["ok", "e", "f", "g"]).sum()) if len(found) else 0,
               "captured": int((up["stage"] == "ok").sum()) if len(found) else 0,
               "price_repairs": len(p.get("repairs") or []),
               "rule": f"{cfg.min_days}-{cfg.max_days} days, move >= {cfg.min_pct:g}% {'and' if cfg.mode == 'both' else 'or'} "
                       f"{cfg.atr_mult:g}xATR14, turnover >= Rs {cfg.min_turnover / 1e7:g} crore"}
    return {"setting": setting, "since": since, "upto": p["close"].index[-1], "top_n": top_n, "summary": summary,
            "swings": traced}


def store(conn, result: dict) -> str:
    ensure_tables(conn)
    now = datetime.now(IST)
    run_id = now.strftime("%Y%m%d-%H%M%S") + "-" + result["setting"]
    conn.execute("INSERT OR REPLACE INTO missed_swing_runs (run_id, created_at_ist, setting, since, upto, top_n, summary) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (run_id, now.strftime("%Y-%m-%d %H:%M:%S"), result["setting"], result["since"], result["upto"],
                  result["top_n"], json.dumps(result["summary"])))
    s = result["swings"]
    rows = [(run_id, r.symbol, r.side, r.start, r.end, r.start_price, r.end_price, r.move_pct, int(r.days), r.atr_pct,
             r.stage, F.STAGES[r.stage], None if pd.isna(r.best_rank) else int(r.best_rank),
             r.weakest if isinstance(r.weakest, str) else None, r.exit_why if isinstance(r.exit_why, str) else None,
             float(r.captured_pct), float(r.swing_rs), float(r.mech_rs)) for r in s.itertuples()] if len(s) else []
    conn.execute("DELETE FROM missed_swings WHERE run_id = ?", (run_id,))
    if rows:
        conn.executemany(f"INSERT INTO missed_swings VALUES ({','.join('?' * 18)})", rows)
    # the page shows the newest run of each setting: keep the last 8
    old = [r[0] for r in conn.execute("SELECT run_id FROM missed_swing_runs WHERE setting = ? ORDER BY run_id DESC",
                                      (result["setting"],)).fetchall()][8:]
    for rid in old:
        conn.execute("DELETE FROM missed_swings WHERE run_id = ?", (rid,))
        conn.execute("DELETE FROM missed_swing_runs WHERE run_id = ?", (rid,))
    conn.commit()
    return run_id


def latest(conn, setting: str = "B", stage: str | None = None, side: str = "UP", limit: int = 100) -> dict:
    """The newest stored run: its funnel and its largest missed swings."""
    ensure_tables(conn)
    r = conn.execute("SELECT run_id, created_at_ist, since, upto, top_n, summary FROM missed_swing_runs "
                     "WHERE setting = ? ORDER BY run_id DESC LIMIT 1", (setting,)).fetchone()
    if not r:
        return {"run": None, "setting": setting, "rows": [], "summary": None}
    q = ("SELECT symbol, side, start_date, end_date, move_pct, days, atr_pct, stage, stage_label, best_rank, weakest, "
         "captured_pct, mech_rs, swing_rs FROM missed_swings WHERE run_id = ? AND side = ? ")
    args: list = [r[0], side]
    if stage:
        q, args = q + "AND stage = ? ", args + [stage]
    else:
        q += "AND stage <> 'ok' "
    cur = conn.execute(q + "ORDER BY move_pct * (CASE WHEN side = 'DOWN' THEN -1 ELSE 1 END) DESC LIMIT ?",
                       (*args, max(1, min(int(limit), 500))))
    cols = [d[0] for d in cur.description]
    rows = [{c: row[i] for i, c in enumerate(cols)} for row in cur.fetchall()]
    return {"run": r[0], "created_at_ist": r[1], "since": r[2], "upto": r[3], "top_n": r[4], "setting": setting,
            "summary": json.loads(r[5]), "rows": rows}
