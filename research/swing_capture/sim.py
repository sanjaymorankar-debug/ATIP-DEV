"""
Daily-bar, fixed-slot portfolio simulator for the strategy comparison (Phase 4, 15 Dec 2026).

Ten slots, each with its own cash (ATIP's session pools), each buying with its whole cash. An order is made from the
close of day t and can only fill from day t+1. On one daily bar the order of events is pessimistic: a gap through the
stop fills at the open, then the stop, then a partial and the target; the trailing stop moves on the day's high and
applies from the NEXT day; on the entry day a low at or under the stop sells. Charges are backtest/costs.py
nse_delivery (as the paper book) plus slippage on both legs.

Entry kinds
  atip    ATIP's auto-pick: LIMIT at min(open, signal close) x 1.005, skipped when the open is 3 % over or 1.5 % under
          the signal close (orders/autopick.py)
  open    buy the next open, skipped when it gaps more than max_gap % over the signal close
  gtt     a resting buy at `price`, valid `valid` sessions (the Kite retest arms)
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from backtest.costs import cost_model

SLOTS, SLOT_CASH, SLIPPAGE_BPS = 10, 25_000.0, 5.0


@dataclass(frozen=True)
class Exit:
    stop_pct: float = 5.0
    stop_atr: tuple | None = None        # (mult, min %, max %) replaces stop_pct
    target_pct: float | None = None
    trail_after_atr: tuple | None = None   # (mult, min %, max %): the trail starts this far above the fill
    trail_atr: tuple | None = None         # (mult, min %, max %): and then runs this % under the high
    trail_after_pct: float | None = None
    trail_pct: float | None = None
    max_days: int | None = None
    hold_days: int | None = None         # after N days a price >= +hold_gain % sells (ATIP's 15-day sale)
    hold_gain: float = 4.0
    partial_atr: tuple | None = None     # (mult, min %, max %): sell half that far above the fill
    partial_breakeven: bool = False      # then lift the stop to the fill (live does not: the stop stays)
    exit_over_sma5: bool = False         # mean reversion: sell the open after a close above the 5-day average


@dataclass
class Order:
    sym: int
    day: int                              # the signal day (index)
    rank: float                           # lower first
    kind: str = "atip"
    price: float | None = None
    valid: int = 1
    max_gap: float = 3.0
    exit: Exit = field(default_factory=Exit)
    score: float | None = None


@dataclass
class Position:
    sym: int
    entry_i: int
    qty: int
    entry: float
    stop: float
    atrp: float                          # ATR14 as % of the signal day's close, as orders/arms.atr_pct reads it
    exit: Exit
    buy_cost: float
    high: float = 0.0
    realised: float = 0.0
    qty0: int = 0
    partial_done: bool = False
    trail_on: bool = False
    sell_next_open: str | None = None
    score: float | None = None


def atr_spec(spec: tuple, atrp: float) -> float:
    """orders/arms.resolve for an ATR spec: mult x ATR%, clamped."""
    m, lo, hi = spec
    return min(max(m * atrp, lo), hi)


def simulate(P: dict, ind: dict, orders_by_day: dict, start: int, end: int, *, slots: int = SLOTS,
             cash: float = SLOT_CASH, rotation: dict | None = None, scores: np.ndarray | None = None,
             slippage_bps: float = SLIPPAGE_BPS) -> dict:
    """P: numpy open/high/low/close [days x symbols]; ind: numpy atr, sma5. orders_by_day[t]: orders made at the close
    of day t, best first. Returns {"trades": DataFrame, "equity": Series(index=day), "invested": Series}."""
    O, H, L, C = P["open"], P["high"], P["low"], P["close"]
    atr, sma5 = ind["atr"], ind["sma5"]
    costs = cost_model("nse_delivery")
    slip = slippage_bps / 10_000
    money = [cash] * slots
    pos: list = [None] * slots
    pend: list = [None] * slots          # (Order, placed_on)
    trades, equity, invested, busy, blocked = [], [], [], [], []
    last_close = np.where(np.isfinite(C[start]), C[start], 0.0)

    def sell(k, px, i, why, qty=None):
        p = pos[k]
        q = p.qty if qty is None else qty
        px = px * (1 - slip)
        value = q * px
        fee = costs.total("SELL", value)
        money[k] += value - fee
        share = q / p.qty0
        net = (px - p.entry) * q - fee - p.buy_cost * share
        p.realised += net
        p.qty -= q
        if p.qty == 0:
            trades.append({"slot": k, "sym": p.sym, "entry_i": p.entry_i, "exit_i": i, "entry": p.entry,
                           "exit": px, "qty": p.qty0, "net": p.realised,
                           "ret_pct": p.realised / (p.entry * p.qty0) * 100,
                           "gross_pct": (px / p.entry - 1) * 100, "why": why, "days": i - p.entry_i})
            pos[k] = None

    def buy(k, o: Order, px, i):
        px = px * (1 + slip)
        q = int(money[k] // px)
        while q > 0 and q * px + costs.total("BUY", q * px) > money[k]:
            q -= 1
        a = atr[o.day, o.sym] / C[o.day, o.sym] * 100
        if q < 1 or not np.isfinite(a):
            return False
        fee = costs.total("BUY", q * px)
        money[k] -= q * px + fee
        pct = atr_spec(o.exit.stop_atr, a) if o.exit.stop_atr else o.exit.stop_pct
        pos[k] = Position(o.sym, i, q, px, px * (1 - pct / 100), a, o.exit, fee, high=px, qty0=q, score=o.score)
        return True

    def manage(k, i, entry_day=False):
        p = pos[k]
        o, h, l, c = O[i, p.sym], H[i, p.sym], L[i, p.sym], C[i, p.sym]
        if not np.isfinite(c):
            return
        x = p.exit
        if not entry_day:
            if p.sell_next_open:
                return sell(k, o, i, p.sell_next_open)
            if o <= p.stop:
                return sell(k, o, i, "trail" if p.trail_on else "stop")
        if l <= p.stop:
            return sell(k, p.stop, i, "trail" if p.trail_on else "stop")
        if x.partial_atr and not p.partial_done and p.qty >= 2 and not entry_day:
            level = p.entry * (1 + atr_spec(x.partial_atr, p.atrp) / 100)
            if h >= level:
                sell(k, max(o, level), i, "partial", qty=p.qty // 2)
                p.partial_done = True
                if x.partial_breakeven:
                    p.stop = max(p.stop, p.entry)
        tgt = p.entry * (1 + x.target_pct / 100) if x.target_pct else None
        if tgt and h >= tgt and not entry_day:
            return sell(k, max(o, tgt), i, "target")
        p.high = max(p.high, h if not entry_day else max(c, p.entry))
        after = atr_spec(x.trail_after_atr, p.atrp) if x.trail_after_atr else x.trail_after_pct
        if after is not None and p.high >= p.entry * (1 + after / 100):
            by = atr_spec(x.trail_atr, p.atrp) if x.trail_atr else x.trail_pct
            level = p.high * (1 - by / 100)
            if level > p.stop:
                p.stop, p.trail_on = level, True
        held = i - p.entry_i
        if x.max_days and held >= x.max_days:
            return sell(k, c, i, "time")
        if x.hold_days and held >= x.hold_days and c >= p.entry * (1 + x.hold_gain / 100):
            return sell(k, c, i, "hold_sale")
        if x.exit_over_sma5 and c > sma5[i, p.sym]:
            p.sell_next_open = "mean_exit"

    for i in range(start, end):
        freed_today = set()
        for k in range(slots):
            if pos[k] is not None:
                manage(k, i)
                if pos[k] is None:
                    freed_today.add(k)
        # resting orders
        for k in range(slots):
            if pend[k] is None:
                continue
            o, placed = pend[k]
            opn, low, ref = O[i, o.sym], L[i, o.sym], C[o.day, o.sym]
            fill = None
            if np.isfinite(opn):
                if o.kind == "open":
                    if opn <= ref * (1 + o.max_gap / 100):
                        fill = opn
                elif o.kind == "atip":
                    if ref * 0.985 <= opn <= ref * 1.03:
                        lim = min(opn, ref) * 1.005
                        fill = opn if opn <= lim else (lim if low <= lim else None)
                elif low <= o.price:
                    fill = min(opn, o.price)
            if fill is not None and buy(k, o, fill, i):
                pend[k] = None
                manage(k, i, entry_day=True)
            elif o.kind != "gtt" or i - placed + 1 >= o.valid:
                pend[k] = None
        # new orders from yesterday's close
        todays = orders_by_day.get(i - 1, ())
        blocked.append(all(pos[k] is not None or pend[k] is not None or k in freed_today for k in range(slots)))
        if todays:
            held = {p.sym for p in pos if p} | {pe[0].sym for pe in pend if pe}
            free = [k for k in range(slots) if pos[k] is None and pend[k] is None and k not in freed_today]
            for o in todays:
                if o.sym in held:
                    continue
                if not free:
                    if not rotation or scores is None or o.score is None:
                        break
                    weak = None
                    for k in range(slots):
                        p = pos[k]
                        if p is None or i - p.entry_i < rotation["min_days"] or C[i - 1, p.sym] >= p.entry:
                            continue
                        sc = scores[i - 1, p.sym]
                        if np.isfinite(sc) and (weak is None or sc < weak[1]):
                            weak = (k, sc)
                    if not weak or o.score - weak[1] < rotation["margin"] or not np.isfinite(O[i, pos[weak[0]].sym]):
                        break
                    sell(weak[0], O[i, pos[weak[0]].sym], i, "rotated")
                    free = [weak[0]]
                k = free.pop(0)
                held.add(o.sym)
                pend[k] = (o, i)
                opn, low, ref = O[i, o.sym], L[i, o.sym], C[o.day, o.sym]
                fill = None
                if np.isfinite(opn):
                    if o.kind == "open":
                        fill = opn if opn <= ref * (1 + o.max_gap / 100) else None
                    elif o.kind == "atip":
                        if ref * 0.985 <= opn <= ref * 1.03:
                            lim = min(opn, ref) * 1.005
                            fill = opn if opn <= lim else (lim if low <= lim else None)
                    elif low <= o.price:
                        fill = min(opn, o.price)
                if fill is not None and buy(k, o, fill, i):
                    pend[k] = None
                    manage(k, i, entry_day=True)
                elif o.kind != "gtt" or o.valid <= 1:
                    pend[k] = None
                    if fill is None:
                        free.append(k)          # an unfilled day order frees the slot for the next pick (30 s monitor)
        ok = np.isfinite(C[i])
        last_close = np.where(ok, C[i], last_close)
        value = sum(money) + sum(p.qty * last_close[p.sym] for p in pos if p)
        equity.append(value)
        busy.append(sum(1 for k in range(slots) if pos[k] is not None or pend[k] is not None))
        invested.append(sum(p.qty * last_close[p.sym] for p in pos if p) / value if value else 0.0)

    for k in range(slots):                # close what is open at the last close, so the trade table is complete
        if pos[k] is not None:
            sell(k, last_close[pos[k].sym], end - 1, "end")
    idx = range(start, end)
    return {"trades": pd.DataFrame(trades), "equity": pd.Series(equity, index=idx),
            "invested": pd.Series(invested, index=idx), "busy": pd.Series(busy, index=idx),
            "no_free_slot": pd.Series(blocked, index=idx), "start_capital": cash * slots}


def metrics(r: dict, dates: list, swings: pd.DataFrame | None = None, symbols: list | None = None) -> dict:
    t, eq = r["trades"], r["equity"]
    cap = r["start_capital"]
    years = max(len(eq) / 248.0, 1e-9)
    final = float(eq.iloc[-1]) if len(eq) else cap
    ret = eq.pct_change().dropna()
    dd = (eq / eq.cummax().clip(lower=cap) - 1).min() * 100 if len(eq) else 0.0
    down = ret[ret < 0].std()
    out = {"trades": len(t), "net_pnl": round(final - cap, 0), "cagr_pct": round(((final / cap) ** (1 / years) - 1) * 100, 2),
           "max_dd_pct": round(float(dd), 2),
           "sharpe": round(float(ret.mean() / ret.std() * np.sqrt(248)), 2) if ret.std() > 0 else 0.0,
           "sortino": round(float(ret.mean() / down * np.sqrt(248)), 2) if down and down > 0 else 0.0,
           "utilisation_pct": round(float(r["invested"].mean()) * 100, 1),
           "trades_per_month": round(len(t) / (years * 12), 1)}
    if len(t):
        w, lost = t[t["net"] > 0], t[t["net"] <= 0]
        out.update(win_rate_pct=round(len(w) / len(t) * 100, 1), avg_win=round(float(w["net"].mean() or 0), 0) if len(w) else 0,
                   avg_loss=round(float(lost["net"].mean()), 0) if len(lost) else 0,
                   payoff=round(float(w["net"].mean() / -lost["net"].mean()), 2) if len(w) and len(lost) else None,
                   expectancy_pct=round(float(t["ret_pct"].mean()), 3), expectancy_rs=round(float(t["net"].mean()), 1),
                   profit_factor=round(float(w["net"].sum() / -lost["net"].sum()), 2) if len(lost) and lost["net"].sum() else None,
                   avg_days=round(float(t["days"].mean()), 1))
    if swings is not None and symbols is not None and len(swings):
        lo, hi = dates[eq.index[0]], dates[eq.index[-1]]
        s = swings[(swings["side"] == "UP") & (swings["start"] >= lo) & (swings["end"] <= hi)]
        touched = caught = 0
        by_sym = {k: g for k, g in t.groupby("sym")} if len(t) else {}
        col = {s_: i for i, s_ in enumerate(symbols)}
        for row in s.itertuples():
            g = by_sym.get(col[row.symbol])
            if g is None:
                continue
            m = g[(g["entry_i"] <= row.end_i) & (g["exit_i"] > row.start_i)]
            if len(m):
                touched += 1
                if m["gross_pct"].max() >= 0.4 * row.move_pct:
                    caught += 1
        out.update(swings=len(s), swings_traded_pct=round(touched / max(len(s), 1) * 100, 2),
                   swings_captured_pct=round(caught / max(len(s), 1) * 100, 2))
    return out
