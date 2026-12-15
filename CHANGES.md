# Swing capture, 15 Dec 2026 (branch claude/swing-capture-2026-12-15, on GitHub master 74a5d5f)

Nothing here changes a live session by itself. One new behaviour is on by default: auto-pick skips a stock whose price history is on a mixed basis.

## New
- `research/swing_capture/`: data cleaner, swing detector, 10-slot simulator, strategies, comparison, funnel, baseline, and the stored missed-swing view (`python -m research.swing_capture [--store]`).
- `orders/price_guard.py`: no buy when the last 60 sessions hold an unadjusted split / bonus or a row on another price basis. Config `price_basis_guard {enabled, lookback}`; on when missing.
- `orders/rotation.py`: rotation **advice only** (`rotation_advice {min_days: 5, margin: 5}`).
- `dashboard/swings_routes.py`: `/swings` page, a Home card, `GET /api/missed-swings`, `POST /api/missed-swings/run` (token), `GET /api/exit-status`, `GET /api/rotation-advice`.
- Tables `missed_swing_runs`, `missed_swings` (created on first use).
- Android launcher shortcut "Missed swings"; apps 2026.12.15.1 (build 14).
- `tests/test_swing_capture_2026_12_15.py`.

## Changed
- `orders/arms.py`: optional `partial {at, split}` in an arm; preset `ATR_SWING` (stop 2×ATR 3–10 %, trail 3×ATR from +2×ATR, 20 days), **not applied to any session**; `python -m orders.arms --apply-atr-swing --ids S1,S6 [--ack]`.
- `orders/sessions.py`, `orders/rules.py`: half-booking (new column `order_rules.bracket_partial`).
- `orders/autopick.py`: the price-basis guard on rank-fill and retest picks.
- `dashboard/server.py`, `shell.py`, `ux_pages.py`: the page, menu entry and Home card.
- `enterprise/privacy.py`, `tools/schema_sql.py`, `db/sql/*.sql`: the two new tables and the new column. `tests/conftest.py`, `tests/test_ui_fixes_v2.py`.

## Deploy
Restart ATIP with the new code. No migration to run; no data is changed. Apply the ATR swing exits only after the owner's decision.

## Not built, and why
Short selling (lost money in the test), new breakout / pullback / squeeze / mean-reversion entries (in-sample only), automatic rotation (no reliable gain), new score weights (worse out of sample), a scheduled missed-swing job (the page has "Run now").

**Deployed** to the VPS as 3e7a4f3 at 09:52 IST 15 Dec 2026.
