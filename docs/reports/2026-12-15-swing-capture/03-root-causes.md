# Root causes: each hypothesis against the data

IS = June 2020 to 24 Dec 2024. OOS (held out) = 26 Dec 2024 to 14 Dec 2026. "%/trade" is expectancy after costs.

| # | Hypothesis | Verdict | Evidence | Where |
|---|---|---|---|---|
| 1 | Scores penalise volatility, so high-swing stocks rank low | **Confirmed, but removing it does not pay** | ATIP against ATR% rank correlation -0.32; top-10 median ATR 2.6 % against 3.4 % for all. Yet ATIP's top 10 still start a swing more often than average (OOS 11.6 % against 9.7 %). Without the penalties hit rate rose (13.5 %) but ATR-exit result fell OOS (+0.10 % to -0.01 %) with deeper drawdown (-14 % to -19 %) | `scores/engine.py:482` (VPI), `:545` (CRI), `:616` (ZPI), `:415` (SAFETY 0.2) |
| 2 | CRI is used as a hard filter and pushes stocks out | **Rejected as a filter** | CRI ≥ 75 removed 0 swings. It does act through ranking (row 1) | `scores/engine.py:848` |
| 3 | Min-max normalisation distorts volatile stocks | **Rejected** | The scales are fixed ranges per input, not min-max across stocks, so outliers cannot compress others' ranks | `scores/engine.py` `minmax()` |
| 4 | End-of-day signals enter late | **Partly confirmed, small** | 28 % of a swing is gone by the open of day 2, 36 % by day 3; but only 0.9 % of swings were lost as "entered late". Buying the open instead of the limit: IS better, OOS worse (+0.17 % to +0.01 %) | `orders/autopick.py:255` |
| 5 | 50 / 200-day lookbacks are too slow | **Rejected as a fix** | 38 % of swings start below the 200-day average, but ATIP without the 200-day terms did worse OOS (+0.10 % to -0.09 %) | `scores/engine.py:472` |
| 6 | A fixed % stop ignores ATR | **Confirmed** | 2 % stop (S5): -0.36 % IS, -0.45 % OOS, CAGR -19 % / -26 % | `orders/arms.py:67` (ARMS S5), `orders/sessions.py` default stop |
| 7 | No trailing stop / partial booking | **Trail: confirmed. Partial: rejected** | ATR stop and trail improved rank-fill from -0.33 % to +0.17 % OOS. Half-booking lowered it to +0.12 % | `orders/arms.py` (ATR_SWING), `orders/rules.py:489` |
| 8 | No rotation blocks stronger setups | **Rejected** | "No free slot" is 0.4 % of swings. Rotation: IS 0.78 → 0.71 %, OOS 0.17 → 0.21 %: noise | advice only: `orders/rotation.py` |
| 9 | Re-ranking is too infrequent | **Rejected** | Scores are daily, the same as the price data they use | `pipeline/scheduler.py` |
| 10 | Long only ignores down swings | **Confirmed, not worth trading** | Half of all swings are down. A breakdown short lost: IS -1.8 %/trade (profit factor 0.52), OOS profit factor 0.68; the cash market cannot hold a short overnight | not built |
| 11 | Liquidity / price floors too strict | **Rejected** | 0 swings lost at this stage | `orders/autopick.py:132` |
| 12 | Data faults hide or invent moves | **Confirmed, small effect** | 41 repairs: MOTHERSON 24 rows at 0.667× price, CUPID unadjusted from 14 Nov 2025, JSWDULUX split of 22 Oct 2026, also CHOLAFIN, IDEA, YESBANK, GLENMARK, MFSL, SHRIPISTON. Backtest results barely move | guard added: `orders/price_guard.py` |
| 13 | Costs and slippage not modelled | **Rejected, but costs matter** | `backtest/costs.py` is applied to paper fills; charges and slippage are about 0.35–0.4 % a round trip on Rs 25,000 | `backtest/costs.py` |
| 14 | Survivorship bias | **Present in this study** | The universe is today's scored symbols | – |
