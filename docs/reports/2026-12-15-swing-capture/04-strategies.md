# Strategy comparison

Same data, universe, costs (NSE delivery charges plus 5 bps slippage a side) and 10 slots of Rs 25,000, each buying with all its cash. A signal at day t's close can fill from t+1. IS = June 2020 to 24 Dec 2024; **OOS = 26 Dec 2024 to 14 Dec 2026, the last 30 %**. Parameters were textbook values fixed before the runs. Full table: [strategies.csv](strategies.csv).

## Ranked by out-of-sample expectancy

| Strategy | %/trade IS | %/trade OOS | PF OOS | CAGR OOS | Max DD OOS | Sharpe OOS | Days held | Trades/month | Capital used | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|
| **1c Kite retest, S3 exits (live)** | 1.34 | **1.32** | 1.41 | 8.5 % | **-5.8 %** | 1.12 | 8.6 | 6.0 | 25 % | **Keep** |
| 8b Retest first, then rank-fill ATR + half | 1.01 | 0.48 | 1.16 | 3.7 % | -6.7 % | 0.50 | 10.8 | 7.5 | 34 % | |
| 8 Retest first, then rank-fill ATR | 1.14 | 0.44 | 1.15 | 3.4 % | -7.3 % | 0.43 | 10.9 | 7.4 | 37 % | |
| 2d Rank-fill, ATR exits, rotation | 0.71 | 0.21 | 0.99 | -0.3 % | -13.1 % | 0.03 | 12.6 | 9.3 | 53 % | |
| 2 Rank-fill, ATR exits | 0.78 | 0.17 | 1.09 | 2.6 % | -13.6 % | 0.31 | 12.7 | 9.1 | 53 % | Use for rank-fill |
| 1 Baseline: ATIP rank-fill (S1 exits) | 0.04 | -0.33 | 0.81 | -7.1 % | -15.1 % | -0.77 | 6.8 | 14.8 | 46 % | Replace |
| 1b Control: 2 % stop (S5) | -0.36 | -0.45 | 0.70 | -25.9 % | -46.6 % | -2.36 | 2.3 | 60.3 | 64 % | Retire |
| 3 Breakout (20-day high + volume) | 1.35 | -0.13 | 0.86 | -5.5 % | -20.2 % | -0.36 | 11.7 | 9.7 | 53 % | Rejected: in-sample only |
| 4 Pullback in uptrend | 0.72 | -0.18 | 0.90 | -3.4 % | -23.2 % | -0.18 | 12.7 | 8.9 | 53 % | Rejected |
| 5 Volatility squeeze | 0.76 | -0.52 | 0.79 | -8.4 % | -23.0 % | -0.53 | 10.6 | 10.2 | 52 % | Rejected |
| 6 Mean reversion (RSI2) | -0.03 | -0.28 | 0.84 | -10.5 % | -26.1 % | -0.62 | 3.5 | 38.4 | 62 % | Rejected |
| 7a ATIP top 50 + breakout/pullback | -0.16 | -0.82 | 0.78 | -6.9 % | -21.3 % | -0.59 | 12.3 | 8.6 | 49 % | Rejected |
| 7b ATIP top 150 + breakout | 0.65 | -0.39 | 0.91 | -3.4 % | -15.7 % | -0.19 | 12.1 | 9.4 | 53 % | Rejected |

Nifty 50 over the OOS window: CAGR 9.35 %, max drawdown -15.6 %. **No strategy here beats holding the index on return.** The retest rule comes close with about a third of the drawdown and a quarter of the money in use.

## How far to trust it
- **Years (retest):** positive in 6 of 7 (2022 negative). The baseline was negative in 2021, 2022, 2025 and 2026.
- **Slippage at 25 bps a side:** retest stays positive OOS (+0.73 %); every rank-fill variant turns negative.
- **Retest exit variants, OOS:** S3 5/10 % +1.32; ATR exits +1.23 (drawdown -9.7 %); breadth20 gate +1.07; 5/5 % +0.55; S4 trail +0.28; ATR exits with no gate -0.91.
- **Survivorship bias** flatters every line. The OOS window has now been looked at many times, so treat it as used.

## Recommendation
1. Keep the Kite breakout-retest entries with S3 exits.
2. On rank-fill sessions, switch to the ATR swing exits and keep the breadth gate. It is better, and still weak: do not expect much from rank-fill.
3. Retire the S5 2 % stop once it has served as the control.
4. Do not add breakout, pullback, squeeze or mean-reversion entries.

Nothing has been applied to the live sessions.
