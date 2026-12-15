"""
Phase 4: the strategies on identical data, universe, costs and ten slots; the first 70 % of the sessions in-sample, the
last 30 % out-of-sample, each window simulated on its own with fresh capital.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from research.swing_capture import sim, strategies as ST

OOS_FRACTION = 0.30
FIRST_DAY = "2020-06-01"


def arrays(p: dict, ind: dict) -> tuple[dict, dict]:
    P = {f: p[f].to_numpy(float) for f in ("open", "high", "low", "close")}
    I = {k: ind[k].to_numpy(float) for k in ("atr", "sma5")}
    return P, I


def books(p, ind, pit, *, only=None) -> dict:
    """{name: (orders_by_day, simulate-kwargs)}. Rank = ATIP score for the ATIP strategies, else the setup's own."""
    atip, cri = pit["atip"], pit["cri"]
    gate50 = ind["breadth50"] >= 50
    atrp = ind["atr_pct"]
    rank_atip = atip - cri / 1000                       # score, then lower CRI
    rank_mom = ind["ret20"] / atrp                      # 20-day move in ATR units
    fill = ST.rank_fill_mask(p, ind, atip, cri)
    common = {"atr_pct": atrp}
    top50 = atip.rank(axis=1, ascending=False) <= 50
    top150 = atip.rank(axis=1, ascending=False) <= 150
    brk, pull, sq = ST.breakout(p, ind), ST.pullback(p, ind), ST.squeeze(p, ind)
    B = {
        "1 Baseline: ATIP rank-fill (S1 exits)": lambda: ST.orders(fill, rank_atip, ST.ARM_S1, kind="atip", gate=gate50, score=atip),
        "1b Control: rank-fill 2% stop (S5)": lambda: ST.orders(fill, rank_atip, ST.ARM_S5, kind="atip", score=atip),
        "1c Kite retest (S3, live)": lambda: ST.retest_orders(p, gate50),
        "2 Rank-fill + ATR exits": lambda: ST.orders(fill, rank_atip, ST.ATR_EXIT, kind="atip", gate=gate50, score=atip),
        "2b Rank-fill + ATR exits, open entry": lambda: ST.orders(fill, rank_atip, ST.ATR_EXIT, gate=gate50, score=atip, **common),
        "2c Rank-fill + ATR exits + half at 2 ATR": lambda: ST.orders(fill, rank_atip, ST.ATR_PARTIAL, kind="atip", gate=gate50, score=atip),
        "3 Breakout (20d high + volume)": lambda: ST.orders(brk, ind["volume_ratio"], ST.ATR_EXIT, gate=gate50, **common),
        "4 Pullback in uptrend": lambda: ST.orders(pull, ind["ret60"], ST.ATR_EXIT, gate=gate50, **common),
        "5 Volatility squeeze": lambda: ST.orders(sq, ind["volume_ratio"], ST.ATR_EXIT, gate=gate50, **common),
        "6 Mean reversion (RSI2, large caps)": lambda: ST.orders(ST.mean_reversion(p, ind), -ind["rsi2"], ST.MEAN_EXIT, max_gap=2.0),
        "7a Hybrid: ATIP top50 + breakout/pullback": lambda: ST.orders(top50 & (brk | pull), rank_atip, ST.ATR_EXIT, gate=gate50, score=atip, **common),
        "7b Hybrid: ATIP top150 + breakout": lambda: ST.orders(top150 & brk, rank_mom, ST.ATR_EXIT, gate=gate50, score=atip, **common),
        "7c Hybrid: 7b + rotation": lambda: ST.orders(top150 & brk, rank_mom, ST.ATR_EXIT, gate=gate50, score=atip, **common),
    }
    retest = lambda: ST.retest_orders(p, gate50)
    atr_fill = lambda x: ST.orders(fill, rank_atip, x, kind="atip", gate=gate50, score=atip)
    B["2d Rank-fill + ATR exits + rotation"] = lambda: atr_fill(ST.ATR_EXIT)
    B["2e Rank-fill + ATR exits, no breadth gate"] = lambda: ST.orders(fill, rank_atip, ST.ATR_EXIT, kind="atip", score=atip)
    B["8 Retest first, then rank-fill ATR"] = lambda: ST.merge(retest(), atr_fill(ST.ATR_EXIT))
    B["8b Retest first, then rank-fill ATR + half"] = lambda: ST.merge(retest(), atr_fill(ST.ATR_PARTIAL))
    rot = {"rotation": {"min_days": 5, "margin": 5.0}, "scores": atip.to_numpy(float)}
    kw = {"7c Hybrid: 7b + rotation": rot, "2d Rank-fill + ATR exits + rotation": rot}
    return {k: (f, kw.get(k, {})) for k, f in B.items() if only is None or k in only}


def windows(dates, first=FIRST_DAY) -> dict:
    a = next(i for i, d in enumerate(dates) if d >= first)
    n = len(dates)
    split = a + int((n - a) * (1 - OOS_FRACTION))
    return {"IS": (a, split), "OOS": (split, n)}


def run(p, ind, pit, swings: pd.DataFrame, *, only=None, win: dict | None = None, slippage_bps=sim.SLIPPAGE_BPS,
        keep: dict | None = None) -> pd.DataFrame:
    P, I = arrays(p, ind)
    dates, syms = list(p["close"].index), list(p["close"].columns)
    win = win or windows(dates)
    rows = []
    for name, (make, kw) in books(p, ind, pit, only=only).items():
        ob = make()
        for w, (a, b) in win.items():
            r = sim.simulate(P, I, ob, a, b, slippage_bps=slippage_bps, **kw)
            m = sim.metrics(r, dates, swings, syms)
            rows.append({"strategy": name, "window": w, "from": dates[a], "to": dates[b - 1], **m})
            if keep is not None:
                keep[(name, w)] = r
    return pd.DataFrame(rows)


def benchmark(nifty: pd.Series, win: dict) -> dict:
    out = {}
    for w, (a, b) in win.items():
        s = nifty.iloc[a:b].dropna()
        if len(s) < 50:
            continue
        years = len(s) / 248
        out[w] = {"cagr_pct": round(((s.iloc[-1] / s.iloc[0]) ** (1 / years) - 1) * 100, 2),
                  "max_dd_pct": round(float((s / s.cummax() - 1).min() * 100), 2)}
    return out
