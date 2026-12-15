"""
Slot rotation, ADVICE ONLY (15 Dec 2026): which open PAPER position a clearly stronger BUY candidate would replace.

Nothing is sold by this module. The 15 Dec study tested replacing the weakest open position (held 5+ sessions, under
water, candidate ATIP score 5+ higher): in-sample 0.78 % -> 0.71 % a trade, out-of-sample 0.17 % -> 0.21 %. That is
noise, so no automatic selling was built; the owner can act on a suggestion by hand.

    atip_data/config.json   "rotation_advice": {"min_days": 5, "margin": 5}
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

CONFIG_PATH = Path("atip_data") / "config.json"
DEFAULTS = {"min_days": 5, "margin": 5.0}


def settings() -> dict:
    out = dict(DEFAULTS)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("rotation_advice")
    except Exception:                                   # noqa: BLE001
        raw = None
    if isinstance(raw, dict):
        out.update(raw)
    return out


def suggest(positions: list, candidates: list, min_days: float, margin: float) -> list:
    """Pure. positions: [{session, symbol, score, days, pnl_pct}]; candidates: [{symbol, score}] best first. The
    weakest eligible position is paired with the strongest candidate, then the next, while the margin holds."""
    held = {p["symbol"] for p in positions}
    free = [c for c in candidates if c["symbol"] not in held and c.get("score") is not None]
    weak = sorted((p for p in positions if p.get("score") is not None and (p.get("days") or 0) >= min_days
                   and (p.get("pnl_pct") or 0) < 0), key=lambda p: p["score"])
    out = []
    for p, c in zip(weak, free):
        if c["score"] - p["score"] < margin:
            break
        out.append({"session": p["session"], "out": p["symbol"], "out_score": p["score"], "out_days": p["days"],
                    "out_pnl_pct": p["pnl_pct"], "in": c["symbol"], "in_score": c["score"]})
    return out


def advice(conn, today: date | None = None) -> dict:
    """The suggestion for the sessions as they stand."""
    from orders import autopick, sessions
    from utils.trading_calendar import is_trading_day
    from datetime import timedelta
    today = today or date.today()
    cfg = settings()
    cands = autopick.candidates(conn, today)
    scores = {}
    if cands.get("date"):
        for r in conn.execute("SELECT symbol, atip_score FROM ai_scores WHERE date = ?", (cands["date"],)).fetchall():
            scores[r[0]] = r[1]
    positions = []
    for s in sessions.list_sessions(conn)["sessions"]:
        for h in (s.get("pool") or {}).get("open") or []:
            entry, mark = h.get("entry"), h.get("mark")
            opened, days = str(h.get("since") or "")[:10], None
            if opened:
                d, days = date.fromisoformat(opened), 0
                while d < today:
                    d += timedelta(days=1)
                    days += 1 if is_trading_day(d) else 0
            positions.append({"session": s["id"], "symbol": h["symbol"], "score": scores.get(h["symbol"]), "days": days,
                              "pnl_pct": round((mark / entry - 1) * 100, 2) if mark and entry else None})
    cl = [{"symbol": r["symbol"], "score": r["score"]} for r in cands.get("rows") or []]
    return {"signal_date": cands.get("date"), "settings": cfg, "automatic": False, "positions": positions,
            "suggestions": suggest(positions, cl, float(cfg["min_days"]), float(cfg["margin"]))}
