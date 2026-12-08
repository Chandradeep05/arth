"""
ARTH Canonical Exchange Calendar Engine (Milestone M2 Remediation).

Provides authoritative trading session determination, holiday filtering,
and forward/backward horizon trading session date resolution for:
- National Stock Exchange of India (NSE) — Asia/Kolkata (IST)
- Bombay Stock Exchange of India (BSE) — Asia/Kolkata (IST)
- New York Stock Exchange (NYSE) — America/New_York (ET)
- NASDAQ Stock Market (NASDAQ) — America/New_York (ET)
- Crypto 24/7 — UTC

Features:
- Distinct verified specs for NSE, BSE, NYSE, NASDAQ (never silently conflates exchanges).
- Verified 2024–2026 (India) and 2024–2027 (US) confirmed holidays, early closes,
  and special trading sessions (Muhurat, Budget Day, DR live sessions).
- Fail-closed defaults: coverage checks and session bounds default to `fail_closed=True`
  so historical calculations NEVER extrapolate weekday-only trading sessions outside
  verified coverage.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Callable, List, Optional, Tuple, Union

from app.core.market_calendar import (
    CalendarCoverageError,
    EXCHANGE_CALENDAR_SPECS,
    MarketStatus,
    MarketStatusResult,
    TZ_ET,
    TZ_IST,
    get_detailed_market_status,
    get_market_state,
)
from app.core.symbols import is_indian_symbol


class ExchangeCalendar:
    """Authoritative exchange calendar for multi-market trading schedules."""

    def __init__(self) -> None:
        self.tz_ist = TZ_IST
        self.tz_et = TZ_ET

    def _resolve_exchange(self, exchange_or_symbol: str) -> str:
        """Resolve exchange or symbol identifier to 'NSE', 'BSE', 'NYSE', 'NASDAQ', or 'CRYPTO'."""
        if not exchange_or_symbol or not isinstance(exchange_or_symbol, str):
            raise ValueError(f"Unknown or unsupported exchange/market identifier: '{exchange_or_symbol}'")
        s = exchange_or_symbol.strip().upper()
        if not s:
            raise ValueError("Empty exchange/market identifier")

        if s in ("CRYPTO", "BTC", "ETH", "SOL", "BTC-USD", "ETH-USD", "SOL-USD") or s.endswith("-USD"):
            return "CRYPTO"
        if s == "BSE" or s.endswith(".BO"):
            return "BSE"
        if s in ("NSE", "INDIA", "IN") or s.endswith(".NS"):
            return "NSE"
        if s == "NASDAQ":
            return "NASDAQ"
        if s in ("NYSE", "AMEX", "US", "USA"):
            return "NYSE"

        from app.core.instrument_resolver import (
            AssetClass,
            Exchange,
            Market,
            US_INDEX_SET,
            resolve_instrument,
        )
        if s in US_INDEX_SET:
            res_idx = resolve_instrument(s)
            return "NASDAQ" if res_idx.exchange == Exchange.NASDAQ else "NYSE"

        res = resolve_instrument(s)
        if res.is_ambiguous and res.raw_symbol.strip().upper() == "HAL":
            return "NSE"
        if res.market == Market.CRYPTO or res.asset_class == AssetClass.CRYPTO:
            return "CRYPTO"
        if res.exchange == Exchange.BSE:
            return "BSE"
        if res.exchange == Exchange.NSE or res.market == Market.IN or is_indian_symbol(s):
            return "NSE"
        if res.exchange == Exchange.NASDAQ:
            return "NASDAQ"
        if res.exchange == Exchange.NYSE or res.market == Market.US:
            return "NYSE"
        raise ValueError(f"Unknown or unsupported exchange/market identifier: '{exchange_or_symbol}'")

    def _to_date(self, dt: Union[date, datetime, str], exchange: str = "NSE") -> date:
        """Coerce date, datetime, or ISO string to exchange-local calendar date."""
        if isinstance(dt, datetime):
            ex = self._resolve_exchange(exchange)
            if ex == "CRYPTO":
                tz = timezone.utc
            else:
                spec = EXCHANGE_CALENDAR_SPECS[ex]
                tz = self.tz_ist if spec.timezone_name == "Asia/Kolkata" else self.tz_et
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(tz).date()
        if isinstance(dt, date):
            return dt
        if isinstance(dt, str):
            return date.fromisoformat(dt[:10])
        raise TypeError(f"Cannot convert type {type(dt)} to date")

    def check_coverage(self, d: date, exchange: str = "NSE", fail_closed: bool = True) -> bool:
        """Verify whether date falls within the supported verified calendar coverage window."""
        ex = self._resolve_exchange(exchange)
        if ex == "CRYPTO":
            return True
        spec = EXCHANGE_CALENDAR_SPECS[ex]
        if spec.coverage_start <= d <= spec.coverage_end:
            return True

        if fail_closed:
            raise CalendarCoverageError(
                f"Date {d.isoformat()} is outside supported {ex} calendar coverage window "
                f"({spec.coverage_start.isoformat()} to {spec.coverage_end.isoformat()}). "
                f"Cannot fabricate trading session."
            )
        return False

    def is_trading_day(
        self,
        dt: Union[date, datetime, str],
        exchange: str = "NSE",
        fail_closed: bool = True,
        include_provisional: bool = False,
    ) -> bool:
        """
        Check if the given calendar date is an official confirmed trading day.

        Fail-closed by default (`fail_closed=True`): raises CalendarCoverageError outside
        verified coverage rather than silently using a weekday-only fallback.
        """
        d = self._to_date(dt, exchange=exchange)
        ex = self._resolve_exchange(exchange)

        if ex == "CRYPTO":
            return True

        if not self.check_coverage(d, exchange=ex, fail_closed=fail_closed):
            return False

        spec = EXCHANGE_CALENDAR_SPECS[ex]
        tup = (d.year, d.month, d.day)

        # Verified special trading sessions (e.g. Muhurat, Budget Day weekend, DR live)
        if tup in spec.special_sessions:
            return True

        # Regular weekend filter
        if d.weekday() >= 5:
            return False

        if tup in spec.confirmed_holidays:
            return False
        if include_provisional and tup in spec.provisional_holidays:
            return False
        return True

    def get_trading_days(
        self,
        start_date: Union[date, datetime, str],
        end_date: Union[date, datetime, str],
        exchange: str = "NSE",
        fail_closed: bool = True,
    ) -> List[date]:
        """Return all official trading days between start_date and end_date (inclusive)."""
        d_start = self._to_date(start_date, exchange=exchange)
        d_end = self._to_date(end_date, exchange=exchange)
        if d_start > d_end:
            return []

        trading_days: List[date] = []
        curr = d_start
        while curr <= d_end:
            if self.is_trading_day(curr, exchange=exchange, fail_closed=fail_closed):
                trading_days.append(curr)
            curr += timedelta(days=1)

        return trading_days

    def get_horizon_session(
        self,
        as_of: Union[date, datetime, str],
        n_sessions: int,
        exchange: str = "NSE",
        fail_closed: bool = True,
    ) -> date:
        """Resolve exact trading date n sessions forward or backward from `as_of`."""
        curr = self._to_date(as_of, exchange=exchange)
        self.check_coverage(curr, exchange=exchange, fail_closed=fail_closed)

        if n_sessions == 0:
            while not self.is_trading_day(curr, exchange=exchange, fail_closed=fail_closed):
                curr += timedelta(days=1)
            return curr

        step = 1 if n_sessions > 0 else -1
        remaining = abs(n_sessions)

        while remaining > 0:
            curr += timedelta(days=step)
            if self.is_trading_day(curr, exchange=exchange, fail_closed=fail_closed):
                remaining -= 1

        return curr

    def get_next_trading_day(
        self,
        dt: Union[date, datetime, str],
        exchange: str = "NSE",
        fail_closed: bool = True,
    ) -> date:
        """Return the strictly next trading day after `dt`."""
        return self.get_horizon_session(dt, 1, exchange=exchange, fail_closed=fail_closed)

    def get_previous_trading_day(
        self,
        dt: Union[date, datetime, str],
        exchange: str = "NSE",
        fail_closed: bool = True,
    ) -> date:
        """Return the strictly previous trading day before `dt`."""
        return self.get_horizon_session(dt, -1, exchange=exchange, fail_closed=fail_closed)

    def get_session_open_close(
        self,
        dt: Union[date, datetime, str],
        exchange: str = "NSE",
        validate_trading_day: bool = True,
        fail_closed: bool = True,
    ) -> Tuple[datetime, datetime]:
        """
        Return the session open and close datetime objects localized to the exchange timezone.

        Enforces calendar coverage check (`fail_closed=True`) and trading-day validation
        (`validate_trading_day=True`) before constructing session bounds.
        """
        d = self._to_date(dt, exchange=exchange)
        ex = self._resolve_exchange(exchange)

        self.check_coverage(d, exchange=ex, fail_closed=fail_closed)

        if validate_trading_day and not self.is_trading_day(d, exchange=ex, fail_closed=fail_closed):
            raise ValueError(
                f"Date {d.isoformat()} is not an active trading session for {ex} (weekend or market holiday)."
            )

        if ex == "CRYPTO":
            tz = timezone.utc
            return (
                datetime.combine(d, time(0, 0), tzinfo=tz),
                datetime.combine(d, time(23, 59, 59), tzinfo=tz),
            )

        spec = EXCHANGE_CALENDAR_SPECS[ex]
        tz = self.tz_ist if spec.timezone_name == "Asia/Kolkata" else self.tz_et
        tup = (d.year, d.month, d.day)

        special = spec.special_sessions.get(tup)
        if special is not None:
            open_t, close_t, _ = special
            if close_t <= open_t:
                raise ValueError(f"Malformed special session on {d.isoformat()} for {ex}: {open_t}..{close_t}")
            return datetime.combine(d, open_t, tzinfo=tz), datetime.combine(d, close_t, tzinfo=tz)

        early = spec.early_closes.get(tup)
        if early is not None:
            open_t, close_t = early
            return datetime.combine(d, open_t, tzinfo=tz), datetime.combine(d, close_t, tzinfo=tz)

        return (
            datetime.combine(d, spec.regular_open, tzinfo=tz),
            datetime.combine(d, spec.regular_close, tzinfo=tz),
        )

    def get_market_status(
        self,
        market_or_symbol: str = "us",
        dt: Optional[datetime] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> MarketStatusResult:
        """Return structured timezone-aware MarketStatusResult using verified calendar specs."""
        return get_detailed_market_status(market_or_symbol=market_or_symbol, dt=dt, clock=clock)

    def is_market_open(
        self,
        market_or_symbol: str = "us",
        dt: Optional[datetime] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> bool:
        """Check whether market is currently in active trading (OPEN or SPECIAL_SESSION)."""
        state, _ = get_market_state(market_or_symbol=market_or_symbol, dt=dt, clock=clock)
        return state == "open"


# Canonical global calendar singleton
exchange_calendar = ExchangeCalendar()
