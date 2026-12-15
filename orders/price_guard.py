"""
Price-basis guard (15 Dec 2026, swing-capture study): auto-pick does not buy a stock whose own bars show a price-basis
fault in the last sessions -- a row on another adjustment basis (MOTHERSON's Saturday and Friday rows at two thirds of
the price), or a split / bonus / source change left unadjusted (JSWDULUX 22 Oct 2026, CUPID). Its scores, ATR stop and
breakout levels are computed from those rows. Real crashes are not flagged (research/swing_capture/data.clean_symbol).

    atip_data/config.json   "price_basis_guard": {"enabled": true, "lookback": 60}     (on when the block is missing)

It only skips a pick; it changes no stored price and never touches an open trade.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger("atip.price_guard")

CONFIG_PATH = Path("atip_data") / "config.json"
DEFAULTS = {"enabled": True, "lookback": 60}


def settings() -> dict:
    out = dict(DEFAULTS)
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("price_basis_guard")
    except Exception:                                   # noqa: BLE001 -- no file: the defaults
        raw = None
    if isinstance(raw, dict):
        out.update(raw)
    return out


def check(conn, symbol: str, lookback: int | None = None) -> str | None:
    """Why the symbol is skipped, or None. A check that cannot run never blocks."""
    s = settings()
    if not s.get("enabled"):
        return None
    try:
        from research.swing_capture.data import _action_days, clean_symbol, read_prices
        n = int(lookback or s.get("lookback") or 60)
        df = read_prices(conn, [symbol]).tail(n + 5).reset_index(drop=True)
        if len(df) < 10:
            return None
        found: list = []
        clean_symbol(df, _action_days(conn).get(symbol, []), found)
        # a level shift on a stored corporate-action date is what a correctly reported split looks like before
        # data/corporate_actions.py adjusts it: still a mixed basis for the indicators, so it is held too
        if not found:
            return None
        last = found[-1]
        return (f"{symbol}: price history has a {last['kind'].replace('_', ' ')} on {last['date']} "
                f"(x{last['ratio']:g}); not bought until the bars are on one basis")
    except Exception as e:                              # noqa: BLE001
        log.debug(f"  price guard for {symbol}: {e}")
        return None
