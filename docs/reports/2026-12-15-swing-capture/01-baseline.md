# Baseline: what the paper book has earned (29 Oct to 14 Dec 2026)

Source: a read-only copy of the live PostgreSQL tables taken on the morning of 15 Dec 2026 IST. Closed trades only unless stated.

## All closed trades, and by strategy

| | All | Kite retest | Rank-fill | To 15 Nov | From 16 Nov (arms) |
|---|---|---|---|---|---|
| Trades | 55 | 3 | 52 | 44 | 11 |
| Win rate | 60.0 % | 100 % | 57.7 % | 59.1 % | 63.6 % |
| Average win, Rs | 806 | 1,162 | 771 | 727 | 1,100 |
| Average loss, Rs | -755 | none | -755 | -604 | -1,436 |
| Payoff ratio | 1.07 | – | 1.02 | 1.20 | 0.77 |
| Expectancy per trade | Rs 182 (+0.82 %) | +5.13 % | +0.57 % | +0.80 % | +0.90 % |
| Profit factor | 1.60 | – | 1.39 | 1.74 | 1.34 |
| Gross P&L, Rs | 13,928 | 3,691 | 10,237 | 11,152 | 2,776 |
| Charges, Rs | 3,928 | 204 | 3,724 | 3,113 | 815 |
| Slippage estimate, Rs | 1,374 | 70 | 1,303 | 1,086 | 288 |
| **Net P&L, Rs** | **10,000** | 3,487 | 6,513 | 8,039 | 1,961 |
| Max drawdown, Rs | -4,029 | 0 | -5,742 | -2,905 | -4,029 |
| Average holding, days | 2.7 | 5.3 | 2.6 | 1.8 | 6.3 |
| Best move reached (median) | +4.1 % | +7.8 % | +4.1 % | +4.1 % | +5.6 % |
| Share of that move kept (winners, median) | 67 % | 53 % | 67 % | 67 % | 53 % |

Charges are STT 2,747, DP 876, stamp 205, exchange 82, GST 15, SEBI 3; brokerage nil. They take 28 % of gross profit. Three retest trades are too few to judge anything.

"Share of the move kept" is measured against the best price the stock reached while held, not against the whole swing. Against whole swings the figure is in the missed-swing report.

## Per session

| Session | S1 | S2 | S3 | S4 | S5 | S6 | S7 | S8 | S9 | S10 |
|---|---|---|---|---|---|---|---|---|---|---|
| Trades | 7 | 5 | 5 | 5 | 4 | 8 | 2 | 6 | 7 | 6 |
| Win rate % | 57 | 60 | 80 | 80 | 50 | 50 | 100 | 50 | 57 | 50 |
| Expectancy % | 0.53 | 0.27 | 3.93 | 1.79 | 0.87 | -0.87 | 2.66 | -0.33 | 1.30 | 0.38 |
| Net Rs | 743 | 309 | 4,315 | 2,085 | 836 | -2,010 | 1,339 | -853 | 2,746 | 490 |
| Max drawdown Rs | -1,288 | -1,163 | -670 | -590 | -1,195 | -3,358 | 0 | -1,480 | -1,171 | -1,362 |
| Days idle % | 9 | 59 | 41 | 34 | 22 | 16 | 13 | 16 | 19 | 19 |

Idle capital: 24.8 % of session-days overall. S11 and S13 (2 days old) have no closed trade; S12 has not bought.

Open at the 14 Dec close (Rs): UNOMINDA -175, GLENMARK -188, ICICIBANK +910, FACT +1,162, KOTAKBANK +190, HDFCBANK +716, STARHEALTH +545, ITCHOTELS -87.

Order log: 132 placed, 3 blocked by a risk limit, 1 failed.

## Paper against backtest

**Trade by trade.** Each of the 55 real entries was replayed with the exit rules then in force, on daily bars.

| | Paper | Replay |
|---|---|---|
| Net P&L, Rs | 10,000 | 10,623 |
| Same profit / loss sign | – | 54 of 55 |
| Same exit day | – | 31 of 55 |

The total agrees within 6 %. The exit days differ mostly because a daily bar does not show whether the stop or the higher price came first; the largest single differences are LODHA (-1,538), REDINGTON (-1,510) and ENGINERSIN (+1,143).

**Portfolio backtest over the same window, with ATIP's stored scores.**

| Book | Trades | Expectancy | Note |
|---|---|---|---|
| Rank-fill, S1 exits (live rule) | 25 | +0.46 % | 15 of its 20 symbols were also traded live |
| Rank-fill, ATR exits (proposed) | 14 | +1.55 % (+Rs 5,372) | 32 days: far too short to prove anything |
| Kite retest (S3) | 8 | +1.05 % | |

The breadth gate was closed on 8 of the 32 days. The book trades fewer times than live did (25 against 52) because it holds 7 slots under today's rules, while live ran tighter exits before 16 Nov and re-bought more often.

Limits: a daily-bar backtest cannot see the order of intraday prices, and it does not apply the market-regime WAIT label (on 23 Nov every stock was WAIT, so live bought nothing).
