"""
Capturable swings (Phase 2, 15 Dec 2026), defined on the bars alone:

  an UP swing starts at a pivot low (the lowest low of 3 bars each side) and ends at the highest high of the next
  MIN_DAYS..MAX_DAYS bars, before any lower low. It counts when the move is at least the setting's size and the stock
  is liquid (20-day average turnover) and priced enough on the pivot day. Swings of one stock do not overlap. A DOWN
  swing is the mirror image.

The pivot is only known afterwards: a swing is a measure of what the market offered, never a signal.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class SwingConfig:
    name: str = "B"
    min_pct: float = 8.0            # size in %
    atr_mult: float = 2.0           # size in ATR(14) at the pivot
    mode: str = "both"              # "both": >= max(pct, mult x ATR%); "either": >= min of the two
    min_days: int = 3
    max_days: int = 20
    pivot: int = 3
    min_turnover: float = 10e7      # Rs 10 crore a day
    min_price: float = 20.0

    def threshold(self, atr_pct):
        a, b = self.min_pct, self.atr_mult * atr_pct
        return max(a, b) if self.mode == "both" else min(a, b)


SETTINGS = {"A": SwingConfig("A", mode="either"),                      # the prompt's wording: 2 x ATR or 8 %
            "B": SwingConfig("B"),                                     # 8 % and 2 x ATR (the headline setting)
            "C": SwingConfig("C", min_pct=15.0, atr_mult=3.0)}         # the large ones


def _one(sym, dates, high, low, atr_pct, turnover, close, cfg: SwingConfig, side: int) -> list:
    out, n, k = [], len(dates), cfg.pivot
    a, b = (low, high) if side == 1 else (high, low)      # start from a, end at b
    i = k
    while i < n - cfg.min_days:
        window = a[i - k:i + k + 1]
        v = a[i]
        if not (np.isfinite(v) and np.isfinite(atr_pct[i]) and v == (np.nanmin(window) if side == 1 else np.nanmax(window))):
            i += 1
            continue
        if not (turnover[i] >= cfg.min_turnover and close[i] >= cfg.min_price):
            i += 1
            continue
        end = min(n, i + cfg.max_days + 1)
        best, bj = 0.0, None
        for j in range(i + 1, end):
            if not np.isfinite(b[j]):
                continue
            if (side == 1 and low[j] < v) or (side == -1 and high[j] > v):
                break
            move = (b[j] / v - 1) * 100 * side
            if move > best and j - i >= cfg.min_days:
                best, bj = move, j
        if bj is not None and best >= cfg.threshold(atr_pct[i]):
            out.append({"symbol": sym, "side": "UP" if side == 1 else "DOWN", "start": dates[i], "end": dates[bj],
                        "start_i": i, "end_i": bj, "start_price": float(v), "end_price": float(b[bj]),
                        "move_pct": round(float(best), 2), "days": bj - i, "atr_pct": round(float(atr_pct[i]), 2),
                        "turnover_cr": round(float(turnover[i]) / 1e7, 1)})
            i = bj
        i += 1
    return out


def find(p: dict, ind: dict, cfg: SwingConfig = SETTINGS["B"], sides=(1, -1), start: str | None = None) -> pd.DataFrame:
    dates = list(p["close"].index)
    rows = []
    cols = {k: ind[k] for k in ("atr_pct", "turnover20")}
    for sym in p["close"].columns:
        hi, lo, cl = p["high"][sym].to_numpy(), p["low"][sym].to_numpy(), p["close"][sym].to_numpy()
        ap, to = cols["atr_pct"][sym].to_numpy(), cols["turnover20"][sym].to_numpy()
        for side in sides:
            rows += _one(sym, dates, hi, lo, ap, to, cl, cfg, side)
    df = pd.DataFrame(rows)
    if len(df) and start:
        df = df[df["start"] >= start].reset_index(drop=True)
    return df
