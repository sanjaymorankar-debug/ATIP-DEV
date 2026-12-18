"""
Nifty fall risk before the open, and a live alert at -300 points (14 Dec 2026 market-fall study:
docs/reports/2026-12-14-market-fall-options, REPORT.md and study.py in the main folder). OFF until the owner turns it
on: with session_settings fall_risk_alerts unset or OFF, nothing here runs, sends or writes.

1. Fall-risk line in the 08:30 brief (alerts/telegram.py send_morning_digest -> brief_line).
   Walk-forward L2 logistic regression (numpy Newton, lambda 1, inputs standardised on the rows before each refit,
   refit every 21 sessions after the first 500) on what is known before 09:15 IST:
     S&P 500 and Nasdaq log returns, US VIX % change      -- the last US close strictly before the Indian date
     Nikkei, Hang Seng, Brent, dollar index, USD/INR       -- log returns, the last close strictly before the date
     Nifty's previous-day and 5-day returns, its distance from the 20-day average
     India VIX's previous close and its 1-day change
   Target: a Nifty close at least FALL_PCT (1.16 % = 300 points at ~25,900) below the previous close.
   HIGH = today's probability is in the model's own top 10 % of walk-forward mornings; LOW = India VIX under 12 and
   the probability under the walk-forward median; NORMAL otherwise. The study's walk-forward on 12 years of Yahoo
   data: AUC 0.708, the top 10 % of mornings fell 25.4 % of the time against a 7.4 % base, catching 34 % of falls.
   Each reading is kept in fall_risk_log so the live record can be checked against that.

2. Live alert when Nifty is FALL_PCT below the previous close (alerts/telegram.py check_nifty_fall_alert), once a day,
   with India VIX's change since its previous close: CALM under +10 %, PANIC at +10 % or more (study: after a calm
   fall Nifty was higher 5 days later 60 % of the time, +0.73 %; after a panic fall 52 %, -0.44 %).

The model needs MIN_SESSIONS sessions with every input (the walk-forward's first 500, then enough out-of-sample
mornings for the cuts). The VPS keeps only the global closes its own 15-minute fetch stored since it went live, so
the history must be backfilled once (owner's yes; a dry run by default):

    python -m research.fall_risk backfill                  # dry run: what is stored, what would be fetched
    python -m research.fall_risk backfill --apply          # 10 years of every global series + US VIX, India VIX, Nifty
    python -m research.fall_risk status [--date 2026-12-15]  # the setting, today's reading and the walk-forward record
    python -m research.fall_risk setting on --ack          # turn both on (owner's yes); "setting off" needs nothing

data.markets.backfill_global_history fetches the history; refresh_history() keeps the model's series current at 08:20.
From research/market_pulse this reuses the stored series and its row reader; its design() / _ridge() regress the
size of the move (ridge, 250-session window) and line inputs up by a one-day shift, while this is a fall / no-fall
logistic model on the study's "last close strictly before" alignment, kept as the study ran it so its numbers hold.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

SETTING = "fall_risk_alerts"          # session_settings: ON / OFF (unset = OFF)
FALL_PCT = 1.16                       # % below the previous close: 300 points at Nifty ~25,900 (14 Dec 2026)
FALL_POINTS = 300                     # how the owner says it; the rule is FALL_PCT
PANIC_VIX_PCT = 10.0                  # India VIX up this much or more since its close = a panic fall
LOW_VIX = 12.0                        # India VIX under this (and the model under its median) = LOW
HIGH_TOP = 0.10                       # HIGH = the model's top 10 % of walk-forward mornings
WF_START, WF_EVERY, LAM = 500, 21, 1.0
MIN_OOS = 250                         # out-of-sample mornings needed before the cuts mean anything
MIN_SESSIONS = WF_START + MIN_OOS
STALE_DAYS = 7                        # an input whose last close is older than this before the date is stale
PERIOD = "10y"

# global_market_history series -> (feature, move): the last close strictly before the Indian date
GLOBAL = {
    "sp500": ("spx_r", "log"), "nasdaq": ("ndx_r", "log"), "us_vix": ("usvix_chg", "pct"),
    "nikkei": ("nik_r", "log"), "hangseng": ("hsi_r", "log"), "crude_brent": ("brent_r", "log"),
    "usd_index": ("dxy_r", "log"), "usd_inr": ("inr_r", "log"),
}
NIFTY, INDIA_VIX = "nifty50", "india_vix"
MODEL_SERIES = list(GLOBAL) + [NIFTY, INDIA_VIX]
FEATURES = ["spx_r", "ndx_r", "usvix_chg", "nik_r", "hsi_r", "brent_r", "dxy_r", "inr_r", "r1", "r5", "dist20", "vixl",
            "vixc"]
LABELS = {"spx_r": "S&P 500", "ndx_r": "Nasdaq", "usvix_chg": "US VIX", "nik_r": "Nikkei", "hsi_r": "Hang Seng",
          "brent_r": "Brent", "dxy_r": "Dollar index", "inr_r": "USD/INR", "r1": "Nifty previous day",
          "r5": "Nifty 5 days", "dist20": "Nifty vs 20-day average", "vixl": "India VIX", "vixc": "India VIX 1-day"}
# the 14 Dec 2026 study (12 years, 234 falls): what came 5 sessions after a fall, by India VIX's move that day
AFTER_FALL = {"CALM": "after a calm fall Nifty was higher 5 sessions later 60 % of the time (avg +0.73 %)",
              "PANIC": "after a panic fall the fall tended to continue (5 sessions later avg -0.44 %, 52 % up)"}
TOUCH_NOTE = "55 % of days that touched this level closed at it or lower"

DDL = (
    """CREATE TABLE IF NOT EXISTS fall_risk_log (
        date DATE NOT NULL PRIMARY KEY, computed_at TIMESTAMP, status TEXT, band TEXT, prob REAL, high_cut REAL,
        median_cut REAL, india_vix REAL, auc REAL, top10_fell_pct REAL, base_pct REAL, oos_days INTEGER,
        sessions INTEGER, inputs_json TEXT)""",
)


def ensure_tables(conn):
    for d in DDL:
        conn.execute(d)


def _rows(conn, sql, args=()):
    from research.market_pulse import _rows as rows
    return rows(conn, sql, args)


# -- the setting ---------------------------------------------------------------------------------------------------

def enabled(conn) -> bool:
    """True only when the owner has set session_settings fall_risk_alerts to ON."""
    try:                                  # read each minute by the live check: no table creation here
        r = conn.execute("SELECT value FROM session_settings WHERE name = ?", (SETTING,)).fetchone()
    except Exception as e:                # no session_settings table yet = never turned on
        log.debug(f"  fall-risk setting unreadable: {e}")
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    if not r:
        return False
    v = r["value"] if hasattr(r, "keys") else r[0]
    return str(v).strip().upper() in ("ON", "1", "TRUE", "YES")


def set_enabled(conn, on: bool, ack: bool = False, reason: str = "") -> dict:
    """Turn the brief line and the live alert on (needs ack=True: the owner's yes) or off (needs nothing)."""
    from ops.role import refuse
    from orders import sessions
    refuse("changing the fall-risk alerts")
    if on and not ack:
        raise PermissionError(f"turning {SETTING} on adds a line to the 08:30 brief and a live Telegram alert: "
                              "confirm it (ack)")
    sessions.ensure_tables(conn)
    was = enabled(conn)
    conn.execute("INSERT OR REPLACE INTO session_settings (name, value, updated_at) VALUES (?, ?, ?)",
                 (SETTING, "ON" if on else "OFF", sessions._now()))
    sessions._event(conn, None, "SETTING", {"setting": SETTING, "from": "ON" if was else "OFF",
                                            "to": "ON" if on else "OFF", "reason": reason})
    conn.commit()
    log.info(f"  {SETTING}: {'ON' if was else 'OFF'} -> {'ON' if on else 'OFF'} ({reason or 'no reason given'})")
    return {"setting": SETTING, "on": on, "was": was}


# -- data ----------------------------------------------------------------------------------------------------------

def load_closes(conn) -> dict:
    """{series: daily closes} for every input. Nifty and India VIX days Yahoo has not published yet are filled from
    ATIP's own rows: market_health.nifty_close and the day's last index_levels India VIX from 15:25 on."""
    rows = _rows(conn, f"SELECT series, date, close FROM global_market_history WHERE series IN "
                       f"({','.join('?' * len(MODEL_SERIES))}) AND close > 0 ORDER BY date", MODEL_SERIES)
    by = {s: {} for s in MODEL_SERIES}
    for r in rows:
        by[r["series"]][pd.Timestamp(str(r["date"])[:10])] = float(r["close"])
    for r in _rows(conn, "SELECT date, nifty_close FROM market_health WHERE nifty_close > 0 ORDER BY date"):
        by[NIFTY].setdefault(pd.Timestamp(str(r["date"])[:10]), float(r["nifty_close"]))
    for r in _rows(conn, "SELECT i.date AS date, i.india_vix AS v FROM index_levels i JOIN (SELECT date, MAX(time) AS t "
                         "FROM index_levels WHERE india_vix > 0 AND time >= '15:25' GROUP BY date) m "
                         "ON i.date = m.date AND i.time = m.t WHERE i.india_vix > 0"):
        by[INDIA_VIX].setdefault(pd.Timestamp(str(r["date"])[:10]), float(r["v"]))
    return {s: pd.Series(v, dtype=float).sort_index() for s, v in by.items()}


def _closes(closes: dict, series: str, before=None) -> pd.Series:
    """The stored closes of `series`, only those dated before `before` when given. Always date-indexed: an empty
    pd.Series has a number index, and comparing that with a date raises TypeError (19 Dec 2026: the VPS had no US VIX
    or India VIX row before its first backfill, so `status` crashed)."""
    c = closes.get(series)
    if c is None or c.dropna().empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    c = c.dropna()
    return c if before is None else c[c.index < before]


def _before(series: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Value of `series` on its last date strictly before each date of `index` (a US close is 02:30 IST next day)."""
    s = series.dropna().sort_index()
    if s.empty:
        return pd.Series(np.nan, index=index)
    left = pd.DataFrame({"date": index}).sort_values("date")
    right = pd.DataFrame({"date": s.index, "v": s.values}).sort_values("date")
    m = pd.merge_asof(left, right, on="date", allow_exact_matches=False)
    return m.set_index("date")["v"].reindex(index)


def frame(closes: dict, as_of=None, fall_pct: float = FALL_PCT) -> pd.DataFrame:
    """One row per Nifty session (and one for `as_of`, whose target is unknown): the features and `fall`.
    Every close dated on or after `as_of` is ignored: a part-day Yahoo bar must not leak into the morning's inputs."""
    cut = pd.Timestamp(as_of) if as_of is not None else None
    nifty, vix = _closes(closes, NIFTY, cut), _closes(closes, INDIA_VIX, cut)
    if nifty.empty:
        return pd.DataFrame()
    idx = nifty.index.union(pd.DatetimeIndex([cut])) if cut is not None else nifty.index
    d = pd.DataFrame(index=idx)
    d["C"] = nifty.reindex(idx)
    d["pc"] = d.C.shift()
    d["ret"] = d.C / d.pc - 1
    d["vix"] = vix.reindex(idx).ffill()
    d["vix_prev"] = d.vix.shift()
    d["vix_chg"] = d.vix / d.vix_prev - 1
    d["fall"] = (d.ret <= -fall_pct / 100).astype(float).where(d.ret.notna())
    d = d.iloc[1:].copy()                 # as the study: the first session (no previous close) goes before the lags
    for s, (col, kind) in GLOBAL.items():
        c = _closes(closes, s, cut)
        mv = np.log(c / c.shift()) if kind == "log" else c / c.shift() - 1
        d[col] = _before(mv, d.index)
    d["r1"] = d.ret.shift()
    d["r5"] = d.C.shift() / d.C.shift(6) - 1
    d["dist20"] = d.C.shift() / d.C.shift().rolling(20).mean() - 1
    d["vixl"] = d.vix_prev
    d["vixc"] = d.vix_chg.shift()
    return d


# -- the model (the study's numpy logistic regression) -------------------------------------------------------------

def fit(X: np.ndarray, y: np.ndarray, lam: float = LAM) -> np.ndarray:
    """L2 logistic regression by Newton's method; the intercept is not penalised."""
    Xb = np.c_[np.ones(len(X)), X]
    w = np.zeros(Xb.shape[1])
    pen = np.r_[0, np.ones(len(w) - 1)]
    for _ in range(50):
        p = 1 / (1 + np.exp(-Xb @ w))
        g = Xb.T @ (p - y) + lam * pen * w
        H = (Xb * (p * (1 - p))[:, None]).T @ Xb + lam * np.diag(pen)
        step = np.linalg.solve(H, g)
        w -= step
        if np.abs(step).max() < 1e-8:
            break
    return w


def _standardise(X):
    mu, sd = X.mean(0), X.std(0) + 1e-12
    return mu, sd


def predict(w, X, mu, sd):
    return 1 / (1 + np.exp(-(np.c_[np.ones(len(X)), (X - mu) / sd] @ w)))


def walk_forward(d: pd.DataFrame, cols=FEATURES, target="fall", start=WF_START, every=WF_EVERY):
    """Out-of-sample probabilities: refit every `every` sessions on all the rows before, score the next block."""
    df = d[cols + [target]].dropna()
    X, y = df[cols].to_numpy(float), df[target].to_numpy(float)
    p = np.full(len(df), np.nan)
    for i in range(start, len(df), every):
        mu, sd = _standardise(X[:i])
        w = fit((X[:i] - mu) / sd, y[:i])
        j = slice(i, min(i + every, len(df)))
        p[j] = predict(w, X[j], mu, sd)
    out = pd.Series(p, index=df.index).dropna()
    return out, df[target].reindex(out.index)


def auc(score, y) -> float:
    y = np.asarray(y, bool)
    r = pd.Series(np.asarray(score, float)).rank().to_numpy()
    npos, nneg = y.sum(), (~y).sum()
    return float((r[y].sum() - npos * (npos + 1) / 2) / (npos * nneg)) if npos and nneg else float("nan")


def top_stats(p: pd.Series, y: pd.Series, q: float) -> dict:
    sel = p >= p.quantile(1 - q)
    return {"days": int(sel.sum()), "fell_pct": round(100 * float(y[sel].mean()), 1),
            "caught_pct": round(100 * float(y[sel].sum() / max(1, y.sum())), 1)}


def band(prob: float, high_cut: float, median_cut: float, india_vix) -> str:
    if prob >= high_cut:
        return "HIGH"
    if india_vix is not None and india_vix < LOW_VIX and prob < median_cut:
        return "LOW"
    return "NORMAL"


def _prev_session(day: date) -> date:
    from utils.trading_calendar import last_trading_day
    return last_trading_day(day - timedelta(days=1))


def assess(conn, as_of=None, closes: dict | None = None, fall_pct: float = FALL_PCT) -> dict:
    """The morning's reading for `as_of` (default today) from the stored closes, with the walk-forward record.
    status: OK, INSUFFICIENT (too little history), STALE (an input has not been updated) or NO_DATA."""
    as_of = pd.Timestamp(as_of or date.today()).normalize()
    closes = closes if closes is not None else load_closes(conn)
    d = frame(closes, as_of, fall_pct)
    out = {"date": str(as_of.date()), "fall_pct": fall_pct, "model": "walk-forward L2 logistic, 13 pre-open inputs"}
    if d.empty or as_of not in d.index:
        return {**out, "status": "NO_DATA", "sessions": 0, "reason": "no Nifty closes stored"}
    hist = d.drop(index=as_of)
    full = hist[FEATURES + ["fall"]].dropna()
    out["sessions"] = len(full)
    if len(full) < MIN_SESSIONS:
        none = [s for s in MODEL_SERIES if _closes(closes, s, as_of).empty]
        return {**out, "status": "INSUFFICIENT",
                "reason": f"needs {MIN_SESSIONS} sessions with every input, has {len(full)}"
                          + (f"; nothing stored for {', '.join(none)}" if none else "") + " "
                          f"(backfill: python -m research.fall_risk backfill --apply)"}
    # stale inputs: each series' last close must be recent, and Nifty's must be the previous session's
    stale = []
    for s in MODEL_SERIES:
        c = _closes(closes, s, as_of)
        if c.empty or (as_of - c.index[-1]).days > STALE_DAYS:
            stale.append(f"{s} (last {c.index[-1].date() if not c.empty else 'never'})")
    prev = _prev_session(as_of.date())
    last_nifty = hist.index[-1].date()
    if last_nifty < prev:
        stale.append(f"nifty50 close for {prev} (last {last_nifty})")
    vx = _closes(closes, INDIA_VIX, as_of)
    if not vx.empty and vx.index[-1].date() < prev:
        stale.append(f"india_vix close for {prev} (last {vx.index[-1].date()})")
    row = d.loc[as_of, FEATURES]
    missing = [LABELS[c] for c in FEATURES if pd.isna(row[c])]
    p_wf, y_wf = walk_forward(d)
    high_cut, median_cut = float(p_wf.quantile(1 - HIGH_TOP)), float(p_wf.quantile(0.5))
    out.update({"oos_days": len(p_wf), "base_pct": round(100 * float(y_wf.mean()), 1),
                "auc": round(auc(p_wf, y_wf), 3), "top10": top_stats(p_wf, y_wf, HIGH_TOP),
                "high_cut": round(high_cut, 4), "median_cut": round(median_cut, 4),
                "india_vix": None if pd.isna(row["vixl"]) else round(float(row["vixl"]), 2),
                "last_close": round(float(hist.C.iloc[-1]), 2), "last_close_date": str(last_nifty),
                "inputs": {LABELS[c]: (None if pd.isna(row[c]) else
                                       round(float(row[c]) * (1 if c == "vixl" else 100), 3)) for c in FEATURES}})
    if stale or missing:
        return {**out, "status": "STALE", "stale": stale, "missing": missing,
                "reason": "; ".join(filter(None, ["stale: " + ", ".join(stale) if stale else "",
                                                  "missing: " + ", ".join(missing) if missing else ""]))}
    X, y = full[FEATURES].to_numpy(float), full["fall"].to_numpy(float)
    mu, sd = _standardise(X)
    w = fit((X - mu) / sd, y)
    prob = float(predict(w, row.to_numpy(float)[None, :], mu, sd)[0])
    out.update({"status": "OK", "prob": round(prob, 4), "band": band(prob, high_cut, median_cut, out["india_vix"]),
                "points": round(out["last_close"] * fall_pct / 100)})
    return out


def record(conn, res: dict) -> None:
    """Keep the reading (one row a day) so the live record can be compared with the walk-forward one."""
    ensure_tables(conn)
    conn.execute("INSERT OR REPLACE INTO fall_risk_log (date, computed_at, status, band, prob, high_cut, median_cut, "
                 "india_vix, auc, top10_fell_pct, base_pct, oos_days, sessions, inputs_json) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (res["date"], datetime.now().strftime("%Y-%m-%d %H:%M:%S"), res.get("status"), res.get("band"),
                  res.get("prob"), res.get("high_cut"), res.get("median_cut"), res.get("india_vix"), res.get("auc"),
                  (res.get("top10") or {}).get("fell_pct"), res.get("base_pct"), res.get("oos_days"),
                  res.get("sessions"), json.dumps({k: res.get(k) for k in ("inputs", "reason")}, default=str)))
    conn.commit()


def _pct(x) -> str:
    return f"{100 * x:.0f} %" if x >= 0.095 else f"{100 * x:.1f} %"


def brief_line(conn, now: datetime | None = None) -> str | None:
    """The 08:30 brief's fall-risk line, or None while the setting is OFF. Never raises."""
    if not enabled(conn):
        return None
    now = now or datetime.now()
    try:
        res = assess(conn, now.date())
    except Exception as e:
        log.warning(f"  fall risk: {e}")
        return f"<b>Fall risk:</b> — not computed ({_esc(str(e)[:120])})"
    try:
        record(conn, res)
    except Exception as e:
        log.warning(f"  fall_risk_log: {e}")
    return format_line(res)


def _esc(s) -> str:
    from html import escape
    return escape(str(s))


def format_line(res: dict) -> str:
    pts = f" (≈{res['points']} pts)" if res.get("points") else ""
    if res.get("status") != "OK":
        return f"<b>Fall risk:</b> — {_esc(res.get('reason') or res.get('status'))}"
    t = res["top10"]
    vix = f" · India VIX {res['india_vix']:.1f}" if res.get("india_vix") is not None else ""
    if res["band"] == "HIGH":
        return (f"🔴 <b>Fall risk: HIGH</b> — {_pct(res['prob'])} chance of a {res['fall_pct']:.2f} %+ fall{pts} "
                f"today, a top-10 % morning (in the past {t['fell_pct']:.0f} % of those fell, against "
                f"{res['base_pct']:.1f} % of all mornings){vix}")
    if res["band"] == "LOW":
        return (f"🟢 <b>Fall risk: Low</b> — India VIX under {LOW_VIX:.0f} and the model {_pct(res['prob'])}, "
                f"below its median {_pct(res['median_cut'])}{vix}")
    return (f"<b>Fall risk:</b> Normal — {_pct(res['prob'])} chance of a {res['fall_pct']:.2f} %+ fall{pts} "
            f"(High from {_pct(res['high_cut'])}){vix}")


# -- the live -300 alert ---------------------------------------------------------------------------------------------

def _hist_close(conn, series: str, day: str):
    r = _rows(conn, "SELECT close FROM global_market_history WHERE series = ? AND date = ? AND close > 0",
              (series, day))
    return float(r[0]["close"]) if r else None


def _prior_snapshot(conn, col: str, day: str):
    r = _rows(conn, f"SELECT {col} AS v FROM index_levels WHERE date < ? AND {col} > 0 ORDER BY date DESC, time DESC "
                    f"LIMIT 1", (day,))
    return float(r[0]["v"]) if r else None


def fall_now(conn, day=None, fall_pct: float = FALL_PCT) -> dict | None:
    """The session's latest Nifty print against the previous close, from index_levels (09:15-15:30 rows of `day`).
    None when there is no print yet. Keys: nifty, time, prev_close, prev_source, pts, pct, fell, vix, vix_chg_pct,
    mood (CALM / PANIC / None)."""
    day = str(day or date.today())
    r = _rows(conn, "SELECT time, nifty50, nifty50_chg, india_vix, india_vix_chg FROM index_levels WHERE date = ? "
                    "AND time >= '09:15' AND time <= '15:30:59' AND nifty50 > 0 ORDER BY time DESC LIMIT 1", (day,))
    if not r:
        return None
    r = r[0]
    nifty = float(r["nifty50"])
    prev_day = str(_prev_session(date.fromisoformat(day)))
    prev, src = _hist_close(conn, NIFTY, prev_day), f"{prev_day} close"
    if prev is None and r["nifty50_chg"] is not None:
        prev, src = nifty / (1 + float(r["nifty50_chg"]) / 100), "Dhan change"
    if prev is None:
        prev, src = _prior_snapshot(conn, "nifty50", day), "last stored print"
    if not prev:
        return None
    vix = float(r["india_vix"]) if r["india_vix"] else None
    vix_prev = _hist_close(conn, INDIA_VIX, prev_day)
    if vix and vix_prev:
        vchg = (vix / vix_prev - 1) * 100
    elif r["india_vix_chg"] is not None:
        vchg = float(r["india_vix_chg"])
    else:
        vp = _prior_snapshot(conn, "india_vix", day)
        vchg = (vix / vp - 1) * 100 if vix and vp else None
    pct = (nifty / prev - 1) * 100
    return {"day": day, "time": str(r["time"])[:5], "nifty": round(nifty, 2), "prev_close": round(prev, 2),
            "prev_source": src, "pts": round(nifty - prev, 1), "pct": round(pct, 2), "fell": pct <= -fall_pct,
            "vix": vix, "vix_chg_pct": None if vchg is None else round(vchg, 1),
            "mood": None if vchg is None else ("PANIC" if vchg >= PANIC_VIX_PCT else "CALM")}


def alert_text(f: dict) -> str:
    vix = (f"India VIX {f['vix']:.2f}" if f.get("vix") else "India VIX —") + (
        f", {f['vix_chg_pct']:+.1f} % since its close" if f.get("vix_chg_pct") is not None else ", change unknown")
    mood = f.get("mood")
    lines = [f"<b>Nifty {f['nifty']:,.0f}</b> at {f['time']} IST: {f['pts']:+,.0f} pts ({f['pct']:+.2f} %) "
             f"from {f['prev_close']:,.0f} ({_esc(f['prev_source'])})",
             f"<b>{vix}</b>" + (f" → <b>{mood}</b> so far (the study's split: VIX up {PANIC_VIX_PCT:.0f} %+ by the "
                                f"close = panic)" if mood else ""),
             "",
             f"14 Dec study: {TOUCH_NOTE}; falls cluster (another within 5 sessions 50 % of the time)."]
    if mood:
        lines.append(AFTER_FALL[mood] + ".")
    return "\n".join(lines)


# -- history ---------------------------------------------------------------------------------------------------------

def coverage(conn) -> list:
    """Rows, first and last date stored for every series the model reads."""
    out = []
    for s in MODEL_SERIES:
        r = _rows(conn, "SELECT COUNT(*) AS n, MIN(date) AS a, MAX(date) AS b FROM global_market_history "
                        "WHERE series = ? AND close > 0", (s,))
        r = r[0] if r else {"n": 0, "a": None, "b": None}
        out.append({"series": s, "rows": int(r["n"] or 0), "first": str(r["a"])[:10] if r["a"] else None,
                    "last": str(r["b"])[:10] if r["b"] else None})
    return out


def backfill(conn, period: str = PERIOD, apply: bool = False) -> dict:
    """Dry run unless apply=True: what is stored and what would be fetched. With apply, 10 years of every global
    series (data.markets.backfill_global_history: GLOBAL_TICKERS + US VIX, India VIX and Nifty)."""
    from data.markets import GLOBAL_TICKERS, HISTORY_ONLY_TICKERS
    before = coverage(conn)
    tickers = {**GLOBAL_TICKERS, **HISTORY_ONLY_TICKERS}
    plan = {"period": period, "series": len(tickers), "tickers": tickers,
            "writes": "global_market_history (series, date) rows, INSERT OR REPLACE: existing days are overwritten "
                      "with Yahoo's close; no other table"}
    if not apply:
        return {"status": "DRY_RUN", "plan": plan, "stored": before,
                "note": "nothing fetched or written; add --apply (owner's yes) to run it"}
    from ops.role import refuse
    refuse("backfilling global history")
    from data.markets import backfill_global_history
    res = backfill_global_history(period=period)
    return {"status": res.get("status"), "result": res, "stored_before": before, "stored_after": coverage(conn)}


def refresh_history(period: str = "1mo") -> dict:
    """The model's series for the last month (the 08:20 job while the setting is ON): last night's US close and
    VIX, Asia, and Nifty / India VIX closes Yahoo has published since."""
    from data.markets import backfill_global_history
    return backfill_global_history(period=period, series=MODEL_SERIES)


# -- CLI -----------------------------------------------------------------------------------------------------------

def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ap = argparse.ArgumentParser(prog="python -m research.fall_risk", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backfill", help="10 years of global history (dry run unless --apply)")
    b.add_argument("--period", default=PERIOD)
    b.add_argument("--apply", action="store_true", help="fetch and write (owner's yes)")
    s = sub.add_parser("status", help="the setting, the reading for a date and the walk-forward record")
    s.add_argument("--date", default=None)
    t = sub.add_parser("setting", help="turn the brief line and the live alert on / off")
    t.add_argument("value", choices=["on", "off"])
    t.add_argument("--ack", action="store_true")
    t.add_argument("--reason", default="")
    args = ap.parse_args(argv)
    from db.schema import get_connection
    conn = get_connection()
    try:
        if args.cmd == "backfill":
            out = backfill(conn, args.period, apply=args.apply)
        elif args.cmd == "setting":
            out = set_enabled(conn, args.value == "on", ack=args.ack, reason=args.reason)
        else:
            res = assess(conn, args.date)
            out = {"setting": "ON" if enabled(conn) else "OFF", **res, "line": format_line(res)}
    finally:
        conn.close()
    print(json.dumps(out, indent=1, default=str))
    return out


if __name__ == "__main__":
    main()
