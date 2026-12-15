"""
Phase 2 (15 Dec 2026): where ATIP lost each capturable swing.

For every swing the stages are tried in this order and the first that applies is recorded (the funnel):

  a  no score / indicator for the stock in the entry window (not in the scored universe, warm-up, missing bars)
  b1 CRI at or over 75 on every entry-window day            (orders/autopick._fill_rows, SELL_CRI_DANGER)
  b2 ATIP under 50, signal WAIT / SELL, on every day        (scores/engine.determine_signal, HOLD_ATIP_FLOOR)
  b3 price or turnover under rank-fill's floor              (orders/autopick.FILL_MIN_PRICE / FILL_MIN_TURNOVER)
  b4 the breadth gate closed on every entry-window day      (orders/arms.GATE50, scores/breadth.gate_state)
  c  eligible but never ranked in the top N by ATIP score
  d  ranked top N, every slot busy                          (orders/autopick._waiting_on)
  e0 ranked top N with a free slot, no fill: the entry rule (gap over +0.5 % never dipped, +3 % or -1.5 %) or a
     higher-ranked pick took the slot                       (orders/autopick.entry_limit, GAP_PCT)
  e  bought, but after half the move was done
  f  bought in time, sold before the peak with under 40 % of the move        (orders/arms.ARMS exits)
  g  held past the peak and gave back most of it
  ok captured: 40 % of the move or more
  h  a DOWN swing (ATIP's sessions only buy)

The entry window is the day before the swing's low up to its middle day: a signal there could still have bought the
larger part. A swing is known only afterwards, so this says where ATIP stopped, not that a looser rule would have paid.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from backtest.costs import cost_model

STAGES = {"a": "a. No score / indicators (universe or data)", "b1": "b. Filtered: CRI risk >= 75",
          "b2": "b. Filtered: ATIP score < 50 (WAIT)", "b3": "b. Filtered: price / liquidity floor",
          "b4": "b. Filtered: breadth gate closed", "c": "c. Scored but ranked below the top N",
          "d": "d. Top N but no free slot", "e0": "e. Top N, free slot, order not filled / passed over",
          "e": "e. Entered too late", "f": "f. Exited too early", "g": "g. Held too long, gave the gain back",
          "ok": "Captured (40 % of the move or more)", "h": "h. Down swing (long only)"}
ORDER = list(STAGES)
CAPTURE = 0.40
SLOT = 25_000.0
COMPONENTS = ("vpi", "mri", "rri", "zpi", "cri")


def mechanical(p: dict, ind: dict, swings: pd.DataFrame, slot: float = SLOT, confirm: float = 1.0,
               trail: float = 2.0, slippage_bps: float = 5.0) -> pd.Series:
    """What a rule without hindsight could have taken of each swing, in Rs net of charges on one slot: buy the open
    after the first close that is `confirm` x ATR off the low (high, for a down swing), sell on a `trail` x ATR
    trailing stop or after the swing's end + 5 sessions."""
    costs, slip = cost_model("nse_delivery"), slippage_bps / 1e4
    O, H, L, C = (p[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    A = ind["atr"].to_numpy(float)
    col = {s: j for j, s in enumerate(p["close"].columns)}
    out = np.zeros(len(swings))
    for n, r in enumerate(swings.itertuples()):
        j, side = col[r.symbol], 1 if r.side == "UP" else -1
        atr = A[r.start_i, j]
        sig = next((t for t in range(r.start_i + 1, r.end_i + 1)
                    if (C[t, j] - r.start_price) * side >= confirm * atr), None)
        if sig is None or sig + 1 >= len(O) or not np.isfinite(O[sig + 1, j]):
            continue
        entry = O[sig + 1, j] * (1 + slip * side)
        stop = entry - side * trail * atr
        ext, exit_px = entry, None
        last = min(len(O) - 1, r.end_i + 5)
        for t in range(sig + 1, last + 1):
            if not np.isfinite(C[t, j]):
                continue
            if side == 1 and L[t, j] <= stop:
                exit_px = min(O[t, j], stop) if t > sig + 1 else stop
                break
            if side == -1 and H[t, j] >= stop:
                exit_px = max(O[t, j], stop) if t > sig + 1 else stop
                break
            ext = max(ext, H[t, j]) if side == 1 else min(ext, L[t, j])
            stop = max(stop, ext - trail * atr) if side == 1 else min(stop, ext + trail * atr)
        if exit_px is None:
            exit_px = C[last, j]
        if not np.isfinite(exit_px):
            continue
        q = int(slot // entry)
        fees = costs.total("BUY", q * entry) + costs.total("SELL", q * exit_px)
        out[n] = q * (exit_px * (1 - slip * side) - entry) * side - fees
    return pd.Series(out, index=swings.index)


def trace(p: dict, ind: dict, scores: dict, swings: pd.DataFrame, trades: pd.DataFrame, *, top_n: int = 10,
          no_free_slot: pd.Series | None = None, gate: bool = True, slot: float = SLOT) -> pd.DataFrame:
    """swings + stage, best rank, weakest score, and the trade if one was made. trades: sym (column index), entry_i,
    exit_i, gross_pct, why -- from the simulator or the session ledger."""
    atip, cri = scores["atip"], scores["cri"]
    ok = (ind["turnover20"] >= 2e7) & (p["close"] >= 20)
    elig = ok & (atip >= 50) & (cri < 75)
    rank = (atip - cri / 1000).where(elig).rank(axis=1, ascending=False)
    g50 = (ind["breadth50"] >= 50).to_numpy()
    R, AT, CR, OK = rank.to_numpy(float), atip.to_numpy(float), cri.to_numpy(float), ok.to_numpy(bool)
    pct = {k: scores[k].rank(axis=1, pct=True).to_numpy(float) for k in COMPONENTS if k in scores}
    col = {s: j for j, s in enumerate(p["close"].columns)}
    H = p["high"].to_numpy(float)
    blocked = None if no_free_slot is None else no_free_slot.reindex(range(len(R))).fillna(False).to_numpy(bool)
    by_sym = {k: g for k, g in trades.groupby("sym")} if len(trades) else {}
    rows = []
    for r in swings.itertuples():
        j = col[r.symbol]
        mid = r.start_i + max(2, (r.end_i - r.start_i) // 2)
        win = np.arange(max(0, r.start_i - 1), min(mid + 1, len(R)))
        row = {"stage": None, "best_rank": None, "weakest": None, "exit_why": None, "captured_pct": 0.0}
        t = by_sym.get(j)
        hit = None if t is None else t[(t["entry_i"] <= r.end_i) & (t["exit_i"] > r.start_i)]
        have = win[np.isfinite(AT[win, j])]
        if len(have):
            rk = R[have, j]
            if np.isfinite(rk).any():
                b = have[np.nanargmin(rk)]
                row["best_rank"] = int(np.nanmin(rk))
            else:
                b = have[0]
            vals = {k: (1 - v[b, j] if k == "cri" else v[b, j]) for k, v in pct.items() if np.isfinite(v[b, j])}
            if vals:
                row["weakest"] = min(vals, key=vals.get).upper()
        if r.side != "UP":
            row["stage"] = "h"
        elif hit is not None and len(hit):
            best = hit.loc[hit["gross_pct"].idxmax()]
            share = best["gross_pct"] / r.move_pct
            row.update(exit_why=str(best["why"]), captured_pct=round(float(share) * 100, 1))
            e = int(best["entry_i"])
            done = (np.nanmax(H[r.start_i:e, j]) / r.start_price - 1) * 100 / r.move_pct if e > r.start_i else 0.0
            if share >= CAPTURE:
                row["stage"] = "ok"
            elif done >= 0.5:
                row["stage"] = "e"
            elif best["exit_i"] <= r.end_i:
                row["stage"] = "f"
            else:
                row["stage"] = "g"
        elif not len(have):
            row["stage"] = "a"
        elif (CR[have, j] >= 75).all():
            row["stage"] = "b1"
        elif not OK[have, j].any():
            row["stage"] = "b3"
        elif not np.isfinite(R[have, j]).any():
            row["stage"] = "b2" if (AT[have, j] < 50).any() else "b1"
        else:
            open_days = have[g50[have] & np.isfinite(R[have, j])] if gate else have[np.isfinite(R[have, j])]
            if not len(open_days):
                row["stage"] = "b4"
            else:
                top = open_days[R[open_days, j] <= top_n]
                if not len(top):
                    row["stage"] = "c"
                elif blocked is not None and blocked[np.minimum(top + 1, len(blocked) - 1)].all():
                    row["stage"] = "d"
                else:
                    row["stage"] = "e0"
        rows.append(row)
    out = pd.concat([swings.reset_index(drop=True), pd.DataFrame(rows)], axis=1)
    out["swing_rs"] = (out["move_pct"].abs() / 100 * slot).round(0)
    out["mech_rs"] = mechanical(p, ind, out, slot).round(0)
    out.loc[out["stage"] == "ok", "swing_rs"] = (out["swing_rs"] * (1 - out["captured_pct"].clip(0, 100) / 100)).round(0)
    return out


def table(traced: pd.DataFrame) -> pd.DataFrame:
    """The funnel: per stage the swings, their share of the UP swings (of the DOWN swings for h), the move they held
    and what a no-hindsight rule could have made of them."""
    up = max(int((traced["side"] == "UP").sum()), 1)
    down = max(int((traced["side"] == "DOWN").sum()), 1)
    rows = []
    for k in ORDER:
        g = traced[traced["stage"] == k]
        rows.append({"stage": STAGES[k], "swings": len(g), "share_pct": round(len(g) / (down if k == "h" else up) * 100, 1),
                     "median_move_pct": round(float(g["move_pct"].median()), 1) if len(g) else 0.0,
                     "move_left_rs": float(g["swing_rs"].sum()), "mechanical_rs": float(g["mech_rs"].sum()),
                     "mechanical_avg_rs": round(float(g["mech_rs"].mean()), 0) if len(g) else 0.0})
    return pd.DataFrame(rows)
