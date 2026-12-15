# Test report: swing capture, 15 Dec 2026 (all times IST)

Code under test: branch `claude/swing-capture-2026-12-15` (uncommitted) on GitHub master 74a5d5f. **The new code is not on the live server.**

## Automated tests (Mac, about 07:10 to 07:23 IST)

| Run | Result |
|---|---|
| Full suite, 3,140 tests | 3,075 passed, 7 failed, 58 skipped |
| New tests `tests/test_swing_capture_2026_12_15.py` | 14 passed |
| PostgreSQL backend tests, local throwaway server | all passed |

The 7 failures:

| Test | Cause | Now |
|---|---|---|
| `test_schema_sql` (2) | New tables and column not in the generated schema scripts | Fixed, rerun passes |
| `test_preopen_checklist::test_api_page_and_home_card` | Fails the same way on untouched 74a5d5f at the same hour (Neutral against Bullish) | Not from this change |
| `test_w39_perf_budget` (3) | Sandbox refuses local ports; fails on untouched 74a5d5f too | Environment |
| `test_ui_fixes_v2::test_order_paths_are_untouched` | Requires no uncommitted files under `orders/` | Expected to pass once committed; the changed files are all on its list |

The full suite was not run a second time after the schema fix; the affected test files were.

## New rules covered
Swing detection (known swing, threshold, liquidity); ATR stop including a gap through it; ATR trail; half-booking in the simulator and in the order path; arm levels equal backtest levels; ATR preset dry run and refusal on retest sessions; price-basis guard (bad row, unadjusted split, real crash, switched off); rotation pairing; stored run and page.

- **Look-ahead:** all data after day D multiplied by random factors; indicators, masks and orders up to D are identical. The data cleaner itself is not strictly causal for the last 3 sessions (a bad row is only recognised when the price comes back), which the live guard cannot know either.
- **Ten sessions:** ten fill by rank; a stock with a faulty price history is passed over.
- **Live against backtest:** seeded test passes. On 20 stored dates since 16 Nov, 95 % of the live top 10 matched the backtest top 10; the differences are live putting BUY labels first. On 23 Nov every stock was labelled WAIT and live picked nothing, which the backtest does not model.

## Test server (local, scratch copy of live data)
`/swings` checked in the browser at desktop and 375 px phone width: no console errors, no sideways page scroll. Missed-swing run, exit status and rotation APIs answered; the run button's POST refuses without the token. Stored run since 29 Oct (size B): 364 upward swings, 11 traded, 3 captured. Same figures on PostgreSQL.

## Prod (live server, read-only, 07:16 IST)
Service active since 06:48:59 IST 14 Dec. `prices_daily.date` is a DATE column. The price guard, run from a copy of its logic against live data: 0 of 499 scored stocks and 0 of 8 open positions would be blocked. `bracket_partial` column absent, as expected before deploy.

**Not done on Prod:** no deploy, so the page, the guard inside auto-pick and the ATR exits are untested there.

## Mobile
Android debug build succeeded (2026.12.15.1, build 14). Not installed on a device; the shortcut is untested. iOS not built: Xcode is not installed on this Mac.

## Paper trading of the new logic
Not started: it needs the deploy.
