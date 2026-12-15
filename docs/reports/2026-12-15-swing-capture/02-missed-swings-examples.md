# Ten large swings ATIP missed or cut short

Baseline rank-fill book (S1 exits), point-in-time scores, setting B. Chosen: the largest moves since 1 Jan 2025 at each
loss stage, traded value Rs 20 crore a day or more, excluding symbols whose price history needed repair. Shaded = the swing.
Rank is among stocks eligible that day; the ten sessions buy from the top of that list.

## 1. THANGAMAYL: +67.9% (2026-05-13 to 2026-06-08)

- Lost at: **c. Scored but ranked below the top N**. Best rank while it ran: 335. Weakest score: CRI.
- Code: orders/autopick.py:127 (rank-fill takes stocks in ATIP-score order, one per free session). scores/engine.py:415 and :545 / :616 / :482 -- volatility lowers CRI-safety, ZPI and VPI.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs 9,543 on Rs 25,000.

![THANGAMAYL](charts/01-THANGAMAYL.svg)

## 2. ELECON: +67.7% (2025-04-07 to 2025-05-08)

- Lost at: **c. Scored but ranked below the top N**. Best rank while it ran: 281. Weakest score: ZPI.
- Code: orders/autopick.py:127 (rank-fill takes stocks in ATIP-score order, one per free session). scores/engine.py:415 and :545 / :616 / :482 -- volatility lowers CRI-safety, ZPI and VPI.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs 15,303 on Rs 25,000.

![ELECON](charts/02-ELECON.svg)

## 3. WAAREEENER: +67.3% (2025-04-07 to 2025-04-23)

- Lost at: **c. Scored but ranked below the top N**. Best rank while it ran: 154. Weakest score: RRI.
- Code: orders/autopick.py:127 (rank-fill takes stocks in ATIP-score order, one per free session). scores/engine.py:415 and :545 / :616 / :482 -- volatility lowers CRI-safety, ZPI and VPI.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs 8,608 on Rs 25,000.

![WAAREEENER](charts/03-WAAREEENER.svg)

## 4. POWERINDIA: +66.7% (2025-01-28 to 2025-01-31)

- Lost at: **b. Filtered: breadth gate closed**. Best rank while it ran: 47. Weakest score: CRI.
- Code: orders/autopick.py:475-476 (arms.gate) with orders/arms.py:61 GATE50: breadth50 under 50 % stops every new buy.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs 2,964 on Rs 25,000.

![POWERINDIA](charts/04-POWERINDIA.svg)

## 5. HEGAM: +65.6% (2026-10-23 to 2026-11-05)

- Lost at: **b. Filtered: breadth gate closed**. Best rank while it ran: 212. Weakest score: VPI.
- Code: orders/autopick.py:475-476 (arms.gate) with orders/arms.py:61 GATE50: breadth50 under 50 % stops every new buy.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs 10,392 on Rs 25,000.

![HEGAM](charts/05-HEGAM.svg)

## 6. TEJASNET: +69.3% (2026-02-24 to 2026-03-04)

- Lost at: **b. Filtered: ATIP score < 50 (WAIT)**. Best rank while it ran: none. Weakest score: MRI.
- Code: scores/engine.py:851 HOLD_ATIP_FLOOR = 50: under it the stock is WAIT. orders/autopick.py:126 takes only HOLD (and BUY) labels.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs 1,739 on Rs 25,000.

![TEJASNET](charts/06-TEJASNET.svg)

## 7. HFCL: +42.9% (2026-06-11 to 2026-07-07)

- Lost at: **e. Top N, free slot, order not filled / passed over**. Best rank while it ran: 9. Weakest score: CRI.
- Code: orders/autopick.py:255 pick_limit: LIMIT at min(LTP, signal close) x 1.005, so a gap-up does not fill.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs 1,547 on Rs 25,000.

![HFCL](charts/07-HFCL.svg)

## 8. SOLARINDS: +38.2% (2025-04-07 to 2025-04-29)

- Lost at: **e. Entered too late**. Best rank while it ran: 1. Weakest score: MRI. Captured 22 % of the move, exit: trail.
- Code: Signals are computed after the close (pipeline/scheduler.py); the first buy is the next session.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs 4,000 on Rs 25,000.

![SOLARINDS](charts/08-SOLARINDS.svg)

## 9. OFSS: +29.1% (2026-06-11 to 2026-07-10)

- Lost at: **f. Exited too early**. Best rank while it ran: 4. Weakest score: CRI. Captured 10 % of the move, exit: trail.
- Code: orders/arms.py:68 S1 trail (2 % under the high from +4 %), applied by orders/rules.py:489 update_trailing_stops.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs 4,368 on Rs 25,000.

![OFSS](charts/09-OFSS.svg)

## 10. VEDL: +28.6% (2026-04-24 to 2026-05-14)

- Lost at: **f. Exited too early**. Best rank while it ran: 3. Weakest score: RRI. Captured 9 % of the move, exit: trail.
- Code: orders/arms.py:68 S1 trail (2 % under the high from +4 %), applied by orders/rules.py:489 update_trailing_stops.
- A rule-based trade (buy after 1×ATR confirmation, trail 2×ATR) would have netted Rs -500 on Rs 25,000.

![VEDL](charts/10-VEDL.svg)
