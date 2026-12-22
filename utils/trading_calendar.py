"""ATIP — NSE Trading Calendar

Lets pipelines know whether "today" is an actual NSE trading day, so they
stop repeatedly requesting a Bhavcopy that will never exist on weekends
and holidays, and instead fall back to the last working day's data.

NSE_HOLIDAYS holds NSE's official Capital Market (equity) trading holidays,
taken verbatim from NSE's own API (https://www.nseindia.com/api/holiday-master?
type=trading, "CM" segment) on 2026-09-18. Festival holidays move every year on
the lunar calendar, so this set must be refreshed each year from that endpoint
or the circular at https://www.nseindia.com/resources/exchange-communication-holidays

Why it matters: the list used to hold only the four fixed-date holidays, with a
TODO for the rest. Ganesh Chaturthi (2026-09-14) was therefore treated as a
trading day, and the post-market pipeline scored it -- producing four BUY
signals for a day NSE was closed, computed on prices five days stale. The
post-market pipeline now also refuses to score any day with no EOD prices
(see pipeline/scheduler.py), so a holiday missing from this list degrades to
"skipped, with a log line" rather than "phantom signals" -- but keep it current.
"""
from datetime import date, timedelta, datetime, time as _time

NSE_HOLIDAYS = {
    # 2025 — NSE CM segment, from 2025-01-27 (where prices_daily starts). Each
    # date verified on 2026-09-21 against NSE's Bhavcopy archive, which serves a
    # file only for a trading session (every one below returned 404). Without
    # these, every 2025 holiday read as a trading day -- and the pre-2026-09-08
    # UTC date shift had left a copy of the next session's bar on each weekday
    # holiday, which nothing could then recognise as out of place.
    date(2025, 2, 26),   # Mahashivratri
    date(2025, 3, 14),   # Holi
    date(2025, 3, 31),   # Id-Ul-Fitr (Ramadan Eid)
    date(2025, 4, 10),   # Shri Mahavir Jayanti
    date(2025, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    date(2025, 4, 18),   # Good Friday
    date(2025, 5, 1),    # Maharashtra Day
    date(2025, 8, 15),   # Independence Day
    date(2025, 8, 27),   # Ganesh Chaturthi
    date(2025, 10, 2),   # Mahatma Gandhi Jayanti / Dussehra
    date(2025, 10, 22),  # Diwali-Balipratipada
    date(2025, 11, 5),   # Prakash Gurpurb Sri Guru Nanak Dev
    date(2025, 12, 25),  # Christmas
    # (2025-10-21, Diwali Laxmi Pujan, is NOT here: NSE held the Muhurat
    #  session and published a Bhavcopy for it.)

    # 2026 — NSE CM segment, official (holiday-master API, fetched 2026-09-18).
    # Weekend entries are kept for completeness; weekday logic skips them anyway.
    date(2026, 1, 15),   # Municipal Corporation Election - Maharashtra
    date(2026, 1, 26),   # Republic Day
    date(2026, 2, 15),   # Mahashivratri (Sunday)
    date(2026, 3, 3),    # Holi
    date(2026, 3, 21),   # Id-Ul-Fitr (Ramadan Eid) (Saturday)
    date(2026, 3, 26),   # Shri Ram Navami
    date(2026, 3, 31),   # Shri Mahavir Jayanti
    date(2026, 4, 3),    # Good Friday
    date(2026, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    date(2026, 5, 1),    # Maharashtra Day
    date(2026, 5, 28),   # Bakri Id
    date(2026, 6, 26),   # Muharram
    date(2026, 8, 15),   # Independence Day (Saturday)
    date(2026, 9, 14),   # Ganesh Chaturthi
    date(2026, 10, 2),   # Mahatma Gandhi Jayanti
    date(2026, 10, 20),  # Dussehra
    date(2026, 11, 8),   # Diwali Laxmi Pujan (Sunday; Muhurat session is special)
    date(2026, 11, 10),  # Diwali-Balipratipada
    date(2026, 11, 24),  # Prakash Gurpurb Sri Guru Nanak Dev
    date(2026, 12, 25),  # Christmas

    # 2027 — NSE CM segment, official: NSE circular NSE/CMTR/78111 (Ref. 173/2026)
    # dated 2026-12-22, read 2026-12-22 (10 weekday + 9 Saturday/Sunday holidays).
    date(2027, 1, 26),   # Republic Day
    date(2027, 3, 6),    # Mahashivratri (Saturday)
    date(2027, 3, 10),   # Id-Ul-Fitr (Ramadan Eid)
    date(2027, 3, 22),   # Holi
    date(2027, 3, 26),   # Good Friday
    date(2027, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    date(2027, 4, 15),   # Shri Ram Navami
    date(2027, 4, 19),   # Shri Mahavir Jayanti
    date(2027, 5, 1),    # Maharashtra Day (Saturday)
    date(2027, 5, 17),   # Bakri Id
    date(2027, 6, 16),   # Muharram
    date(2027, 8, 15),   # Independence Day (Sunday)
    date(2027, 9, 4),    # Ganesh Chaturthi (Saturday)
    date(2027, 10, 2),   # Mahatma Gandhi Jayanti (Saturday)
    date(2027, 10, 9),   # Dussehra (Saturday)
    date(2027, 10, 29),  # Diwali Laxmi Pujan (Friday; Muhurat session is special)
    date(2027, 10, 30),  # Diwali-Balipratipada (Saturday)
    date(2027, 11, 14),  # Prakash Gurpurb Sri Guru Nanak Dev (Sunday)
    date(2027, 12, 25),  # Christmas (Saturday)
}


def calendar_gap(today: date | None = None) -> str | None:
    """None while NSE_HOLIDAYS covers this year (and, from December, next year); else what is missing. Review 3 Nov
    2026 (pipeline H1): the list then ended at 2026-12-25 (2027 added 22 Dec 2026; it now ends at 2027-12-25), so a
    missing year makes its holidays (e.g. Republic Day) read as trading days --
    intraday polling, paper matching, SIP orders and a "missed post-market" alarm on a closed market. NSE publishes
    the next year's list each December; this only says it is missing, it never guesses the dates."""
    today = today or date.today()
    years = {d.year for d in NSE_HOLIDAYS}
    if today.year not in years:
        return f"no NSE holidays listed for {today.year}: every weekday reads as a trading day"
    if today.month == 12 and today.year + 1 not in years:
        return f"no NSE holidays listed for {today.year + 1} yet: add NSE's circular before 1 Jan"
    return None


# Weekend days on which NSE nonetheless held a full session -- both Union
# Budget days, each confirmed by a Bhavcopy in NSE's archive. Treating them as
# closed would mark two days of real prices as non-session data, and a cleanup
# keyed on is_trading_day() would delete them.
NSE_SPECIAL_SESSIONS = {
    date(2025, 2, 1),    # Union Budget (Saturday)
    date(2026, 2, 1),    # Union Budget (Sunday)
}

# Muhurat sessions held on a day NSE_HOLIDAYS closes (a weekend or a holiday):
# a one-hour evening session with a real Bhavcopy. Their bars stay in
# prices_daily (the 2026-11-08 ones were filled on purpose on 16 Nov 2026), but
# the day is still not a session: is_trading_day() stays False, so nothing
# scores it or counts it as a bar day. Only data.quality reads this set, so it
# does not report those bars as dated on a non-trading day. (2025-10-21's
# Muhurat fell on a working day that is not a holiday, so it is a session.)
NSE_MUHURAT_SESSIONS = {
    date(2026, 11, 8),   # Diwali Laxmi Pujan (Sunday)
    date(2027, 10, 29),  # Diwali Laxmi Pujan (Friday holiday; NSE/CMTR/78111, timings to be notified)
}


def is_trading_day(d: date) -> bool:
    """Mon–Fri and not an NSE holiday, or a special weekend session."""
    if isinstance(d, datetime):
        d = d.date()
    elif isinstance(d, str):
        d = date.fromisoformat(d[:10])
    if d in NSE_SPECIAL_SESSIONS:
        return True
    return d.weekday() < 5 and d not in NSE_HOLIDAYS


def last_trading_day(d: date = None) -> date:
    """Walk backward from d (default: today) to the most recent trading day."""
    if d is None:
        d = date.today()
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


# Which DAY post-market should target: after 16:00 the session (closed 15:30)
# is over, so "today" is the day to process. This is NOT when the data exists:
# NSE's CM Bhavcopy carries Last-Modified 11:03 GMT = 16:33 IST, and Dhan's
# daily-history endpoint does not return a day's bar until the next day. The
# old comment here claimed Bhavcopy was "typically out by" 16:00, and the
# scheduler ran at 16:05 on that belief -- every attempt 404'd, and from
# 2026-09-10 every day was scored on the previous day's closes. The scheduler
# now runs post-market at 16:45 and re-checks at 18:30.
POSTMARKET_CUTOFF = _time(16, 0)


def postmarket_target_date(now: datetime = None) -> date:
    """
    Which trading day's post-market (EOD) data should be downloaded right now.

    - Today is a trading day AND it's 4:00 PM IST or later
        -> today's EOD data should be published; target today.
    - Today is a trading day but it's before 4:00 PM IST
        -> today's EOD data isn't out yet; target the previous trading day.
    - Today isn't a trading day at all (weekend/holiday)
        -> target the previous trading day.
    """
    now = now or datetime.now()
    today = now.date()
    if is_trading_day(today) and now.time() >= POSTMARKET_CUTOFF:
        return today
    return last_trading_day(today - timedelta(days=1))


def sessions_until(d, end) -> int:
    """NSE trading sessions after d up to and including end; 0 when end <= d. W40: the
    sessions left to a futures expiry (the roll window of backtest/futures.py and of the
    paper book's auto-roll, execution/futures_paper.py) -- 0 on the expiry day itself."""
    d = d if isinstance(d, date) and not isinstance(d, datetime) else date.fromisoformat(str(d)[:10])
    end = end if isinstance(end, date) and not isinstance(end, datetime) else date.fromisoformat(str(end)[:10])
    return _sessions_until(d, end)


_SESSIONS_CACHE = {}


def _sessions_until(d: date, end: date) -> int:
    key = (d, end)
    if key not in _SESSIONS_CACHE:
        n, x = 0, d + timedelta(days=1)
        while x <= end:
            if is_trading_day(x):
                n += 1
            x += timedelta(days=1)
        if len(_SESSIONS_CACHE) > 20000:
            _SESSIONS_CACHE.clear()
        _SESSIONS_CACHE[key] = n
    return _SESSIONS_CACHE[key]
