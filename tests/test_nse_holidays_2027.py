"""NSE's 2027 holidays (circular NSE/CMTR/78111, 22 Dec 2026) close the market; ordinary weekdays stay open."""
from datetime import date

from utils.trading_calendar import NSE_HOLIDAYS, NSE_MUHURAT_SESSIONS, is_trading_day

WEEKDAY_HOLIDAYS_2027 = [
    date(2027, 1, 26), date(2027, 3, 10), date(2027, 3, 22), date(2027, 3, 26), date(2027, 4, 14),
    date(2027, 4, 15), date(2027, 4, 19), date(2027, 5, 17), date(2027, 6, 16), date(2027, 10, 29),
]


def test_every_2027_weekday_holiday_is_closed():
    for d in WEEKDAY_HOLIDAYS_2027:
        assert d.weekday() < 5
        assert not is_trading_day(d), d


def test_an_ordinary_2027_weekday_is_open():
    assert is_trading_day(date(2027, 1, 27))   # Wednesday after Republic Day


def test_2027_has_all_19_nse_dates():
    assert len({d for d in NSE_HOLIDAYS if d.year == 2027}) == 19


def test_every_muhurat_session_is_on_a_closed_day():
    for d in NSE_MUHURAT_SESSIONS:
        assert d.weekday() >= 5 or d in NSE_HOLIDAYS, d
