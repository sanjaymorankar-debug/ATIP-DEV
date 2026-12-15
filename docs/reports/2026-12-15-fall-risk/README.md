# Fall-risk line + 300-point alert (15 Dec 2026)

Branch `claude/fall-risk-2026-12-15`. Not deployed. Nothing changed on the VPS.

## What it does (both OFF until the owner turns them on)

- **08:30 brief line:** Fall risk Low / Normal / High from the 14 Dec study's pre-open model (`research/fall_risk.py`).
  High = the model's top 10 % of mornings. Low = India VIX under 12 and the model under its median.
  On the study's 12 years of data it gives exactly the study's numbers: AUC 0.708 on 2,431 mornings. 25.4 % of High mornings fell 1.16 %+, against 7.4 % of all mornings.
  Example: Mon 23 Nov 2026 would have read HIGH (35 %), and Nifty fell 1.75 % that day.
- **Live alert, once a day:** sent when Nifty is 1.16 % (about 300 points) below the previous close. It gives India VIX's change since the close, labelled CALM (under +10 %) or PANIC (+10 % or more).
- **Behind one setting:** `session_settings fall_risk_alerts`. Unset means OFF. While OFF, the brief has no new line, no alert goes out, and nothing is fetched or written.

## What the owner must approve (in this order)

1. **Deploy** the branch to the VPS. Paper mode, so any time is fine. Avoid job minutes; the new jobs are at 08:20 and every minute 09:15–15:30, and both are idle while OFF.
2. **Run the backfill on the VPS.** First run the dry run, which fetches and writes nothing:
   `python -m research.fall_risk backfill`
   Then, with the owner's yes, run `python -m research.fall_risk backfill --apply`.
   - It adds 10 years of Yahoo daily closes for 20 series, about 50,000 rows. These are the 17 global tickers plus US VIX, India VIX and Nifty 50.
   - Rows go into `global_market_history` only. Days already stored are overwritten with Yahoo's close.
   - Side effect: `research/market_pulse`'s global-cue model goes from INSUFFICIENT to OK, so the W39 page and the 08:45/09:05 cue rows get its estimate.
   - No trading code reads this table.
3. **Check** with `python -m research.fall_risk status`. It should report `"status": "OK"`, an AUC near 0.70, and about 2,000 out-of-sample mornings.
4. **Turn it on** with `python -m research.fall_risk setting on --ack`. To turn it off, run `setting off`, which needs no ack.

On the VPS, run each command as bkesari, with the service's environment (see the 11 Dec restructure note).

## Limits

- High means "1 in 4 such mornings fell", not "it will fall". The study found the direction after the open is a coin toss, and buying puts at 09:15 on a High morning lost money once decay was charged.
- The calm/panic label uses VIX's move so far in the day. The study's split used the VIX move at the close.
- The data comes from Yahoo. A stale input (a series older than 7 days, or a missing Nifty or India VIX close for the previous session) shows "—" and the reason instead of a band.
