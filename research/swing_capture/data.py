"""
Price panel for the swing-capture study (15 Dec 2026): {field: DataFrame[date x symbol]} from prices_daily, with two
repairs that are applied in memory only (nothing is written back):

  * a SAWTOOTH row -- a price more than 25 % away from the bar before it, back within 15 % of that bar in the next three
    sessions (MOTHERSON's bonus-adjusted Saturday / Friday rows) -- is dropped;
  * a LEVEL SHIFT (a split or bonus left unadjusted, or two sources on different bases, CUPID) rescales the earlier
    history. It is taken as one only when a corporate action lies within 4 days, or the source changed and the ratio is
    2x or more, or the ratio is within 2 % of a split / bonus factor below 0.35. A real crash (YESBANK, March 2020)
    matches none of these and is kept.

repairs() says what was dropped or rescaled, so the report can list it.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

FIELDS = ("open", "high", "low", "close", "volume")
NOT_STOCKS = ("NIFTY50", "INDIAVIX", "BANKNIFTY")
SPIKE, BACK, SHIFT = 0.25, 0.15, 0.35
SPLIT_FACTORS = (0.1, 0.2, 0.25, 1 / 3)


def universe(conn) -> list[str]:
    """Every symbol ATIP has scored (the Nifty 500 list plus portfolio holdings) -- today's members, so any long
    backtest over it is survivorship-biased."""
    rows = conn.execute("SELECT DISTINCT symbol FROM ai_scores").fetchall()
    return sorted(r[0] for r in rows if r[0] not in NOT_STOCKS and not str(r[0]).startswith("__"))


def _read(conn, sql, params=()) -> pd.DataFrame:
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return pd.DataFrame([tuple(r[i] for i in range(len(cols))) for r in cur.fetchall()], columns=cols)


def read_prices(conn, symbols, start: str | None = None, end: str | None = None) -> pd.DataFrame:
    """Long frame [symbol, date, open, high, low, close, volume, series, source], oldest first, one row a day."""
    out = []
    syms = list(symbols)
    for i in range(0, len(syms), 200):
        chunk = syms[i:i + 200]
        out.append(_read(conn, "SELECT symbol, date, open, high, low, close, volume, series, source FROM prices_daily "
                               f"WHERE series IN ('EQ','BE') AND symbol IN ({','.join('?' * len(chunk))}) "
                               "AND date >= ? AND date <= ?", (*chunk, start or "1900-01-01", (end or "2999-12-31") + "T99")))
    df = pd.concat(out, ignore_index=True)
    df["date"] = df["date"].astype(str).str[:10]
    for f in FIELDS:
        df[f] = pd.to_numeric(df[f], errors="coerce")
    df = df[(df["close"] > 0) & (df["high"] > 0) & (df["low"] > 0) & (df["open"] > 0)]
    df = df.sort_values(["symbol", "date", "series"], ascending=[True, True, False])       # EQ before BE
    return df.drop_duplicates(["symbol", "date"], keep="first").reset_index(drop=True)


def _action_days(conn) -> dict:
    out: dict = {}
    try:
        for r in conn.execute("SELECT symbol, ex_date FROM corporate_actions "
                              "WHERE kind IN ('BONUS','SPLIT','DEMERGER','RIGHTS')").fetchall():
            out.setdefault(r[0], []).append(np.datetime64(str(r[1])[:10]))
    except Exception:
        pass
    return out


def clean_symbol(g: pd.DataFrame, action_days: list, log: list) -> pd.DataFrame:
    """One symbol's bars (oldest first) with sawtooth rows dropped and level shifts back-adjusted."""
    sym = g["symbol"].iloc[0]
    close = g["close"].to_numpy(float)
    keep = np.ones(len(g), bool)
    i, prev = 1, 0
    while i < len(g):
        r = close[i] / close[prev]
        if abs(r - 1) > SPIKE:
            back = next((k for k in range(i + 1, min(i + 4, len(g))) if abs(close[k] / close[prev] - 1) <= BACK), None)
            if back is not None:
                for k in range(i, back):
                    keep[k] = False
                    log.append({"symbol": sym, "date": g["date"].iat[k], "kind": "sawtooth_row", "ratio": round(close[k] / close[prev], 3)})
                i = back
                continue
        prev, i = i, i + 1
    g = g[keep].reset_index(drop=True)
    close, opn = g["close"].to_numpy(float), g["open"].to_numpy(float)
    dates = g["date"].to_numpy(dtype="datetime64[D]")
    src = g["source"].astype(str).to_numpy()
    factor = np.ones(len(g))
    for i in range(1, len(g)):
        r = close[i] / close[i - 1]
        if abs(r - 1) <= SHIFT:
            continue
        near_action = any(abs((dates[i] - a).astype(int)) <= 4 for a in action_days)
        src_change = src[i] != src[i - 1] and (r >= 2 or r <= 0.5)
        split_like = any(abs(r / f - 1) <= 0.02 for f in SPLIT_FACTORS)
        if near_action or src_change or split_like:
            adj = opn[i] / close[i - 1]              # the overnight step is the adjustment; the day's own move stays
            factor[:i] *= adj
            log.append({"symbol": sym, "date": g["date"].iat[i], "kind": "level_shift", "ratio": round(float(adj), 4)})
    for f in ("open", "high", "low", "close"):
        g[f] = g[f] * factor
    g["volume"] = g["volume"] / factor
    return g


def load_panel(conn, symbols=None, start: str | None = None, end: str | None = None, clean: bool = True) -> dict:
    """{field: DataFrame[date x symbol]} plus "repairs": the list of rows changed."""
    symbols = list(symbols) if symbols is not None else universe(conn)
    df = read_prices(conn, symbols, start, end)
    log: list = []
    if clean and len(df):
        acts = _action_days(conn)
        df = pd.concat([clean_symbol(g.reset_index(drop=True), acts.get(s, []), log)
                        for s, g in df.groupby("symbol", sort=False)], ignore_index=True)
    out = {f: df.pivot(index="date", columns="symbol", values=f).sort_index() for f in FIELDS}
    out["repairs"] = log
    return out


def nifty(conn, index) -> pd.Series:
    b = _read(conn, "SELECT date, close FROM prices_daily WHERE symbol = 'NIFTY50' ORDER BY date")
    b["date"] = b["date"].astype(str).str[:10]
    return b.drop_duplicates("date").set_index("date")["close"].reindex(index).ffill()


def indicators(p: dict) -> dict:
    """scores/validation.py's point-in-time indicators plus the ones the swing setups need. Every value at row t uses
    bars up to t only."""
    from scores.validation import indicators as base
    q = {f: p[f] for f in FIELDS}
    ind = base(q)
    c, h, l = p["close"], p["high"], p["low"]
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=0.5, adjust=False, min_periods=2).mean()
    dn = (-d).clip(lower=0).ewm(alpha=0.5, adjust=False, min_periods=2).mean()
    ind["rsi2"] = 100 - 100 / (1 + up / dn)
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()]).groupby(level=0).max()
    ind["atr"] = tr.rolling(14, min_periods=14).mean()      # the simple ATR14 the live exits use (orders/arms.atr_pct)
    ind["ema20"] = c.ewm(span=20, adjust=False, min_periods=20).mean()
    ind["ema50"] = c.ewm(span=50, adjust=False, min_periods=50).mean()
    ind["sma5"] = c.rolling(5, min_periods=5).mean()
    ind["sma50"] = c.rolling(50, min_periods=50).mean()
    mid, sd = c.rolling(20, min_periods=20).mean(), c.rolling(20, min_periods=20).std(ddof=0)
    ind["bb_up"], ind["bb_low"] = mid + 2 * sd, mid - 2 * sd
    ind["bb_width"] = 4 * sd / mid
    ind["bb_squeeze"] = (ind["bb_width"] <= ind["bb_width"].rolling(120, min_periods=60).quantile(0.2)).astype(float)
    ind["high20_prev"] = h.rolling(20, min_periods=20).max().shift(1)
    ind["low10"] = l.rolling(10, min_periods=5).min()
    ind["ret60"] = c / c.shift(60) - 1
    ind["above50"] = (c > ind["sma50"]).where(ind["sma50"].notna())
    ind["breadth50"] = ind["above50"].mean(axis=1) * 100
    ind["breadth20"] = (c > mid).where(mid.notna()).mean(axis=1) * 100
    return ind
