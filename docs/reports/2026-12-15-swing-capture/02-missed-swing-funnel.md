# Missed swings: where they were lost

**Swing:** a move from a swing low to a swing high (or high to low) in 3 to 20 sessions, traded value Rs 10 crore a day or more, price Rs 20 or more.
Three sizes: A = 8 % **or** 2×ATR14; **B = 8 % and 2×ATR14 (used below)**; C = 15 % and 3×ATR14. Thresholds are `SwingConfig` in `research/swing_capture/swings.py`.

**Data:** June 2020 to 14 Dec 2026, 529 symbols that have ATIP scores today. These are today's index members, so failed and dropped companies are missing and every result is flattered (survivorship bias). Scores are recomputed point in time with the engine's own functions (correlation with stored ATIP 0.88).

## Funnel (baseline rank-fill book)

| Stage | A | **B** | C | B: median move |
|---|---|---|---|---|
| Total swings (up and down) | 51,163 | **40,147** | 18,359 | |
| Upward swings | 25,489 | **20,628** | 11,084 | |
| a. No score / indicators | 1.5 % | **1.6 %** | 2.1 % | 20.7 % |
| b. CRI risk 75+ | 0 | **0** | 0 | |
| b. ATIP under 50 (WAIT) | 2.5 % | **2.4 %** | 2.8 % | 19.3 % |
| b. Price / liquidity floor | 0 | **0** | 0 | |
| b. Breadth gate closed | 31.8 % | **30.7 %** | 28.3 % | 15.1 % |
| **c. Ranked below the top 10** | 58.8 % | **60.2 %** | 62.6 % | 15.9 % |
| d. Top 10, no free slot | 0.5 % | **0.4 %** | 0.3 % | 12.7 % |
| e. Order not filled / passed over | 1.7 % | **1.6 %** | 1.2 % | 13.7 % |
| e. Entered too late | 1.0 % | **0.9 %** | 0.9 % | 15.8 % |
| f. Exited too early | 1.0 % | **1.1 %** | 1.3 % | 16.0 % |
| g. Held too long | 0.4 % | **0.1 %** | 0 | 9.7 % |
| Captured (40 %+ of the move) | 0.9 % | **0.8 %** | 0.6 % | 12.1 % |
| h. Down swings (long only, not traded) | 25,674 | **19,519** | 7,275 | 13.1 % |

Percentages are of the upward swings.

**Profit left on the table (setting B, per Rs 25,000 on each swing):** ranked below the top 10 Rs 5.99 crore, gate closed Rs 2.80 crore, too-early exits Rs 0.10 crore. These are full-move sums and cannot all be earned: they are a ranking of where the loss is, not a profit forecast.

## What this means
1. **The biggest stage is ranking (c).** Median best rank of those swings was 120. The score that pulled them down most often: CRI safety 3,750, RRI 2,966, ZPI 2,326, VPI 2,185, MRI 1,183.
2. **Capture is capped by capacity.** About 15 upward swings start every day; ten slots holding about 10 days can take one a day. No re-ranking changes that. The test for a fix is profit per trade, not the capture percentage.
3. **The breadth gate (b) is deliberate.** Removing it captured more swings in-sample and lost money out of sample (strategy 2e: +1.22 % to -0.20 % a trade).

## After the fix (retest first, then rank-fill with ATR exits)

| | Before | After |
|---|---|---|
| Ranked below the top 10 | 60.2 % | 59.5 % |
| Exited too early | 1.1 % | 0.3 % |
| No free slot | 0.4 % | 1.0 % |
| Captured | 0.8 % (169) | 1.0 % (201) |
| Captured, out of sample (8,046 swings) | 39 | 48 |
| Traded, out of sample | 159 | 116 |

A small gain, from fewer and longer trades. **The missed-swing problem is not solved**, and on this data nothing tested solves it without losing money out of sample.

Ten examples with charts: [02-missed-swings-examples.md](02-missed-swings-examples.md).
The live window (ATIP's own scores and trades since 29 Oct) is on the dashboard page `/swings`: 364 upward swings, 11 traded, 3 captured.
