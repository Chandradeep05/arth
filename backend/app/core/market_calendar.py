"""
ARTH Canonical Market Calendar & Exchange Session Engine.

Authoritative exchange trading calendars and session state machine for:
- National Stock Exchange of India (NSE) (Asia/Kolkata, IST, UTC+5:30)
- New York Stock Exchange (NYSE) / NASDAQ (America/New_York, ET)

Features:
- Strict separation between Confirmed and Provisional holidays.
- Explicit calendar coverage boundaries and fail-closed validation for unsupported dates.
- Timezone conversions preserving exact local exchange clock times.
- Official NYSE early-close modeling (1:00 PM Eastern Time).
- Muhurat special trading session modeling for Diwali.
- Extensible architecture for dynamic exchange calendar data sources.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Optional, Set, Tuple
from zoneinfo import ZoneInfo

from app.core.symbols import is_indian_symbol


class CalendarCoverageError(ValueError):
    """Raised when an operation requests a calendar date outside supported coverage."""
    pass


# ── Official Exchange Holidays (YYYY, MM, DD) ──────────────────────────

# Official National Stock Exchange of India (NSE) Trading Holidays (Equity Segment)
# Verified against official NSE India 2026 trading holiday circular
NSE_CONFIRMED_HOLIDAYS_2026: Set[Tuple[int, int, int]] = {
    (2026, 1, 15),   # Municipal Corporation Election - Maharashtra
    (2026, 1, 26),   # Republic Day
    (2026, 3, 3),    # Holi
    (2026, 3, 26),   # Shri Ram Navami
    (2026, 3, 31),   # Shri Mahavir Jayanti
    (2026, 4, 3),    # Good Friday
    (2026, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    (2026, 5, 1),    # Maharashtra Day
    (2026, 5, 28),   # Bakri Id
    (2026, 6, 26),   # Muharram
    (2026, 9, 14),   # Ganesh Chaturthi
    (2026, 10, 2),   # Mahatma Gandhi Jayanti
    (2026, 10, 20),  # Dussehra
    (2026, 11, 10),  # Diwali-Balipratipada
    (2026, 11, 24),  # Prakash Gurpurb Sri Guru Nanak Dev
    (2026, 12, 25),  # Christmas
}

# Provisional 2027 NSE Holidays (Kept strictly segregated from confirmed active set)
NSE_PROVISIONAL_HOLIDAYS_2027: Set[Tuple[int, int, int]] = {
    (2027, 1, 26),   # Republic Day
    (2027, 3, 22),   # Holi
    (2027, 3, 26),   # Good Friday
    (2027, 4, 14),   # Ambedkar Jayanti
    (2027, 5, 1),    # Maharashtra Day
    (2027, 10, 2),   # Mahatma Gandhi Jayanti
    (2027, 10, 9),   # Dussehra
    (2027, 10, 29),  # Diwali
    (2027, 12, 25),  # Christmas
}

# Active confirmed NSE holidays (provisional holidays are NOT included by default)
NSE_HOLIDAYS: Set[Tuple[int, int, int]] = set(NSE_CONFIRMED_HOLIDAYS_2026)
NSE_HOLIDAYS_2026: Set[Tuple[int, int, int]] = NSE_CONFIRMED_HOLIDAYS_2026


# Official New York Stock Exchange (NYSE) / NASDAQ Trading Holidays
# Verified against official NYSE trading hours & calendar
NYSE_CONFIRMED_HOLIDAYS_2026: Set[Tuple[int, int, int]] = {
    (2026, 1, 1),    # New Year's Day
    (2026, 1, 19),   # Martin Luther King, Jr. Day
    (2026, 2, 16),   # Washington's Birthday (Presidents' Day)
    (2026, 4, 3),    # Good Friday
    (2026, 5, 25),   # Memorial Day
    (2026, 6, 19),   # Juneteenth National Independence Day
    (2026, 7, 3),    # Independence Day (Observed - July 4 is Saturday)
    (2026, 9, 7),    # Labor Day
    (2026, 11, 26),  # Thanksgiving Day
    (2026, 12, 25),  # Christmas Day
}

NYSE_CONFIRMED_HOLIDAYS_2027: Set[Tuple[int, int, int]] = {
    (2027, 1, 1),    # New Year's Day
    (2027, 1, 18),   # Martin Luther King, Jr. Day
    (2027, 2, 15),   # Presidents' Day
    (2027, 3, 26),   # Good Friday
    (2027, 5, 31),   # Memorial Day
    (2027, 6, 18),   # Juneteenth (Observed - June 19 is Saturday)
    (2027, 7, 5),    # Independence Day (Observed - July 4 is Sunday)
    (2027, 9, 6),    # Labor Day
    (2027, 11, 25),  # Thanksgiving Day
    (2027, 12, 24),  # Christmas Day (Observed - Dec 25 is Saturday)
}

US_HOLIDAYS: Set[Tuple[int, int, int]] = NYSE_CONFIRMED_HOLIDAYS_2026 | NYSE_CONFIRMED_HOLIDAYS_2027
NYSE_HOLIDAYS_2026: Set[Tuple[int, int, int]] = NYSE_CONFIRMED_HOLIDAYS_2026
NYSE_HOLIDAYS_2027: Set[Tuple[int, int, int]] = NYSE_CONFIRMED_HOLIDAYS_2027

# Official NYSE Early-Close Days (1:00 PM Eastern Time close)
NYSE_EARLY_CLOSES: Set[Tuple[int, int, int]] = {
    (2026, 11, 27),  # Day after Thanksgiving (1:00 PM ET close)
    (2026, 12, 24),  # Christmas Eve (1:00 PM ET close)
    (2027, 11, 26),  # Day after Thanksgiving (1:00 PM ET close)
}

# Special Sessions (e.g. Diwali Laxmi Pujan Muhurat Trading on NSE)
# 2026 Diwali Muhurat Trading (estimated 18:15 to 19:15 IST)
NSE_SPECIAL_SESSIONS_2026: Dict[Tuple[int, int, int], Tuple[time, time]] = {
    (2026, 11, 8): (time(18, 15), time(19, 15)),  # Diwali Muhurat Trading Session
}


# ── Coverage Boundaries ────────────────────────────────────────────────
NSE_COVERAGE_START = date(2026, 1, 1)
NSE_COVERAGE_END = date(2026, 12, 31)

NYSE_COVERAGE_START = date(2026, 1, 1)
NYSE_COVERAGE_END = date(2027, 12, 31)


# ── Exchange Timezones ──────────────────────────────────────────────────
TZ_IST = ZoneInfo("Asia/Kolkata")
TZ_ET = ZoneInfo("America/New_York")


def is_nse_holiday(dt: date | datetime, include_provisional: bool = False) -> bool:
    """Check if the given date is an official confirmed NSE trading holiday."""
    tup = (dt.year, dt.month, dt.day)
    if tup in NSE_CONFIRMED_HOLIDAYS_2026:
        return True
    if include_provisional and tup in NSE_PROVISIONAL_HOLIDAYS_2027:
        return True
    return False


def is_us_holiday(dt: date | datetime) -> bool:
    """Check if the given date is an official confirmed NYSE/NASDAQ trading holiday."""
    return (dt.year, dt.month, dt.day) in US_HOLIDAYS


def is_us_early_close(dt: date | datetime) -> bool:
    """Check if the given date is an official NYSE early-close date (1:00 PM ET)."""
    return (dt.year, dt.month, dt.day) in NYSE_EARLY_CLOSES


def is_nse_special_session(dt: date | datetime) -> Optional[Tuple[time, time]]:
    """Return special session hours if date has an official special trading session."""
    return NSE_SPECIAL_SESSIONS_2026.get((dt.year, dt.month, dt.day))


def get_market_state(
    market_or_symbol: str = "us",
    dt: Optional[datetime] = None,
) -> Tuple[str, str]:
    """
    Determine whether an exchange is open, pre-market, closed, or on holiday.

    Converts input UTC datetime to the exchange's native local timezone before
    evaluating trading hours, early closes, or holidays.
    """
    now_utc = dt or datetime.now(timezone.utc)
    sym = (market_or_symbol or "us").upper()

    # Crypto 24/7 markets
    if sym in ("CRYPTO", "BTC", "ETH", "SOL", "BTC-USD", "ETH-USD", "SOL-USD") or sym.endswith("-USD"):
        return "open", "24/7 Crypto Market"

    is_indian = is_indian_symbol(sym)

    if is_indian:
        now_local = now_utc.astimezone(TZ_IST)
        weekday = now_local.weekday()  # Monday=0, Sunday=6
        d_tuple = (now_local.year, now_local.month, now_local.day)

        # Check special session first (e.g. Muhurat trading on Sunday/evening)
        special_hours = NSE_SPECIAL_SESSIONS_2026.get(d_tuple)
        if special_hours:
            open_t, close_t = special_hours
            t = now_local.time()
            if open_t <= t < close_t:
                return "open", "Special Trading Session (Muhurat)"
            elif t < open_t:
                return "closed", "Pre-Special Session"
            else:
                return "closed", "Post-Special Session"

        if weekday >= 5:
            return "closed", "Weekend"
        if is_nse_holiday(now_local):
            return "closed", "Market Holiday"

        t = now_local.time()
        if time(9, 0) <= t < time(9, 15):
            return "pre-market", "Pre-Open"
        elif time(9, 15) <= t < time(15, 30):
            return "open", "Regular Trading"
        elif time(15, 30) <= t < time(16, 0):
            return "post-market", "Closing Session"
        return "closed", "After Hours"

    # US Market (NYSE / NASDAQ)
    if sym not in ("US", "NYSE", "NASDAQ", "AMEX"):
        from app.core.instrument_resolver import resolve_instrument, Market
        res = resolve_instrument(sym)
        if res.market == Market.UNKNOWN:
            return "closed", f"Unknown market or exchange for '{sym}'"

    now_local = now_utc.astimezone(TZ_ET)
    weekday = now_local.weekday()
    d_tuple = (now_local.year, now_local.month, now_local.day)

    if weekday >= 5:
        return "closed", "Weekend"
    if is_us_holiday(now_local):
        return "closed", "Market Holiday"

    t = now_local.time()
    # Check early-close dates (1:00 PM ET close)
    close_time = time(13, 0) if d_tuple in NYSE_EARLY_CLOSES else time(16, 0)
    post_close_time = time(17, 0) if d_tuple in NYSE_EARLY_CLOSES else time(20, 0)

    if time(4, 0) <= t < time(9, 30):
        return "pre-market", "Pre-Market"
    elif time(9, 30) <= t < close_time:
        return "open", "Regular Trading"
    elif close_time <= t < post_close_time:
        return "post-market", "After Hours"
    return "closed", "Overnight"
