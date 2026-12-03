"""
ARTH Canonical Market Calendar & Exchange Session Engine.

Authoritative exchange trading calendars and session state machine for:
- National Stock Exchange of India (NSE) — Asia/Kolkata (IST, UTC+5:30)
- Bombay Stock Exchange of India (BSE) — Asia/Kolkata (IST, UTC+5:30)
- New York Stock Exchange (NYSE) — America/New_York (ET)
- NASDAQ Stock Market (NASDAQ) — America/New_York (ET)
- Crypto 24/7 assets — UTC

Features:
- Explicitly verified historical coverage for 2024–2026 (NSE/BSE) and 2024–2027 (NYSE/NASDAQ).
- Distinct per-exchange specifications (NSE, BSE, NYSE, NASDAQ) with timezone, source,
  and coverage bounds rather than conflating exchanges silently.
- Strict separation between Confirmed and Provisional holidays.
- Fail-closed behavior outside verified coverage: never fabricates OPEN/CLOSED via
  weekday-only fallback; reports MarketStatus.UNKNOWN cleanly.
- Verified special trading sessions (Muhurat, Budget Day weekend sessions, DR live drills)
  and official NYSE/NASDAQ early-close days (1:00 PM ET).
- Injectable clock support for deterministic testing without system time mutation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Callable, Dict, FrozenSet, Mapping, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from app.core.symbols import is_indian_symbol


class CalendarCoverageError(ValueError):
    """Raised when an operation requests a calendar date outside supported verified coverage."""
    pass


class MarketStatus(str, Enum):
    """Canonical exchange market status (strictly decoupled from data freshness)."""
    PRE_MARKET = "PRE_MARKET"
    OPEN = "OPEN"
    SPECIAL_SESSION = "SPECIAL_SESSION"
    CLOSED = "CLOSED"
    POST_MARKET = "POST_MARKET"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ExchangeCalendarSpec:
    """Explicit, immutable verified schedule specification for a single exchange."""
    exchange: str
    timezone_name: str
    coverage_start: date
    coverage_end: date
    source: str
    verification_status: str
    regular_open: time
    regular_close: time
    pre_open_start: time
    post_close_end: time
    confirmed_holidays: FrozenSet[Tuple[int, int, int]]
    provisional_holidays: FrozenSet[Tuple[int, int, int]]
    early_closes: Mapping[Tuple[int, int, int], Tuple[time, time]]
    special_sessions: Mapping[Tuple[int, int, int], Tuple[time, time, str]]


@dataclass(frozen=True)
class MarketStatusResult:
    """Structured market status snapshot derived exclusively from exchange calendar & clock."""
    status: MarketStatus
    legacy_state: str  # "open", "closed", "pre-market", "post-market", "unknown"
    label: str
    exchange: str
    timezone: str
    as_of_utc: datetime
    is_special_session: bool = False
    is_early_close: bool = False
    calendar_coverage_verified: bool = True
    session_open_local: Optional[datetime] = None
    session_close_local: Optional[datetime] = None


# ── Official Exchange Holidays (YYYY, MM, DD) ──────────────────────────

# Official NSE / BSE Equity Segment Holidays — 2024
# Verified against NSE Circulars NSE/CMTR/59722, 60338, 61518, 154/2024, 64628
# and Upstox /v2/market/holidays/{date} historical endpoints.
# Note: 2024-04-01 (Annual Bank Closing) is a SETTLEMENT_HOLIDAY; equity markets remained OPEN.
# Note: 2024-11-01 (Diwali Laxmi Pujan) conducted a special Muhurat trading session (18:00–19:00 IST).
NSE_CONFIRMED_HOLIDAYS_2024: Set[Tuple[int, int, int]] = {
    (2024, 1, 22),   # Ram Temple Pran Pratishtha (NSE/CMTR/60338)
    (2024, 1, 26),   # Republic Day
    (2024, 3, 8),    # Mahashivratri
    (2024, 3, 25),   # Holi
    (2024, 3, 29),   # Good Friday
    (2024, 4, 11),   # Id-Ul-Fitr (Ramadan Eid)
    (2024, 4, 17),   # Shri Ram Navami
    (2024, 5, 1),    # Maharashtra Day
    (2024, 5, 20),   # General Parliamentary Elections (Mumbai Phase, NSE/CMTR/61518)
    (2024, 6, 17),   # Bakri Id
    (2024, 7, 17),   # Muharram
    (2024, 8, 15),   # Independence Day
    (2024, 10, 2),   # Mahatma Gandhi Jayanti
    (2024, 11, 15),  # Guru Nanak Jayanti
    (2024, 11, 20),  # Maharashtra Assembly Elections (Circular 154/2024)
    (2024, 12, 25),  # Christmas
}

# Official NSE / BSE Equity Segment Holidays — 2025
# Verified against NSE Circulars NSE/CMTR/65587 & 70319 + Upstox historical endpoints.
# Note: 2025-10-21 (Diwali Laxmi Pujan) conducted a special afternoon Muhurat session (13:45–14:45 IST).
NSE_CONFIRMED_HOLIDAYS_2025: Set[Tuple[int, int, int]] = {
    (2025, 2, 26),   # Mahashivratri
    (2025, 3, 14),   # Holi
    (2025, 3, 31),   # Id-Ul-Fitr (Ramadan Eid)
    (2025, 4, 10),   # Shri Mahavir Jayanti
    (2025, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    (2025, 4, 18),   # Good Friday
    (2025, 5, 1),    # Maharashtra Day
    (2025, 8, 15),   # Independence Day
    (2025, 8, 27),   # Ganesh Chaturthi
    (2025, 10, 2),   # Mahatma Gandhi Jayanti / Dussehra
    (2025, 10, 22),  # Diwali-Balipratipada
    (2025, 11, 5),   # Prakash Gurpurb Sri Guru Nanak Dev
    (2025, 12, 25),  # Christmas
}

# Official National Stock Exchange of India (NSE) Trading Holidays — 2026
# Verified against official NSE Circular 172/2025 (NSE/CMTR/71775) + Upstox /v2/market/holidays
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

# Active confirmed NSE & BSE Equity Holidays (2024–2026)
NSE_CONFIRMED_HOLIDAYS: Set[Tuple[int, int, int]] = (
    NSE_CONFIRMED_HOLIDAYS_2024
    | NSE_CONFIRMED_HOLIDAYS_2025
    | NSE_CONFIRMED_HOLIDAYS_2026
)
BSE_CONFIRMED_HOLIDAYS: Set[Tuple[int, int, int]] = set(NSE_CONFIRMED_HOLIDAYS)

# Compatibility aliases preserved for existing callers & tests
NSE_HOLIDAYS: Set[Tuple[int, int, int]] = set(NSE_CONFIRMED_HOLIDAYS)
NSE_HOLIDAYS_2024: Set[Tuple[int, int, int]] = NSE_CONFIRMED_HOLIDAYS_2024
NSE_HOLIDAYS_2025: Set[Tuple[int, int, int]] = NSE_CONFIRMED_HOLIDAYS_2025
NSE_HOLIDAYS_2026: Set[Tuple[int, int, int]] = NSE_CONFIRMED_HOLIDAYS_2026

# Special Sessions on NSE / BSE (IST local clock times)
# Each entry maps (Y, M, D) -> (open_time, close_time, session_label)
NSE_SPECIAL_SESSION_DETAILS: Dict[Tuple[int, int, int], Tuple[time, time, str]] = {
    # 2024
    (2024, 1, 20):  (time(9, 15), time(15, 30), "Special Live Trading Session"),
    (2024, 3, 2):   (time(9, 15), time(12, 30), "Special DR Trading Session"),
    (2024, 5, 18):  (time(9, 15), time(12, 30), "Special DR Trading Session"),
    (2024, 11, 1):  (time(18, 0), time(19, 0),  "Special Trading Session (Muhurat)"),
    # 2025
    (2025, 2, 1):   (time(9, 15), time(15, 30), "Budget Day Special Session"),
    (2025, 10, 21): (time(13, 45), time(14, 45), "Special Trading Session (Muhurat)"),
    # 2026 (2026-11-08 corrected from stale 18:15-19:15 estimate to official 14:20-15:30 IST)
    (2026, 2, 1):   (time(9, 15), time(15, 30), "Budget Day Special Session"),
    (2026, 11, 8):  (time(14, 20), time(15, 30), "Special Trading Session (Muhurat)"),
}
BSE_SPECIAL_SESSION_DETAILS: Dict[Tuple[int, int, int], Tuple[time, time, str]] = dict(
    NSE_SPECIAL_SESSION_DETAILS
)

# Backwards-compatible tuple views (open_t, close_t)
NSE_SPECIAL_SESSIONS_2024: Dict[Tuple[int, int, int], Tuple[time, time]] = {
    k: (v[0], v[1]) for k, v in NSE_SPECIAL_SESSION_DETAILS.items() if k[0] == 2024
}
NSE_SPECIAL_SESSIONS_2025: Dict[Tuple[int, int, int], Tuple[time, time]] = {
    k: (v[0], v[1]) for k, v in NSE_SPECIAL_SESSION_DETAILS.items() if k[0] == 2025
}
NSE_SPECIAL_SESSIONS_2026: Dict[Tuple[int, int, int], Tuple[time, time]] = {
    k: (v[0], v[1]) for k, v in NSE_SPECIAL_SESSION_DETAILS.items() if k[0] == 2026
}


# Official New York Stock Exchange (NYSE) & NASDAQ Trading Holidays (2024–2027)
# Verified against official NYSE & NASDAQ holiday/early-close schedules
NYSE_CONFIRMED_HOLIDAYS_2024: Set[Tuple[int, int, int]] = {
    (2024, 1, 1),    # New Year's Day
    (2024, 1, 15),   # Martin Luther King, Jr. Day
    (2024, 2, 19),   # Washington's Birthday (Presidents' Day)
    (2024, 3, 29),   # Good Friday
    (2024, 5, 27),   # Memorial Day
    (2024, 6, 19),   # Juneteenth National Independence Day
    (2024, 7, 4),    # Independence Day
    (2024, 9, 2),    # Labor Day
    (2024, 11, 28),  # Thanksgiving Day
    (2024, 12, 25),  # Christmas Day
}

NYSE_CONFIRMED_HOLIDAYS_2025: Set[Tuple[int, int, int]] = {
    (2025, 1, 1),    # New Year's Day
    (2025, 1, 9),    # National Day of Mourning for President Jimmy Carter
    (2025, 1, 20),   # Martin Luther King, Jr. Day
    (2025, 2, 17),   # Washington's Birthday (Presidents' Day)
    (2025, 4, 18),   # Good Friday
    (2025, 5, 26),   # Memorial Day
    (2025, 6, 19),   # Juneteenth National Independence Day
    (2025, 7, 4),    # Independence Day
    (2025, 9, 1),    # Labor Day
    (2025, 11, 27),  # Thanksgiving Day
    (2025, 12, 25),  # Christmas Day
}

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

US_HOLIDAYS: Set[Tuple[int, int, int]] = (
    NYSE_CONFIRMED_HOLIDAYS_2024
    | NYSE_CONFIRMED_HOLIDAYS_2025
    | NYSE_CONFIRMED_HOLIDAYS_2026
    | NYSE_CONFIRMED_HOLIDAYS_2027
)
NASDAQ_CONFIRMED_HOLIDAYS: Set[Tuple[int, int, int]] = set(US_HOLIDAYS)
NYSE_HOLIDAYS_2024: Set[Tuple[int, int, int]] = NYSE_CONFIRMED_HOLIDAYS_2024
NYSE_HOLIDAYS_2025: Set[Tuple[int, int, int]] = NYSE_CONFIRMED_HOLIDAYS_2025
NYSE_HOLIDAYS_2026: Set[Tuple[int, int, int]] = NYSE_CONFIRMED_HOLIDAYS_2026
NYSE_HOLIDAYS_2027: Set[Tuple[int, int, int]] = NYSE_CONFIRMED_HOLIDAYS_2027

# Official NYSE / NASDAQ Early-Close Days (1:00 PM Eastern Time cash equity close)
NYSE_EARLY_CLOSES: Set[Tuple[int, int, int]] = {
    # 2024
    (2024, 7, 3),    # Day before Independence Day (1:00 PM ET)
    (2024, 11, 29),  # Day after Thanksgiving (1:00 PM ET)
    (2024, 12, 24),  # Christmas Eve (1:00 PM ET)
    # 2025
    (2025, 7, 3),    # Day before Independence Day (1:00 PM ET)
    (2025, 11, 28),  # Day after Thanksgiving (1:00 PM ET)
    (2025, 12, 24),  # Christmas Eve (1:00 PM ET)
    # 2026
    (2026, 11, 27),  # Day after Thanksgiving (1:00 PM ET)
    (2026, 12, 24),  # Christmas Eve (1:00 PM ET)
    # 2027
    (2027, 11, 26),  # Day after Thanksgiving (1:00 PM ET)
}
NASDAQ_EARLY_CLOSES: Set[Tuple[int, int, int]] = set(NYSE_EARLY_CLOSES)
NYSE_EARLY_CLOSE_HOURS: Dict[Tuple[int, int, int], Tuple[time, time]] = {
    d: (time(9, 30), time(13, 0)) for d in NYSE_EARLY_CLOSES
}
NASDAQ_EARLY_CLOSE_HOURS: Dict[Tuple[int, int, int], Tuple[time, time]] = {
    d: (time(9, 30), time(13, 0)) for d in NASDAQ_EARLY_CLOSES
}


# ── Coverage Boundaries ────────────────────────────────────────────────
NSE_COVERAGE_START = date(2024, 1, 1)
NSE_COVERAGE_END = date(2026, 12, 31)

BSE_COVERAGE_START = date(2024, 1, 1)
BSE_COVERAGE_END = date(2026, 12, 31)

NYSE_COVERAGE_START = date(2024, 1, 1)
NYSE_COVERAGE_END = date(2027, 12, 31)

NASDAQ_COVERAGE_START = date(2024, 1, 1)
NASDAQ_COVERAGE_END = date(2027, 12, 31)


# ── Exchange Timezones ──────────────────────────────────────────────────
TZ_IST = ZoneInfo("Asia/Kolkata")
TZ_ET = ZoneInfo("America/New_York")


# ── Distinct Per-Exchange Verified Calendar Specs ──────────────────────
EXCHANGE_CALENDAR_SPECS: Dict[str, ExchangeCalendarSpec] = {
    "NSE": ExchangeCalendarSpec(
        exchange="NSE",
        timezone_name="Asia/Kolkata",
        coverage_start=NSE_COVERAGE_START,
        coverage_end=NSE_COVERAGE_END,
        source="NSE Official Holiday Circulars (2024–2026) + Upstox Indian Schedule Cross-Check",
        verification_status="VERIFIED",
        regular_open=time(9, 15),
        regular_close=time(15, 30),
        pre_open_start=time(9, 0),
        post_close_end=time(16, 0),
        confirmed_holidays=frozenset(NSE_CONFIRMED_HOLIDAYS),
        provisional_holidays=frozenset(NSE_PROVISIONAL_HOLIDAYS_2027),
        early_closes={},
        special_sessions=dict(NSE_SPECIAL_SESSION_DETAILS),
    ),
    "BSE": ExchangeCalendarSpec(
        exchange="BSE",
        timezone_name="Asia/Kolkata",
        coverage_start=BSE_COVERAGE_START,
        coverage_end=BSE_COVERAGE_END,
        source="BSE Official Equity Holiday Notices (2024–2026) + Upstox BSE Cross-Check",
        verification_status="VERIFIED",
        regular_open=time(9, 15),
        regular_close=time(15, 30),
        pre_open_start=time(9, 0),
        post_close_end=time(16, 0),
        confirmed_holidays=frozenset(BSE_CONFIRMED_HOLIDAYS),
        provisional_holidays=frozenset(NSE_PROVISIONAL_HOLIDAYS_2027),
        early_closes={},
        special_sessions=dict(BSE_SPECIAL_SESSION_DETAILS),
    ),
    "NYSE": ExchangeCalendarSpec(
        exchange="NYSE",
        timezone_name="America/New_York",
        coverage_start=NYSE_COVERAGE_START,
        coverage_end=NYSE_COVERAGE_END,
        source="NYSE Group Official Holiday & Early-Close Calendar (2024–2027)",
        verification_status="VERIFIED",
        regular_open=time(9, 30),
        regular_close=time(16, 0),
        pre_open_start=time(4, 0),
        post_close_end=time(20, 0),
        confirmed_holidays=frozenset(US_HOLIDAYS),
        provisional_holidays=frozenset(),
        early_closes=dict(NYSE_EARLY_CLOSE_HOURS),
        special_sessions={},
    ),
    "NASDAQ": ExchangeCalendarSpec(
        exchange="NASDAQ",
        timezone_name="America/New_York",
        coverage_start=NASDAQ_COVERAGE_START,
        coverage_end=NASDAQ_COVERAGE_END,
        source="NASDAQ Official Market Holiday & Early-Close Schedule (2024–2027)",
        verification_status="VERIFIED",
        regular_open=time(9, 30),
        regular_close=time(16, 0),
        pre_open_start=time(4, 0),
        post_close_end=time(20, 0),
        confirmed_holidays=frozenset(NASDAQ_CONFIRMED_HOLIDAYS),
        provisional_holidays=frozenset(),
        early_closes=dict(NASDAQ_EARLY_CLOSE_HOURS),
        special_sessions={},
    ),
}


def get_exchange_spec(exchange: str) -> Optional[ExchangeCalendarSpec]:
    """Return the verified ExchangeCalendarSpec for NSE, BSE, NYSE, or NASDAQ."""
    if not exchange:
        return None
    return EXCHANGE_CALENDAR_SPECS.get(exchange.strip().upper())


def is_nse_holiday(
    dt: date | datetime,
    include_provisional: bool = False,
    exchange: str = "NSE",
) -> bool:
    """Check if the given date is an official confirmed NSE or BSE trading holiday."""
    tup = (dt.year, dt.month, dt.day)
    spec = EXCHANGE_CALENDAR_SPECS.get(exchange.upper(), EXCHANGE_CALENDAR_SPECS["NSE"])
    if tup in spec.confirmed_holidays:
        return True
    if include_provisional and tup in spec.provisional_holidays:
        return True
    return False


def is_us_holiday(dt: date | datetime, exchange: str = "NYSE") -> bool:
    """Check if the given date is an official confirmed NYSE/NASDAQ trading holiday."""
    spec = EXCHANGE_CALENDAR_SPECS.get(exchange.upper(), EXCHANGE_CALENDAR_SPECS["NYSE"])
    return (dt.year, dt.month, dt.day) in spec.confirmed_holidays


def is_us_early_close(dt: date | datetime, exchange: str = "NYSE") -> bool:
    """Check if the given date is an official NYSE/NASDAQ early-close date (1:00 PM ET)."""
    spec = EXCHANGE_CALENDAR_SPECS.get(exchange.upper(), EXCHANGE_CALENDAR_SPECS["NYSE"])
    return (dt.year, dt.month, dt.day) in spec.early_closes


def is_nse_special_session(
    dt: date | datetime,
    exchange: str = "NSE",
) -> Optional[Tuple[time, time]]:
    """Return (open_time, close_time) if date has a verified special Indian trading session."""
    spec = EXCHANGE_CALENDAR_SPECS.get(exchange.upper(), EXCHANGE_CALENDAR_SPECS["NSE"])
    details = spec.special_sessions.get((dt.year, dt.month, dt.day))
    if details is None:
        return None
    return (details[0], details[1])


def _resolve_status_exchange(market_or_symbol: str) -> str:
    """Resolve market string or ticker symbol to NSE, BSE, NYSE, NASDAQ, CRYPTO, or UNKNOWN."""
    sym = (market_or_symbol or "us").strip().upper()
    if not sym:
        return "UNKNOWN"
    if sym in ("CRYPTO", "BTC", "ETH", "SOL", "BTC-USD", "ETH-USD", "SOL-USD") or sym.endswith("-USD"):
        return "CRYPTO"
    if sym in ("BSE",):
        return "BSE"
    if sym in ("NSE", "INDIA", "IN"):
        return "NSE"
    if sym in ("NASDAQ",):
        return "NASDAQ"
    if sym in ("NYSE", "AMEX", "US", "USA"):
        return "NYSE"
    if sym.endswith(".BO"):
        return "BSE"
    if sym.endswith(".NS"):
        return "NSE"

    from app.core.instrument_resolver import AssetClass, Exchange, Market, resolve_instrument
    res = resolve_instrument(sym)
    if res.is_ambiguous and res.raw_symbol.strip().upper() == "HAL":
        return "NSE"  # Preserves Stage 1 bare HAL routing compatibility
    if res.market == Market.UNKNOWN or not res.is_supported:
        return "UNKNOWN"
    if res.asset_class == AssetClass.CRYPTO or res.market == Market.CRYPTO:
        return "CRYPTO"
    if res.exchange == Exchange.BSE:
        return "BSE"
    if res.market == Market.IN or res.exchange == Exchange.NSE or is_indian_symbol(sym):
        return "NSE"
    if res.exchange == Exchange.NASDAQ:
        return "NASDAQ"
    if res.market == Market.US:
        return "NYSE"
    return "UNKNOWN"


def get_detailed_market_status(
    market_or_symbol: str = "us",
    dt: Optional[datetime] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> MarketStatusResult:
    """
    Determine authoritative market session status for a symbol or exchange.

    - Uses Asia/Kolkata (IST) for NSE/BSE and America/New_York (ET, full DST) for NYSE/NASDAQ.
    - Returns MarketStatus.UNKNOWN when symbol/exchange is unsupported OR when the date falls
      outside verified calendar coverage (never falls back to weekday approximation).
    - Separates MarketStatus strictly from data freshness.
    - Supports injectable `clock` or explicit `dt` for deterministic testing.
    """
    raw_now = dt if dt is not None else (clock() if clock is not None else datetime.now(timezone.utc))
    if raw_now.tzinfo is None:
        now_utc = raw_now.replace(tzinfo=timezone.utc)
    else:
        now_utc = raw_now.astimezone(timezone.utc)

    ex = _resolve_status_exchange(market_or_symbol)

    if ex == "CRYPTO":
        return MarketStatusResult(
            status=MarketStatus.OPEN,
            legacy_state="open",
            label="24/7 Crypto Market",
            exchange="CRYPTO",
            timezone="UTC",
            as_of_utc=now_utc,
            calendar_coverage_verified=True,
        )

    spec = EXCHANGE_CALENDAR_SPECS.get(ex)
    if spec is None:
        return MarketStatusResult(
            status=MarketStatus.UNKNOWN,
            legacy_state="unknown",
            label=f"Unknown or unsupported exchange/symbol '{market_or_symbol}'",
            exchange="UNKNOWN",
            timezone="UTC",
            as_of_utc=now_utc,
            calendar_coverage_verified=False,
        )

    tz = ZoneInfo(spec.timezone_name)
    now_local = now_utc.astimezone(tz)
    d_local = now_local.date()

    # Fail-closed coverage enforcement: never fabricate OPEN/CLOSED outside verified dates
    if not (spec.coverage_start <= d_local <= spec.coverage_end):
        return MarketStatusResult(
            status=MarketStatus.UNKNOWN,
            legacy_state="unknown",
            label=(
                f"Calendar coverage unavailable for {spec.exchange} on {d_local.isoformat()} "
                f"(verified window {spec.coverage_start.isoformat()}..{spec.coverage_end.isoformat()})"
            ),
            exchange=spec.exchange,
            timezone=spec.timezone_name,
            as_of_utc=now_utc,
            calendar_coverage_verified=False,
        )

    d_tuple = (d_local.year, d_local.month, d_local.day)
    t_local = now_local.time()

    # Check special trading session first (applies on weekday holidays like Diwali or weekend sessions)
    special = spec.special_sessions.get(d_tuple)
    if special is not None:
        open_t, close_t, session_label = special
        open_local = datetime.combine(d_local, open_t, tzinfo=tz)
        close_local = datetime.combine(d_local, close_t, tzinfo=tz)
        if open_t <= t_local < close_t:
            return MarketStatusResult(
                status=MarketStatus.SPECIAL_SESSION,
                legacy_state="open",
                label=session_label,
                exchange=spec.exchange,
                timezone=spec.timezone_name,
                as_of_utc=now_utc,
                is_special_session=True,
                calendar_coverage_verified=True,
                session_open_local=open_local,
                session_close_local=close_local,
            )
        if t_local < open_t:
            return MarketStatusResult(
                status=MarketStatus.CLOSED,
                legacy_state="closed",
                label="Pre-Special Session",
                exchange=spec.exchange,
                timezone=spec.timezone_name,
                as_of_utc=now_utc,
                is_special_session=True,
                calendar_coverage_verified=True,
                session_open_local=open_local,
                session_close_local=close_local,
            )
        return MarketStatusResult(
            status=MarketStatus.CLOSED,
            legacy_state="closed",
            label="Post-Special Session",
            exchange=spec.exchange,
            timezone=spec.timezone_name,
            as_of_utc=now_utc,
            is_special_session=True,
            calendar_coverage_verified=True,
            session_open_local=open_local,
            session_close_local=close_local,
        )

    # Regular weekend closure
    if now_local.weekday() >= 5:
        return MarketStatusResult(
            status=MarketStatus.CLOSED,
            legacy_state="closed",
            label="Weekend",
            exchange=spec.exchange,
            timezone=spec.timezone_name,
            as_of_utc=now_utc,
            calendar_coverage_verified=True,
        )

    # Confirmed exchange holiday closure
    if d_tuple in spec.confirmed_holidays:
        return MarketStatusResult(
            status=MarketStatus.CLOSED,
            legacy_state="closed",
            label="Market Holiday",
            exchange=spec.exchange,
            timezone=spec.timezone_name,
            as_of_utc=now_utc,
            calendar_coverage_verified=True,
        )

    # Early close vs regular session hours
    early = spec.early_closes.get(d_tuple)
    is_early = early is not None
    open_t, close_t = early if early is not None else (spec.regular_open, spec.regular_close)
    post_close_t = time(17, 0) if (is_early and ex in ("NYSE", "NASDAQ")) else spec.post_close_end
    open_local = datetime.combine(d_local, open_t, tzinfo=tz)
    close_local = datetime.combine(d_local, close_t, tzinfo=tz)

    if spec.pre_open_start <= t_local < open_t:
        return MarketStatusResult(
            status=MarketStatus.PRE_MARKET,
            legacy_state="pre-market",
            label="Pre-Open" if ex in ("NSE", "BSE") else "Pre-Market",
            exchange=spec.exchange,
            timezone=spec.timezone_name,
            as_of_utc=now_utc,
            is_early_close=is_early,
            calendar_coverage_verified=True,
            session_open_local=open_local,
            session_close_local=close_local,
        )
    if open_t <= t_local < close_t:
        return MarketStatusResult(
            status=MarketStatus.OPEN,
            legacy_state="open",
            label="Regular Trading (Early Close)" if is_early else "Regular Trading",
            exchange=spec.exchange,
            timezone=spec.timezone_name,
            as_of_utc=now_utc,
            is_early_close=is_early,
            calendar_coverage_verified=True,
            session_open_local=open_local,
            session_close_local=close_local,
        )
    if close_t <= t_local < post_close_t:
        return MarketStatusResult(
            status=MarketStatus.POST_MARKET,
            legacy_state="post-market",
            label="Closing Session" if ex in ("NSE", "BSE") else "After Hours",
            exchange=spec.exchange,
            timezone=spec.timezone_name,
            as_of_utc=now_utc,
            is_early_close=is_early,
            calendar_coverage_verified=True,
            session_open_local=open_local,
            session_close_local=close_local,
        )

    return MarketStatusResult(
        status=MarketStatus.CLOSED,
        legacy_state="closed",
        label="After Hours" if ex in ("NSE", "BSE") else "Overnight",
        exchange=spec.exchange,
        timezone=spec.timezone_name,
        as_of_utc=now_utc,
        is_early_close=is_early,
        calendar_coverage_verified=True,
        session_open_local=open_local,
        session_close_local=close_local,
    )


def get_market_state(
    market_or_symbol: str = "us",
    dt: Optional[datetime] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> Tuple[str, str]:
    """
    Backwards-compatible market state tuple helper returning (legacy_state, session_label).

    Returns ("unknown", reason) outside verified calendar coverage or for unknown symbols
    instead of fabricating an open/closed state from weekday-only heuristics.
    """
    res = get_detailed_market_status(market_or_symbol=market_or_symbol, dt=dt, clock=clock)
    return res.legacy_state, res.label
