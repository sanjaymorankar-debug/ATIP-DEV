"""
Phase 1 (15 Dec 2026): what the PAPER sessions actually did, and what a daily-bar backtest predicts for the same trades.

Read-only over session_trades / session_events / session_settings / prices_daily. Charges are the ones the paper book
booked (session_trades.charges); their split into STT, exchange, SEBI, stamp, GST and DP comes from the same cost
model (backtest/costs.py nse_delivery). Slippage is inside every paper fill price; the figure here is the configured
basis points on both legs.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from backtest.costs import cost_model
from research.swing_capture.data import _read
from utils.trading_calendar import is_trading_day

ARMS_FROM = "2026-11-16T00:52"            # before this every session ran the session-column rules (orders/arms.py)


def closed_trades(conn) -> pd.DataFrame:
    t = _read(conn, "SELECT * FROM session_trades")
    for c in ("qty", "buy_price", "sell_price", "charges", "gross_pnl", "net_pnl"):
        t[c] = pd.to_numeric(t[c], errors="coerce")
    return t


def arm_history(conn) -> dict:
    """{session: [(from_ts, arm or None)]} from the ARM session events, oldest first."""
    out: dict = {}
    for r in conn.execute("SELECT session_id, at, detail FROM session_events WHERE event = 'ARM' ORDER BY at").fetchall():
        try:
            out.setdefault(r[0], []).append((str(r[1]), json.loads(r[2]).get("to")))
        except (TypeError, ValueError):
            pass
    return out


def arm_at(history: dict, sid: str, ts: str) -> dict | None:
    arm = None
    for at, a in history.get(sid, []):
        if at <= ts:
            arm = a
    return arm


def _sessions_between(a: str, b: str) -> int:
    days = pd.date_range(a[:10], b[:10], freq="D")
    return max(0, sum(1 for d in days if is_trading_day(d.date())) - 1)


def enrich(trades: pd.DataFrame, p: dict, history: dict) -> pd.DataFrame:
    """Per closed trade: arm, holding sessions, the best and worst price of the stock while held, the share of that
    favourable move kept, and the cost split."""
    dates, costs = list(p["close"].index), cost_model("nse_delivery")
    rows = []
    for r in trades[trades["status"] == "CLOSED"].itertuples():
        a, b = str(r.opened_at_ist)[:10], str(r.closed_at_ist)[:10]
        arm = arm_at(history, r.session_id, str(r.opened_at_ist))
        win = [d for d in dates if a <= d <= b]
        hi = float(p["high"].loc[win, r.symbol].max()) if win and r.symbol in p["high"] else np.nan
        lo = float(p["low"].loc[win, r.symbol].min()) if win and r.symbol in p["low"] else np.nan
        mfe = max(hi, r.sell_price) / r.buy_price - 1 if np.isfinite(hi) else np.nan
        real = r.sell_price / r.buy_price - 1
        buy, sell = costs.charges("BUY", r.qty * r.buy_price), costs.charges("SELL", r.qty * r.sell_price)
        row = {"session": r.session_id, "symbol": r.symbol, "opened": str(r.opened_at_ist)[:19],
               "closed": str(r.closed_at_ist)[:19], "qty": int(r.qty), "buy": r.buy_price, "sell": r.sell_price,
               "net": r.net_pnl, "gross": r.gross_pnl, "charges": r.charges,
               "ret_pct": r.net_pnl / (r.qty * r.buy_price) * 100,
               "entry": (arm or {}).get("entry") or "rank_fill", "arm": (arm or {}).get("label") or "pre-arm rules",
               "days": _sessions_between(str(r.opened_at_ist), str(r.closed_at_ist)),
               "mfe_pct": mfe * 100 if mfe == mfe else None, "mae_pct": (lo / r.buy_price - 1) * 100 if np.isfinite(lo) else None,
               "kept_pct": real / mfe * 100 if mfe and mfe > 0.001 else None}
        for k in ("brokerage", "stt", "exchange", "sebi", "stamp", "gst", "dp"):
            row[k] = sum(float(x.get(k, 0) or 0) for x in (buy, sell))
        rows.append(row)
    return pd.DataFrame(rows)


def stats(x: pd.DataFrame, slippage_bps: float = 5.0) -> dict:
    if not len(x):
        return {"trades": 0}
    x = x.sort_values("closed")
    w, lost = x[x["net"] > 0], x[x["net"] <= 0]
    eq = x["net"].cumsum()
    return {"trades": len(x), "win_rate_pct": round(len(w) / len(x) * 100, 1),
            "avg_win": round(float(w["net"].mean()), 0) if len(w) else 0.0,
            "avg_loss": round(float(lost["net"].mean()), 0) if len(lost) else 0.0,
            "payoff": round(float(w["net"].mean() / -lost["net"].mean()), 2) if len(w) and len(lost) else None,
            "expectancy_rs": round(float(x["net"].mean()), 1), "expectancy_pct": round(float(x["ret_pct"].mean()), 3),
            "profit_factor": round(float(w["net"].sum() / -lost["net"].sum()), 2) if lost["net"].sum() else None,
            "gross_pnl": round(float(x["gross"].sum()), 2), "charges": round(float(x["charges"].sum()), 2),
            "slippage_est": round(float((x["qty"] * (x["buy"] + x["sell"])).sum()) * slippage_bps / 1e4, 0),
            "net_pnl": round(float(x["net"].sum()), 2),
            "max_drawdown_rs": round(float((eq - eq.cummax().clip(lower=0)).min()), 0),
            "avg_days": round(float(x["days"].mean()), 1),
            "kept_of_move_pct_median": round(float(w["kept_pct"].median()), 0) if len(w) and w["kept_pct"].notna().any() else None,
            "mfe_pct_median": round(float(x["mfe_pct"].median()), 2)}


def utilisation(trades: pd.DataFrame, created: dict, dates: list, since: str = "2026-10-29") -> pd.DataFrame:
    """Per session, the share of trading days (from its creation) on which it held a stock. trades: every occurrence,
    open ones included."""
    rows = []
    for sid, born in sorted(created.items(), key=lambda kv: int(kv[0][1:])):
        days = [d for d in dates if d >= max(since, str(born)[:10])]
        held = set()
        for r in trades[trades["session_id"] == sid].itertuples():
            a = str(r.opened_at_ist)[:10]
            b = str(r.closed_at_ist)[:10] if r.status == "CLOSED" else dates[-1]
            held |= {d for d in days if a <= d <= b}
        rows.append({"session": sid, "days": len(days), "invested_days": len(held),
                     "idle_pct": round((1 - len(held) / len(days)) * 100, 1) if days else None})
    return pd.DataFrame(rows)


def replay(x: pd.DataFrame, p: dict, ind: dict, history: dict) -> pd.DataFrame:
    """Each closed trade run again on daily bars: same stock, same entry day and price, the exit rule in force when it
    was bought (research/swing_capture/sim.py's order of events). The difference from the paper result is what
    intraday prices, fill timing and hand-made changes did."""
    from research.swing_capture.sim import Exit, atr_spec
    costs, dates = cost_model("nse_delivery"), list(p["close"].index)
    rows = []
    for r in x.itertuples():
        arm = arm_at(history, r.session, r.opened.replace(" ", "T"))
        a = r.opened[:10]
        if r.symbol not in p["close"] or a not in dates:
            continue
        i0 = dates.index(a)
        atr_i = ind["atr"][r.symbol].iloc[i0 - 1] if i0 else np.nan
        atrp = float(atr_i / p["close"][r.symbol].iloc[i0 - 1] * 100) if i0 and atr_i == atr_i else 3.0
        ex = _exit_of(arm, r.session, Exit)
        stop_pct = atr_spec(ex.stop_atr, atrp) if ex.stop_atr else ex.stop_pct
        entry, stop, high, px, why, k = r.buy, r.buy * (1 - stop_pct / 100), r.buy, None, None, i0
        for k in range(i0, len(dates)):
            o, h, l, c = (float(p[f][r.symbol].iloc[k]) for f in ("open", "high", "low", "close"))
            if not np.isfinite(c):
                continue
            first = k == i0
            if not first and o <= stop:
                px, why = o, "stop"
                break
            if l <= stop and not (first and r.opened[11:16] >= "14:00"):
                px, why = stop, "stop"
                break
            if ex.target_pct and not first and h >= entry * (1 + ex.target_pct / 100):
                px, why = max(o, entry * (1 + ex.target_pct / 100)), "target"
                break
            high = max(high, h if not first else max(c, entry))
            after = atr_spec(ex.trail_after_atr, atrp) if ex.trail_after_atr else ex.trail_after_pct
            if after is not None and high >= entry * (1 + after / 100):
                by = atr_spec(ex.trail_atr, atrp) if ex.trail_atr else ex.trail_pct
                stop = max(stop, high * (1 - by / 100))
            held = k - i0
            if ex.max_days and held >= ex.max_days:
                px, why = c, "time"
                break
            if ex.hold_days and held >= ex.hold_days and c >= entry * (1 + ex.hold_gain / 100):
                px, why = c, "hold_sale"
                break
        status = "open" if px is None else why
        px = float(p["close"][r.symbol].iloc[-1]) if px is None else px
        px *= 1 - 0.0005
        net = (px - entry) * r.qty - costs.total("BUY", r.qty * entry) - costs.total("SELL", r.qty * px)
        rows.append({"session": r.session, "symbol": r.symbol, "opened": a, "paper_closed": r.closed[:10],
                     "backtest_closed": dates[k], "paper_net": r.net, "backtest_net": round(net, 2),
                     "difference": round(r.net - net, 2), "backtest_exit": status})
    return pd.DataFrame(rows)


def _exit_of(arm: dict | None, sid: str, Exit):
    if not arm:                                   # the rules of 29 Oct - 15 Nov (orders/sessions.py columns)
        return Exit(stop_pct=2.0, trail_after_pct=4.0 if sid == "S1" else 3.0, trail_pct=1.0, hold_days=15,
                    hold_gain=4.0 if sid == "S1" else 3.0)
    stop, trail = arm.get("stop") or {}, arm.get("trail") or {}
    after, by = trail.get("after") or {}, trail.get("by") or {}
    spec = lambda s: (float(s["mult"]), float(s.get("min") or 0), float(s.get("max") or 100))
    return Exit(stop_pct=float(stop.get("value") or stop.get("min") or 5), stop_atr=spec(stop) if stop.get("type") == "atr" else None,
                target_pct=float(arm["target_pct"]) if arm.get("target_pct") and not trail else None,
                trail_after_pct=float(after["value"]) if after.get("type") == "pct" else None,
                trail_after_atr=spec(after) if after.get("type") == "atr" else None,
                trail_pct=float(by["value"]) if by.get("type") == "pct" else None,
                trail_atr=spec(by) if by.get("type") == "atr" else None,
                max_days=arm.get("max_days"), hold_days=arm.get("hold_days") if trail else None,
                hold_gain=float(after.get("value") or after.get("min") or 4.0))
