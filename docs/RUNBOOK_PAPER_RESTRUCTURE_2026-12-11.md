# PAPER restructure of 11 Dec 2026: 18 sessions × ₹25,000, whole-cash trades

Owner's choice (VPS session, 11 Dec 2026): **"18 sessions x ₹25k (Recommended)"**. PAPER only; Dhan orders are
never touched. Times are IST.

| | Before (VPS read, 10:10 IST 11 Dec) | After |
|---|---|---|
| Sessions | S1–S10, each ₹25,000 start + ₹20,000 top-up of 16 Nov = ₹45,000 capital | S1–S18, each ₹25,000 capital (+ its own P&L) |
| Spare (unallocated) cash | ≈ ₹54,867 (paper balance ₹2,67,989 − session cash ₹2,13,122) | ≈ ₹55k, about 10 % of the pool |
| Trade size | arms S1–S4, S6–S10 capped by the 2.5 % risk budget | every arm buys with the session's whole cash |
| Loss limit per session | ₹2,700 (6 % of ₹45,000) | ₹1,500 (6 % of ₹25,000) |
| New sessions | – | S11–S18: 3 × S3 Breakouts (retest K1), 3 × S4 Swing (retest K4), 2 × S9 Bracket 3/6 |
| Resting retest buys | S2 AETHER @1818.8, S4 ITCHOTELS @191.0 waiting since 8 Dec | optional re-pick switch, **OFF** unless the owner turns it on |

Nothing pays out: each session keeps its own profit (the release moves only the 16 Nov top-up, ₹20,000 a
session, back to the unallocated pot).

## What is code and what is data

* **Code** (branch `claude/vibrant-neumann-050ec7`, worktree `.claude/worktrees/strange-hofstadter-cb7535`,
  uncommitted until the owner says so). Deploying it changes nothing live by itself: the live arms are stored in
  the database (`session_settings arm:<id>`, read at `orders/arms.py:119`); the defaults in `ARMS` are used only by
  `apply_defaults` (`orders/arms.py:255`), which no job calls. The re-pick switch is off unless `config.json` turns
  it on. The one live effect is a bug fix: the session board no longer crashes on a free retest session (below).
* **Data** (one command, `python -m orders.session_restructure --apply --ack --run`, run on the VPS after the
  code deploy, with the owner's yes). It needs no restart: sessions, arms and transfers are read from the
  database on every use.

## Findings (file:line in the branch)

1. **No session cap blocks 18.** `MAX_SESSIONS` was 10 and read nowhere; now 18, still a count for the pages
   only (`orders/sessions.py:72`). `add_session` numbers on from the highest id (`orders/sessions.py:891`).
   `setup_pools` allows at most as many sessions as exist (`orders/sessions.py:842`; message now names
   `add_session`). The board shows every session, at least 10 rows (`orders/session_board.py:25`). The pages use
   an auto-fill grid; the phone apps are web views.
2. **Whole cash.** Sizing is `pool_quantity` (`orders/sessions.py:709`), capped only by the arm's risk budget
   (`orders/sessions.py:724` → `orders/arms.py:350`). The default arms no longer carry `risk_budget_pct`
   (`orders/arms.py:56`, `SIZING_KEYS` `:57`); `whole_cash()` (`orders/arms.py:231`) removes it from the stored
   live arms through `set_arm` (logged as an ARM event, undoable). `CASH_AFTER_CHARGES` compounding and
   `max_occurrences` 500 are unchanged. `min_buy_value` stays ₹10,000 (below ₹25k). The paper funds check
   (`orders/paper.py:474`) and the session funds check (`orders/broker.py:208`, `:315` `min(limit, ref)`) pass a
   whole-cash buy (test below).
3. **Releasing the top-up from a session that holds a trade.** SES-03 `transfer` refused any session with an open
   trade (was `accounting/ledger.py:250`). New `while_open=True` (`accounting/ledger.py:226`, check `:253`) lets
   the restructure take money out of the **free cash** only; the pages' form keeps the strict rule. A session
   whose free cash is under ₹20,000 waits (S5, S8, S9 on the 10:10 read) until its trade closes.
4. **Loss limit of a clone.** `add_session` scaled the source's limit by the source's *start* capital (was
   `orders/sessions.py:932–934`), so a clone of a topped-up S3 would get ₹2,700 × 25/25 = ₹2,700. Now scaled on
   the source's capital, start + transfers (`orders/sessions.py:938`); `session_loss_limit_pct` 6 % still wins
   when the plan has it.
5. **Board crash (live bug, already on master).** A Kite-retest session with no trade and a planned pick built a
   row with no `status`, so `counts` raised `KeyError 'status'` and `/api/sessions/board` failed (was
   `orders/session_board.py:125–128`). Fixed at `orders/session_board.py:131`.
6. **Session engine is not the tool for this.** `rebase` needs idle sessions (`orders/session_engine.py:523`);
   `start_pool`/`setup_pools` restart the books. The restructure is its own tool,
   `orders/session_restructure.py` (`plan` `:150`, `apply` `:231`, `rollback` `:313`), steps `sizing`, `release`,
   `limits`, `add` (`:51`), clones `:57`.
7. **Engine floor after the release.** The floor is 80 % of capital (`orders/session_engine.py:50`, `check`
   `:366`): ₹20,000 after the release. A session whose balance is under that is paused by the engine; the dry
   run marks such a session with `!`.
8. **Account limits for 18 sessions** (`orders/risk.py`, `LIMIT_KEYS` `:101`): the dry run warns when
   `max_open_positions` or `max_orders_per_day` is under 18, or `max_daily_loss_value` is under 18 × ₹1,500 =
   ₹27,000. On the Mac copy of 17 Nov it was ₹10,000, so expect that warning: the owner's call, nothing changes it.
9. **Re-pick switch** (optional, OFF): `repick_settings` (`orders/algo_gtt.py:368`), `rested_sessions` (`:389`),
   `repick_reason` (`:409`), hook in `maintain` (`:661`); the cancelled symbol may be picked again
   (`orders/autopick.py:593`), and with `max_above_pct` set auto-pick skips a setup already that far above its buy
   (`orders/autopick.py:625`).
10. **Retest clones share one scan.** S2/S3/S4/S10 and the five retest clones pick from the same Kite retest
    setups; on a day with few setups some sessions wait.
11. **GitHub master moved.** `origin/master` is now `8cf056f` (Dhan token: evening renewal, cap refused codes;
    VPS deploy still pending). The branch was moved onto it (no file overlaps). **A deploy of master carries
    both**: deploy them together with one owner yes, or `8cf056f` first.

## Expected numbers on the live data (10:10 IST read; re-check with the dry run)

* Release now: S1, S2, S3, S4, S6, S7, S10 → ₹1,40,000 back to spare (S5, S8, S9 wait for their trades).
* Spare ≈ ₹1,94,867; buffer 10 % of the pool (≈ ₹46–52k) → room for **5 new sessions now**:
  S11 Breakouts (retest K1) #2, S12 Swing (retest K4) #2, S13 Bracket 3/6 #2, S14 Breakouts #3, S15 Swing #3.
* Spare after ≈ ₹69,867.
* When S5, S8, S9 have closed, the same command releases ₹60,000 and adds S16 Bracket 3/6 #3,
  S17 Breakouts #4, S18 Swing #4. Spare then ≈ ₹54,867 (≈ 10 %).
* Every session's loss limit ₹1,500; engine floor ₹20,000.

## VPS steps (the VPS session shows these to the owner before any data change)

Live ATIP: `bkesari-atip.service`, `/var/www/bkesari/atip`, user `bkesari`, PostgreSQL.

### 0. Read-only checks

```bash
python3 deploy/vps_deploy.py --ssh "$S" status          # on the Mac: deployed commit, health, locks
```

On the server:

```bash
APP=/var/www/bkesari/atip; SVC=bkesari-atip.service
systemctl show $SVC -p User -p WorkingDirectory -p EnvironmentFiles -p Environment   # note the env file(s)
ENVF=$(systemctl show -p EnvironmentFiles --value $SVC | awk '{print $1}')
sudo -u bkesari python3 -c "import json;c=json.load(open('$APP/atip_data/config.json'));print({k:c.get(k) for k in ('broker_env','risk_limits','paper_capital_plan','retest_repick')})"
```

`broker_env` must be PAPER. If the unit sets `Environment=` values (not only a file), add each to `R` below with
`-E NAME=value` (do not print secrets).

The command helper (runs the tool as `bkesari` with the service's own environment):

```bash
R() { sudo systemd-run --quiet --pipe --wait --collect -p User=bkesari -p WorkingDirectory=$APP \
        -p EnvironmentFile="$ENVF" $APP/.venv/bin/python -m orders.session_restructure "$@"; }
```

The tool's first line must read `Database: PostgreSQL — postgresql://…:***@…`. On `SQLite` stop: the environment
is wrong. (It refuses `--ack` on SQLite by itself.)

### 1. Code to GitHub (Mac ATIP session, owner's "commit and push")

The branch already sits on `origin/master` `8cf056f` with the changes uncommitted: commit, merge to master, push.

### 2. Code deploy (VPS session, owner's yes)

```bash
python3 deploy/vps_deploy.py --ssh "$S" deploy                    # dry run: lists the commits and files
python3 deploy/vps_deploy.py --ssh "$S" deploy --authorize --wait  # backs up files + database, restarts (~30 s)
```

Paper mode: a deploy in market hours is allowed with the owner's yes (`--outside-window "paper restructure"`),
but the quiet evening is better: after 15:35, outside 15:45–16:15, 16:17–16:25, 16:42–17:20, 18:27–18:40,
19:12–19:35, 19:42–20:05 (`vps_deploy.py windows` shows the next safe minute). With `8cf056f` included, also
outside the new 18:10 Dhan evening run.

### 3. Backups (just before the data step)

```bash
sudo systemctl start bkesari-atip-pgdump.service && systemctl status bkesari-atip-pgdump.service --no-pager | tail -3
sudo bash -c 'set -a; . "'"$ENVF"'"; set +a; U="${ATIP_DATABASE_URL/+psycopg/}";
  pg_dump "$U" -Fc -t trading_sessions -t session_settings -t session_transfers -t session_events -t algo_dummy_gtt \
    -f /var/backups/atip-restructure-2026-12-11-tables.dump && ls -l /var/backups/atip-restructure-2026-12-11-tables.dump'
R --json > ~/atip-restructure-2026-12-11-before.json     # the plan with every session, arm and limit, readable
sudo -u bkesari cp -p $APP/atip_data/config.json $APP/atip_data/config.json.bak-2026-12-11   # before step 7 only
```

(Adjust the `pg_dump` folder to where the server keeps backups; `systemctl cat bkesari-atip-pgdump.service`
shows it.)

### 4. Dry run: show it to the owner

```bash
R
```

Prints the pool, buffer and spare; one line per session (capital, free cash, release, now/WAIT, capital after,
loss limit after, engine floor after, `!` if under it, sizing before → whole cash, open trades); the new sessions
(NEW S11… or LATER); spare after; warnings (account limits); the resting retest buys. Compare with the expected
numbers above.

### 5. Apply (owner's yes on the dry run)

Outside market hours and the job minutes of step 2; no restart needed.

```bash
R --apply --ack --run --reason "owner yes <time> 11 Dec 2026"
```

`--run` starts the new sessions RUNNING in AUTO with auto-pick on (without it they stay CREATED).
`--steps sizing,release,limits,add` limits it to some steps. A second run is harmless: done steps are skipped.

### 6. Verify

```bash
R                                                   # released: 0 waiting except S5/S8/S9; S11–S15 exist
sudo systemd-run --quiet --pipe --wait --collect -p User=bkesari -p WorkingDirectory=$APP -p EnvironmentFile="$ENVF" \
  $APP/.venv/bin/python -m orders.arms              # no risk_budget_pct left in any arm
sudo systemd-run --quiet --pipe --wait --collect -p User=bkesari -p WorkingDirectory=$APP -p EnvironmentFile="$ENVF" \
  $APP/.venv/bin/python -m orders.session_engine status   # nobody paused under the floor
curl -s localhost:8000/api/sessions/board | head -c 400    # (the app's port) 15 rows, no error
```

On the pages: `/sessions` and the board show S1–S15; the session report shows the RESTRUCTURE event.

### 7. Later: S5, S8, S9 (after their trades close)

Same dry run, then the same apply. It releases their ₹60,000 and adds S16–S18.

### 8. Optional: re-pick switch (owner's yes, OFF until then)

Turns a stale retest LIMIT buy into a fresh pick. In `atip_data/config.json` (backup from step 3):

```json
"retest_repick": {"enabled": true, "max_sessions": 3, "max_above_pct": 5}
```

* `max_sessions`: cancel after this many trading sessions without a fill (the placing day counts if before 15:30).
* `max_above_pct`: cancel once the price is this % above the buy (from the next session on); auto-pick also skips a
  setup already that far above its buy.
* Either may be left out. Read every 30 s by the order monitor; no restart. Each cancel is logged as a
  `RETEST_REPICK` session event and the order reads "Re-pick: …"; the session then picks the next setup.
* With the numbers above, AETHER (S2, since 8 Dec) and ITCHOTELS (S4, since 8 Dec) are cancelled at the next
  monitor pass and S2/S4 pick again.
* Off again: `"enabled": false` (or remove the block).

## Rollback

**Data** (undoes what the restructure recorded in `session_settings restructure:2026-12-11`):

```bash
R --rollback                          # dry run: what it would undo
R --rollback --ack --reason "owner: undo"
```

In this order: ends each added session (auto-pick off, PAUSED, its cash back to the pot; one that holds a trade
is skipped and named: run the rollback again after that trade closes), moves each released ₹20,000 back to its
session (the capital plan's guard applies, so a top-up that no longer fits is named), restores the old loss
limits and puts the risk budget back in each arm. Trades and each session's profit are not touched. Anything it
cannot undo is listed under `skipped`; a second run does only what is left.

**Code**: `python3 deploy/vps_deploy.py --ssh "$S" rollback --authorize --wait`.

**Database** (last resort, only before the next 09:15): restore the tables dump of step 3
(`pg_restore --clean -t …`) with ATIP stopped, or the full `bkesari-atip-pgdump` backup.

**Re-pick switch**: set `"enabled": false`, or put the `config.json` backup back.

## What it never does

PAPER only (refuses LIVE and the viewer role); no Dhan order, no token run; no payout; no restart; no
`config.json` edit; never resets a session's books (`start_pool`/`setup_pools` are not used).

## Tests

`tests/test_session_restructure_2026_12_11.py` (19 tests): the plan; apply and idempotent re-run; S5 releasing
after its close; whole-cash sizing; the paper funds check; `while_open`; loss limit on capital; 18 sessions on the
board, pages and API; the board fix; re-pick off by default, after N sessions, by price from the next session, the
pick-side filter; rested sessions; the stranded list; refusals (LIVE, unknown step, viewer, `--ack` on SQLite); the printout; rollback.
Updated: `tests/test_session_pools.py` (setup_pools message), `tests/test_kite_formula_fix_2026_11_16.py` (the
risk-budget tests use an explicit arm), `tests/test_ui_fixes_v2.py` (the order-path guard allows
`orders/session_restructure.py`).

Full suite, 11:14 IST 11 Dec, side by side: untouched `8cf056f` 3,030 passed / 4 failed; the branch 3,050 passed /
5 failed. The 4 fail on both (the pre-open card's day data, 3 × sandbox PermissionError in the perf-budget tests). The
fifth is the order-path guard, red only while the change is uncommitted; with the patch committed in a throwaway
clone it passes.
