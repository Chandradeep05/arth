"""
ARTH M2 Exit Criteria — Finding 1 Regression Suite:
Exchange Calendars (2024–2026 NSE/BSE/NYSE/NASDAQ), Fail-Closed Bounds,
Special Sessions, DST Transitions, Market Status Separation & Upstox Reconciliation.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo
import pytest

from app.core.exchange_calendar import ExchangeCalendar, exchange_calendar
from app.core.market_calendar import (
    CalendarCoverageError,
    EXCHANGE_CALENDAR_SPECS,
    MarketStatus,
    TZ_ET,
    TZ_IST,
    get_detailed_market_status,
    get_market_state,
)
from app.core.upstox_calendar import (
    CalendarSnapshotStatus,
    parse_upstox_indian_holiday_entry,
    parse_upstox_indian_timing_response,
    reconcile_indian_calendar_records,
)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Per-Exchange Verified Specs & Coverage Bounds (2024–2026+)
# ─────────────────────────────────────────────────────────────────────────────

def test_distinct_exchange_calendar_specs():
    """NSE, BSE, NYSE, and NASDAQ maintain explicit independent specifications."""
    for ex in ("NSE", "BSE", "NYSE", "NASDAQ"):
        assert ex in EXCHANGE_CALENDAR_SPECS
        spec = EXCHANGE_CALENDAR_SPECS[ex]
        assert spec.verification_status == "VERIFIED"
        assert spec.coverage_start == date(2024, 1, 1)

    assert exchange_calendar._resolve_exchange("TCS.BO") == "BSE"
    assert exchange_calendar._resolve_exchange("TCS.NS") == "NSE"
    assert exchange_calendar._resolve_exchange("AAPL") == "NASDAQ"
    assert exchange_calendar._resolve_exchange("JPM") == "NYSE"


def test_fail_closed_defaults_outside_coverage():
    """Financial calendar methods fail closed by default instead of weekday approximation."""
    cal = ExchangeCalendar()
    # Weekday Wednesday 2023-06-14 is outside verified 2024+ coverage
    for method_call in [
        lambda: cal.is_trading_day(date(2023, 6, 14), exchange="NSE"),
        lambda: cal.is_trading_day(date(2023, 6, 14), exchange="NYSE"),
        lambda: cal.get_session_open_close(date(2023, 6, 14), exchange="NSE"),
        lambda: cal.get_session_open_close(date(2023, 6, 14), exchange="NASDAQ"),
        lambda: cal.get_horizon_session(date(2023, 6, 14), 1, exchange="NSE"),
        lambda: cal.get_trading_days(date(2023, 6, 12), date(2023, 6, 16), exchange="BSE"),
    ]:
        with pytest.raises(CalendarCoverageError):
            method_call()


# ─────────────────────────────────────────────────────────────────────────────
# 2. Verified 2024–2026 Special Sessions & Historical Regression Dates
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("d,open_t,close_t", [
    (date(2024, 11, 1), time(18, 0), time(19, 0)),   # 2024 Diwali Muhurat
    (date(2025, 10, 21), time(13, 45), time(14, 45)), # 2025 Diwali Muhurat
    (date(2026, 11, 8), time(14, 20), time(15, 30)),  # 2026 Diwali Muhurat (official circular)
    (date(2025, 2, 1), time(9, 15), time(15, 30)),    # Saturday Union Budget 2025
    (date(2026, 2, 1), time(9, 15), time(15, 30)),    # Sunday Union Budget 2026
    (date(2024, 3, 2), time(9, 15), time(12, 30)),    # Saturday DR drill
])
def test_indian_special_sessions_verified(d, open_t, close_t):
    for ex in ("NSE", "BSE"):
        assert exchange_calendar.is_trading_day(d, exchange=ex) is True
        o, c = exchange_calendar.get_session_open_close(d, exchange=ex)
        assert o.time() == open_t
        assert c.time() == close_t


@pytest.mark.parametrize("d", [
    date(2024, 1, 22),   # Ram Temple Pran Pratishtha (NSE/CMTR/60338)
    date(2024, 5, 20),   # Mumbai Lok Sabha Election (NSE/CMTR/61518)
    date(2024, 11, 20),  # Maharashtra Assembly Elections
    date(2025, 10, 22),  # Diwali Balipratipada 2025
])
def test_indian_2024_2025_holidays_not_weekday_open(d):
    assert exchange_calendar.is_trading_day(d, exchange="NSE") is False
    assert exchange_calendar.is_trading_day(d, exchange="BSE") is False
    with pytest.raises(ValueError, match="not an active trading session"):
        exchange_calendar.get_session_open_close(d, exchange="NSE")


@pytest.mark.parametrize("d", [
    date(2024, 7, 3),
    date(2024, 11, 29),
    date(2024, 12, 24),
    date(2025, 7, 3),
    date(2025, 11, 28),
    date(2025, 12, 24),
])
def test_us_2024_2025_early_closes(d):
    for ex in ("NYSE", "NASDAQ"):
        assert exchange_calendar.is_trading_day(d, exchange=ex) is True
        o, c = exchange_calendar.get_session_open_close(d, exchange=ex)
        assert o.time() == time(9, 30)
        assert c.time() == time(13, 0)


def test_us_2025_national_day_of_mourning():
    """2025-01-09 NYSE/NASDAQ closure for President Jimmy Carter National Day of Mourning."""
    mourning = date(2025, 1, 9)
    for ex in ("NYSE", "NASDAQ"):
        assert exchange_calendar.is_trading_day(mourning, exchange=ex) is False
        with pytest.raises(ValueError, match="not an active trading session"):
            exchange_calendar.get_session_open_close(mourning, exchange=ex)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Deterministic Timezone-Aware Market Status Matrix (Injectable Clock)
# ─────────────────────────────────────────────────────────────────────────────

def test_market_status_matrix_comprehensive():
    """Verify PRE_MARKET, OPEN, SPECIAL_SESSION, POST_MARKET, CLOSED, UNKNOWN + DST."""
    # Indian normal open / pre / post / holiday
    assert get_detailed_market_status(
        "RELIANCE.NS", clock=lambda: datetime(2026, 6, 9, 10, 0, tzinfo=TZ_IST)
    ).status == MarketStatus.OPEN
    assert get_detailed_market_status(
        "RELIANCE.NS", clock=lambda: datetime(2026, 6, 9, 9, 5, tzinfo=TZ_IST)
    ).status == MarketStatus.PRE_MARKET
    assert get_detailed_market_status(
        "RELIANCE.NS", clock=lambda: datetime(2026, 6, 9, 15, 45, tzinfo=TZ_IST)
    ).status == MarketStatus.POST_MARKET
    assert get_detailed_market_status(
        "RELIANCE.NS", clock=lambda: datetime(2026, 1, 26, 11, 0, tzinfo=TZ_IST)
    ).status == MarketStatus.CLOSED

    # Each Muhurat session: SPECIAL_SESSION inside window, CLOSED outside window
    assert get_detailed_market_status(
        "TCS.NS", clock=lambda: datetime(2024, 11, 1, 18, 30, tzinfo=TZ_IST)
    ).status == MarketStatus.SPECIAL_SESSION
    assert get_detailed_market_status(
        "TCS.NS", clock=lambda: datetime(2024, 11, 1, 11, 0, tzinfo=TZ_IST)
    ).status == MarketStatus.CLOSED

    assert get_detailed_market_status(
        "TCS.NS", clock=lambda: datetime(2025, 10, 21, 14, 0, tzinfo=TZ_IST)
    ).status == MarketStatus.SPECIAL_SESSION
    assert get_detailed_market_status(
        "TCS.NS", clock=lambda: datetime(2026, 11, 8, 14, 45, tzinfo=TZ_IST)
    ).status == MarketStatus.SPECIAL_SESSION
    # Incorrect old evening window must now be CLOSED
    assert get_detailed_market_status(
        "TCS.NS", clock=lambda: datetime(2026, 11, 8, 18, 30, tzinfo=TZ_IST)
    ).status == MarketStatus.CLOSED

    # US EDT vs EST & DST transition boundary
    # EDT (June 3, 2024): 09:30 ET == 13:30 UTC; 10:00 ET == 14:00 UTC (OPEN)
    assert get_detailed_market_status(
        "AAPL", dt=datetime(2024, 6, 3, 14, 0, tzinfo=timezone.utc)
    ).status == MarketStatus.OPEN
    # EST (Jan 3, 2024): 09:30 ET == 14:30 UTC; 14:00 UTC is 09:00 EST (PRE_MARKET)
    assert get_detailed_market_status(
        "AAPL", dt=datetime(2024, 1, 3, 14, 0, tzinfo=timezone.utc)
    ).status == MarketStatus.PRE_MARKET
    # DST transition Monday after Mar 8, 2026 spring-forward -> 13:35 UTC = 09:35 EDT (OPEN)
    assert get_detailed_market_status(
        "AAPL", dt=datetime(2026, 3, 9, 13, 35, tzinfo=timezone.utc)
    ).status == MarketStatus.OPEN

    # US early close (2025-11-28): 12:30 ET = OPEN, 13:15 ET = POST_MARKET
    assert get_detailed_market_status(
        "AAPL", dt=datetime(2025, 11, 28, 12, 30, tzinfo=TZ_ET)
    ).status == MarketStatus.OPEN
    assert get_detailed_market_status(
        "AAPL", dt=datetime(2025, 11, 28, 13, 15, tzinfo=TZ_ET)
    ).status == MarketStatus.POST_MARKET

    # US holiday & weekend
    assert get_detailed_market_status(
        "AAPL", dt=datetime(2025, 1, 9, 11, 0, tzinfo=TZ_ET)
    ).status == MarketStatus.CLOSED
    assert get_detailed_market_status(
        "AAPL", dt=datetime(2026, 6, 6, 12, 0, tzinfo=TZ_ET)
    ).status == MarketStatus.CLOSED

    # Out-of-coverage date & unknown symbol -> UNKNOWN (never guessed OPEN/CLOSED)
    out_of_cov = get_detailed_market_status(
        "RELIANCE.NS", dt=datetime(2023, 6, 1, 11, 0, tzinfo=TZ_IST)
    )
    assert out_of_cov.status == MarketStatus.UNKNOWN
    assert out_of_cov.calendar_coverage_verified is False
    state_str, _ = get_market_state("RELIANCE.NS", dt=datetime(2023, 6, 1, 11, 0, tzinfo=TZ_IST))
    assert state_str == "unknown"

    unknown_sym = get_detailed_market_status("XYZQQ", dt=datetime(2026, 6, 9, 11, 0, tzinfo=TZ_ET))
    assert unknown_sym.status == MarketStatus.UNKNOWN


def test_freshness_decoupled_from_market_status():
    """A stale quote must NEVER change an OPEN market into CLOSED."""
    from unittest.mock import patch
    from app.api.v1.market import _make_freshness

    stale_ts = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    with patch("app.api.v1.market.get_market_state", return_value=("open", "Regular Trading")):
        meta = _make_freshness(source="TwelveData", quote_timestamp=stale_ts, market_or_symbol="AAPL")
    assert meta.market_state == "open"
    assert meta.is_stale is True


# ─────────────────────────────────────────────────────────────────────────────
# 4. Upstox Indian Calendar Parsing & Conflict Quarantine
# ─────────────────────────────────────────────────────────────────────────────

def test_upstox_settlement_holiday_and_corrupt_timing_handling():
    """Settlement holidays leave NSE open; corrupt end<=start rejected; conflicts quarantine."""
    settlement = {
        "date": "2024-04-01",
        "description": "Annual Bank Closing",
        "holiday_type": "SETTLEMENT_HOLIDAY",
        "closed_exchanges": ["CDS", "BCD"],
        "open_exchanges": [
            {"exchange": "NSE", "start_time": 1711943100000, "end_time": 1711965600000},
        ],
    }
    rec, err = parse_upstox_indian_holiday_entry(settlement, exchange="NSE")
    assert err is None and rec is not None
    assert rec.is_trading_day is True
    assert rec.session_open_ist == time(9, 15)
    assert rec.session_close_ist == time(15, 30)

    # Empty timings response must never imply trading day
    empty_rec, empty_err = parse_upstox_indian_timing_response(
        {"status": "success", "data": []}, date(2024, 8, 15), exchange="NSE"
    )
    assert empty_rec is None and empty_err == "empty_timings_requires_holiday_corroboration"

    # Corrupt NFO row (end_time <= start_time) ignored when NSE is valid, rejected if NSE is corrupt
    corrupt_nse = parse_upstox_indian_timing_response(
        {"status": "success", "data": [{"exchange": "NSE", "start_time": 1730464200000, "end_time": 1730455200000}]},
        date(2024, 11, 1),
        exchange="NSE",
    )
    assert corrupt_nse[0] is None and "Invalid Upstox session timing" in corrupt_nse[1]

    # Conflicting Muhurat session triggers QUARANTINED snapshot
    bad_muhurat, _ = parse_upstox_indian_holiday_entry(
        {
            "date": "2026-11-08",
            "description": "Wrong Muhurat",
            "holiday_type": "SPECIAL_TIMING",
            "closed_exchanges": [],
            "open_exchanges": [
                # Wrong 18:15-19:15 IST epoch ms on 2026-11-08
                {
                    "exchange": "NSE",
                    "start_time": int(datetime(2026, 11, 8, 18, 15, tzinfo=TZ_IST).timestamp() * 1000),
                    "end_time": int(datetime(2026, 11, 8, 19, 15, tzinfo=TZ_IST).timestamp() * 1000),
                }
            ],
        },
        exchange="NSE",
    )
    reconciled = reconcile_indian_calendar_records([bad_muhurat], exchange="NSE")
    assert reconciled.status == CalendarSnapshotStatus.QUARANTINED
    assert len(reconciled.conflicts) == 1
