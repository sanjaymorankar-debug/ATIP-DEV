"""
The entry signals of the seven strategies compared in Phase 4 (15 Dec 2026). Every mask and rank at row t reads bars
up to and including t; an order made from it fills from t+1 (sim.py). Parameters are textbook values fixed before the
runs -- nothing here was tuned on the result.
"""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd

from research.swing_capture.sim import Exit, Order

TOP = 30                       # candidates kept per day

# ATIP's live exits (orders/arms.py)
ARM_S1 = Exit(stop_atr=(1.5, 3.0, 6.0), trail_after_pct=4.0, trail_pct=2.0, hold_days=15, hold_gain=4.0)
ARM_S5 = Exit(stop_pct=2.0, trail_after_pct=3.0, trail_pct=1.0, hold_days=15, hold_gain=3.0)
ARM_S3 = Exit(stop_pct=5.0, target_pct=10.0, max_days=20)
# ATR exits (orders/arms.ATR_SWING): stop 2 x ATR (3-10 %), from +2 x ATR a trail 3 x ATR (3-15 %) under the high,
# 20 sessions
ATR_EXIT = Exit(stop_atr=(2.0, 3.0, 10.0), trail_after_atr=(2.0, 3.0, 20.0), trail_atr=(3.0, 3.0, 15.0), max_days=20)
ATR_PARTIAL = replace(ATR_EXIT, partial_atr=(2.0, 3.0, 20.0))
MEAN_EXIT = Exit(stop_pct=8.0, max_days=10, exit_over_sma5=True)


def liquid(p, ind, min_turnover=2e7, min_price=20.0) -> pd.DataFrame:
    return (ind["turnover20"] >= min_turnover) & (p["close"] >= min_price)


def rank_fill_mask(p, ind, atip: pd.DataFrame, cri: pd.DataFrame) -> pd.DataFrame:
    """orders/autopick.py: HOLD (ATIP >= 50) stocks with CRI < 75, price >= 20, turnover >= Rs 2 crore."""
    return liquid(p, ind) & (atip >= 50) & (cri < 75)


def breakout(p, ind) -> pd.DataFrame:
    """20-day Donchian breakout on the close with 1.5 x average volume, above the 200-day average."""
    c = p["close"]
    return (c > ind["high20_prev"]) & (ind["volume_ratio"] >= 1.5) & (c > ind["sma200"]) & liquid(p, ind, 10e7)


def pullback(p, ind) -> pd.DataFrame:
    """Above a rising 50 EMA, RSI(14) dipped to 40-50 in the last 3 days, today closes over yesterday's high."""
    c, e50, rsi = p["close"], ind["ema50"], ind["rsi"]
    dipped = ((rsi >= 40) & (rsi <= 50)).shift(1).rolling(3, min_periods=1).max() == 1
    return (c > e50) & (e50 > e50.shift(10)) & dipped & (c > p["high"].shift(1)) & liquid(p, ind, 10e7)


def squeeze(p, ind) -> pd.DataFrame:
    """Bollinger width in its lowest fifth (120 days) within 5 sessions, then a close over the upper band on volume."""
    was = ind["bb_squeeze"].shift(1).rolling(5, min_periods=1).max() == 1
    return was & (p["close"] > ind["bb_up"]) & (ind["volume_ratio"] >= 1.2) & liquid(p, ind, 10e7)


def mean_reversion(p, ind) -> pd.DataFrame:
    """RSI(2) under 10 above the 200-day average, liquid large names only (Rs 100 crore a day)."""
    return (ind["rsi2"] < 10) & (p["close"] > ind["sma200"]) & liquid(p, ind, 100e7)


def orders(mask: pd.DataFrame, rank: pd.DataFrame, exit_: Exit, *, kind="open", max_gap=None, atr_pct=None,
           score: pd.DataFrame | None = None, gate: pd.Series | None = None, top: int = TOP) -> dict:
    """{day: [Order]} from a signal mask and a rank frame (higher rank value = bought first). max_gap None = 1 x ATR%."""
    m = mask.fillna(False).to_numpy(bool)
    rk = rank.to_numpy(float)
    ap = None if atr_pct is None else atr_pct.to_numpy(float)
    sc = None if score is None else score.to_numpy(float)
    g = None if gate is None else gate.to_numpy(bool)
    out = {}
    for t in range(m.shape[0]):
        if g is not None and not g[t]:
            continue
        cols = np.flatnonzero(m[t] & np.isfinite(rk[t]))
        if not len(cols):
            continue
        cols = cols[np.argsort(-rk[t, cols], kind="stable")][:top]
        out[t] = [Order(int(j), t, float(n), kind=kind, exit=exit_,
                        max_gap=max_gap if max_gap is not None else float(ap[t, j]) if ap is not None else 3.0,
                        score=None if sc is None else float(sc[t, j])) for n, j in enumerate(cols)]
    return out


def retest_orders(p: dict, gate: pd.Series | None, exit_: Exit = ARM_S3) -> dict:
    """The Kite breakout-retest arms: a resting buy at the breakout low from the first retest day, valid 10 sessions
    (research/kite_retest_study.find_setups, the same rule as strategy/breakout_retest.py)."""
    from research.kite_retest_study import find_setups
    long = []
    for f in ("open", "high", "low", "close", "volume"):
        long.append(p[f].stack().rename(f))
    d = pd.concat(long, axis=1).reset_index()
    d.columns = ["date", "symbol", "open", "high", "low", "close", "volume"]
    d["date"] = pd.to_datetime(d["date"])
    S = find_setups(d)
    day = {pd.Timestamp(x): i for i, x in enumerate(p["close"].index)}
    col = {s: j for j, s in enumerate(p["close"].columns)}
    g = None if gate is None else gate.to_numpy(bool)
    out: dict = {}
    for r in S.itertuples():
        t = day.get(pd.Timestamp(r.tdate))
        if t is None or (g is not None and not g[t]):
            continue
        out.setdefault(t, []).append(Order(col[r.sym], t, float(r.age), kind="gtt", price=float(r.b_low), valid=10, exit=exit_))
    for t in out:
        out[t].sort(key=lambda o: o.rank)
    return out


def merge(*books: dict) -> dict:
    out: dict = {}
    for b in books:
        for t, v in b.items():
            out.setdefault(t, []).extend(v)
    return out
