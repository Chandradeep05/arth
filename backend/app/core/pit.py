"""Point-in-time (PIT) timestamp semantics and information-cutoff enforcement.

Prevents look-ahead bias across historical backtests, feature construction,
sentiment analysis, and fundamental enrichment by distinguishing:
- ``observation_timestamp``: raw timestamp attached to the bar or record
- ``bar_end_timestamp``: UTC timestamp when the bar/period actually completes
- ``available_at``: earliest UTC instant at which the record is knowable
- ``information_cutoff``: point-in-time UTC boundary being evaluated

Records without valid timestamps or with ``available_at > information_cutoff``
are excluded when enforcing historical point-in-time cutoffs.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.exchange_calendar import CalendarCoverageError, ExchangeCalendar
from app.core.instrument_resolver import Market, resolve_instrument

_DAILY_OR_HIGHER_INTERVALS = {"1d", "1day", "d", "daily"}
_WEEKLY_INTERVALS = {"1wk", "1week", "wk", "weekly"}
_MONTHLY_INTERVALS = {"1mo", "1month", "mo", "monthly"}

_INTRADAY_DELTAS: Dict[str, timedelta] = {
    "1m": timedelta(minutes=1),
    "1min": timedelta(minutes=1),
    "3m": timedelta(minutes=3),
    "3min": timedelta(minutes=3),
    "5m": timedelta(minutes=5),
    "5min": timedelta(minutes=5),
    "10m": timedelta(minutes=10),
    "10min": timedelta(minutes=10),
    "15m": timedelta(minutes=15),
    "15min": timedelta(minutes=15),
    "30m": timedelta(minutes=30),
    "30min": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "60m": timedelta(hours=1),
    "2h": timedelta(hours=2),
    "4h": timedelta(hours=4),
}

_IST = ZoneInfo("Asia/Kolkata")
_ET = ZoneInfo("America/New_York")
_EXCHANGE_CALENDAR = ExchangeCalendar()
_COMPACT_8DIGIT_DATE_RE = re.compile(r"^\d{8}$")
_PURE_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_MIN_UNIX_EPOCH_SECONDS = 946684800.0  # 2000-01-01T00:00:00Z; prevents 8-digit YYYYMMDD integers masquerading as 1970 epochs


_EPOCH_ZERO = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _fromtimestamp_utc_checked(ts_sec: float, raw_value: Any) -> datetime:
    """Convert Unix seconds to UTC datetime, raising PointInTimeError on platform/range limits."""
    try:
        return datetime.fromtimestamp(ts_sec, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise PointInTimeError(f"Out-of-range numeric point-in-time timestamp: {raw_value!r}") from exc


def parse_pit_availability_timestamp(raw_ts: Any) -> datetime:
    """Normalize a filing/publication date or timestamp conservatively to UTC.

    Both Python ``date`` and ISO ``YYYY-MM-DD`` strings map to 23:59:59+00:00
    so date-only records never leak into earlier intraday cutoffs on that date.
    """
    if isinstance(raw_ts, date) and not isinstance(raw_ts, datetime):
        return datetime(raw_ts.year, raw_ts.month, raw_ts.day, 23, 59, 59, tzinfo=timezone.utc)
    if isinstance(raw_ts, str):
        stripped = raw_ts.strip()
        if len(stripped) == 10 and stripped.count("-") == 2:
            try:
                d = date.fromisoformat(stripped)
                return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
            except ValueError as exc:
                raise PointInTimeError(f"Invalid availability date: {raw_ts!r}") from exc
    return parse_pit_timestamp(raw_ts, require_tz=True)


class PointInTimeError(ValueError):
    """Raised when a point-in-time timestamp or cutoff is missing, naive, or invalid."""


@dataclass(frozen=True)
class BarPITMetadata:
    """UTC point-in-time boundaries for a single OHLCV bar."""

    observation_timestamp: datetime
    bar_end_timestamp: datetime
    available_at: datetime
    exchange: str
    is_daily_nominal: bool
    calendar_verified: bool


def parse_pit_timestamp(value: Any, *, require_tz: bool = False) -> datetime:
    """Parse timestamp-like values into timezone-aware UTC ``datetime``.

    Parameters
    ----------
    value:
        ``datetime``, ``pd.Timestamp``, ISO-8601 string, or Unix epoch (sec/ms).
    require_tz:
        When True, reject naive ``datetime`` objects or ISO strings lacking an
        explicit timezone offset / ``Z`` suffix (except pure Unix numbers, which
        are unambiguously UTC epochs).
    """
    if value is None or isinstance(value, bool):
        raise PointInTimeError(f"Invalid point-in-time timestamp: {value!r}")

    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            raise PointInTimeError("Point-in-time timestamp cannot be NaT")
        if value.tzinfo is None:
            if require_tz:
                raise PointInTimeError(f"Point-in-time timestamp must be timezone-aware: {value!r}")
            return value.to_pydatetime().replace(tzinfo=timezone.utc)
        return value.tz_convert("UTC").to_pydatetime()

    if isinstance(value, datetime):
        if value.tzinfo is None:
            if require_tz:
                raise PointInTimeError(f"Point-in-time timestamp must be timezone-aware: {value!r}")
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    if isinstance(value, (int, float)):
        if math.isnan(value) or math.isinf(value) or value <= 0:
            raise PointInTimeError(f"Invalid numeric point-in-time timestamp: {value!r}")
        ts_sec = float(value) / 1000.0 if abs(float(value)) > 1e11 else float(value)
        if ts_sec < _MIN_UNIX_EPOCH_SECONDS:
            raise PointInTimeError(
                f"Numeric timestamp {value!r} resolves before 2000-01-01; pass ISO-8601 date or full Unix epoch."
            )
        return _fromtimestamp_utc_checked(ts_sec, value)

    if isinstance(value, date):
        if require_tz:
            raise PointInTimeError(f"Date-only value is ambiguous for timezone-aware cutoff: {value!r}")
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)

    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise PointInTimeError("Empty timestamp string")
        if _COMPACT_8DIGIT_DATE_RE.match(raw):
            raise PointInTimeError(
                f"Ambiguous 8-digit numeric date string {value!r}; provide ISO-8601 date/datetime or full Unix epoch."
            )
        # Support genuine Unix epoch numeric strings (>= 2000-01-01 in seconds or ms)
        if _PURE_NUMERIC_RE.match(raw):
            try:
                num = float(raw)
            except ValueError as exc:
                raise PointInTimeError(f"Invalid numeric timestamp: {value!r}") from exc
            if math.isnan(num) or math.isinf(num) or num <= 0:
                raise PointInTimeError(f"Invalid numeric point-in-time timestamp: {value!r}")
            ts_sec = num / 1000.0 if abs(num) > 1e11 else num
            if ts_sec < _MIN_UNIX_EPOCH_SECONDS:
                raise PointInTimeError(
                    f"Numeric string {value!r} resolves before 2000-01-01 ({ts_sec}s) and is likely an unformatted date, not a Unix epoch."
                )
            return _fromtimestamp_utc_checked(ts_sec, value)

        normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            parsed = pd.to_datetime(raw, utc=False, errors="coerce")
            if pd.isna(parsed):
                raise PointInTimeError(f"Unparseable point-in-time timestamp: {value!r}")
            dt = parsed.to_pydatetime() if hasattr(parsed, "to_pydatetime") else parsed
            if not isinstance(dt, datetime):
                raise PointInTimeError(f"Unparseable point-in-time timestamp: {value!r}")

        if dt.tzinfo is None:
            if require_tz:
                raise PointInTimeError(f"Point-in-time timestamp must include timezone offset or 'Z': {value!r}")
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    raise PointInTimeError(f"Unsupported point-in-time timestamp type: {type(value).__name__}")


def _resolve_exchange_name(symbol_or_exchange: str) -> str:
    upper = (symbol_or_exchange or "").strip().upper()
    if upper in ("NSE", "BSE", "NYSE", "NASDAQ", "CRYPTO"):
        return upper
    if upper in ("IN", "INDIA"):
        return "NSE"
    if upper in ("US", "USA"):
        return "NYSE"

    res = resolve_instrument(symbol_or_exchange)
    if res.market == Market.CRYPTO:
        return "CRYPTO"
    if res.exchange.value in ("NSE", "BSE", "NYSE", "NASDAQ"):
        return res.exchange.value
    if res.market == Market.IN or upper.endswith((".NS", ".BO")):
        return "BSE" if upper.endswith(".BO") else "NSE"
    return "NYSE"


def _fallback_session_close_utc(session_date: date, exchange: str) -> datetime:
    if exchange == "CRYPTO":
        next_day = session_date + timedelta(days=1)
        return datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=timezone.utc)
    if exchange in ("NSE", "BSE"):
        return datetime.combine(session_date, time(15, 30), tzinfo=_IST).astimezone(timezone.utc)
    return datetime.combine(session_date, time(16, 0), tzinfo=_ET).astimezone(timezone.utc)


def _session_close_utc(
    session_date: date,
    exchange: str,
    *,
    strict_calendar: bool = False,
) -> Tuple[datetime, bool]:
    if exchange == "CRYPTO":
        return _fallback_session_close_utc(session_date, exchange), True

    try:
        _EXCHANGE_CALENDAR.check_coverage(session_date, exchange=exchange, fail_closed=True)
    except CalendarCoverageError:
        if strict_calendar:
            raise
        return _fallback_session_close_utc(session_date, exchange), False

    if _EXCHANGE_CALENDAR.is_trading_day(session_date, exchange=exchange, fail_closed=True):
        _open_utc, close_utc = _EXCHANGE_CALENDAR.get_session_open_close(
            session_date,
            exchange=exchange,
            validate_trading_day=True,
            fail_closed=True,
        )
        return close_utc.astimezone(timezone.utc), True

    if strict_calendar:
        raise PointInTimeError(
            f"{session_date.isoformat()} is not a trading day for exchange '{exchange}'."
        )
    return _fallback_session_close_utc(session_date, exchange), False


def resolve_bar_pit_timestamps(
    observation_ts: Any,
    symbol_or_exchange: str = "us",
    interval: str = "1d",
    *,
    strict_calendar: bool = False,
) -> BarPITMetadata:
    """Resolve explicit UTC ``bar_end_timestamp`` and ``available_at`` for an OHLCV bar.

    Daily bars delivered as midnight UTC (e.g. ``YYYY-MM-DD`` parsed to ``00:00:00Z``)
    or exchange local midnight (e.g. Upstox ``00:00:00+05:30`` -> ``18:30:00Z`` prior day)
    map to the actual UTC close of that exchange trading session, preventing midnight
    daily timestamps from leaking future closing prices before the session finishes.
    """
    obs_utc = parse_pit_timestamp(observation_ts, require_tz=False)
    exchange = _resolve_exchange_name(symbol_or_exchange)
    iv = (interval or "1d").strip().lower()

    if iv in _INTRADAY_DELTAS:
        delta = _INTRADAY_DELTAS[iv]
        end_utc = obs_utc + delta
        return BarPITMetadata(
            observation_timestamp=obs_utc,
            bar_end_timestamp=end_utc,
            available_at=end_utc,
            exchange=exchange,
            is_daily_nominal=False,
            calendar_verified=True,
        )

    tz = _IST if exchange in ("NSE", "BSE") else (timezone.utc if exchange == "CRYPTO" else _ET)
    is_utc_midnight = (
        obs_utc.hour == 0
        and obs_utc.minute == 0
        and obs_utc.second == 0
        and obs_utc.microsecond == 0
    )
    session_date = obs_utc.date() if is_utc_midnight else obs_utc.astimezone(tz).date()

    if iv in _WEEKLY_INTERVALS:
        # Advance to Friday of the bar's week so Monday-anchored weekly bars cannot
        # become available before the week's final session completes.
        days_to_fri = (4 - session_date.weekday()) % 7
        session_date = session_date + timedelta(days=days_to_fri)
    elif iv in _MONTHLY_INTERVALS:
        # Advance to the final calendar day of that month, then take regular session close.
        next_month = (session_date.replace(day=28) + timedelta(days=4)).replace(day=1)
        session_date = next_month - timedelta(days=1)

    close_utc, verified = _session_close_utc(
        session_date,
        exchange,
        strict_calendar=strict_calendar,
    )
    return BarPITMetadata(
        observation_timestamp=obs_utc,
        bar_end_timestamp=close_utc,
        available_at=close_utc,
        exchange=exchange,
        is_daily_nominal=True,
        calendar_verified=verified,
    )


def enforce_ohlcv_cutoff(
    df: pd.DataFrame,
    symbol_or_exchange: str,
    information_cutoff: Any,
    *,
    interval: str = "1d",
    strict_calendar: bool = False,
) -> pd.DataFrame:
    """Filter an OHLCV DataFrame to bars strictly available at or before ``information_cutoff``."""
    if df is None:
        raise PointInTimeError("Cannot enforce point-in-time cutoff on None OHLCV DataFrame")
    if not isinstance(df.index, pd.DatetimeIndex):
        raise PointInTimeError("OHLCV DataFrame must have a DatetimeIndex for PIT enforcement")

    cutoff_utc = parse_pit_timestamp(information_cutoff, require_tz=True)
    if df.empty:
        out = df.copy()
        out.attrs = dict(df.attrs) if isinstance(getattr(df, "attrs", None), dict) else {}
        out.attrs["pit_cutoff"] = cutoff_utc.isoformat()
        out.attrs["pit_dropped_future_bars"] = 0
        return out

    keep_mask: List[bool] = []
    available_ats: List[str] = []
    for ts in df.index:
        meta = resolve_bar_pit_timestamps(
            ts,
            symbol_or_exchange=symbol_or_exchange,
            interval=interval,
            strict_calendar=strict_calendar,
        )
        allowed = meta.available_at <= cutoff_utc
        keep_mask.append(allowed)
        if allowed:
            available_ats.append(meta.available_at.isoformat())

    filtered = df.loc[keep_mask].copy()
    attrs = dict(df.attrs) if isinstance(getattr(df, "attrs", None), dict) else {}
    attrs["pit_cutoff"] = cutoff_utc.isoformat()
    attrs["pit_dropped_future_bars"] = int(len(df) - len(filtered))
    if available_ats:
        attrs["pit_latest_available_at"] = available_ats[-1]
    filtered.attrs = attrs
    return filtered


def enforce_news_cutoff(
    news_items: Iterable[Dict[str, Any]],
    information_cutoff: Any,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Filter news articles to those published/available at or before ``information_cutoff``.

    News items lacking a valid positive timestamp or published after ``information_cutoff``
    are strictly excluded to prevent look-ahead leakage.
    """
    cutoff_utc = parse_pit_timestamp(information_cutoff, require_tz=True)
    stats = {
        "input_count": 0,
        "kept_count": 0,
        "excluded_missing_timestamp": 0,
        "excluded_invalid_timestamp": 0,
        "excluded_future_timestamp": 0,
    }
    kept: List[Dict[str, Any]] = []

    for item in news_items or []:
        stats["input_count"] += 1
        if not isinstance(item, dict):
            stats["excluded_invalid_timestamp"] += 1
            continue

        raw_ts = None
        for key in ("available_at", "published_at", "providerPublishTime", "datetime", "timestamp"):
            val = item.get(key)
            if val is not None and val != "" and val != 0:
                raw_ts = val
                break

        if raw_ts is None:
            stats["excluded_missing_timestamp"] += 1
            continue

        try:
            # Ambiguous naive ISO strings in news records are unsafe under strict PIT cutoffs
            avail_utc = parse_pit_timestamp(raw_ts, require_tz=isinstance(raw_ts, (datetime, str)) and not str(raw_ts).replace(".", "", 1).isdigit())
        except PointInTimeError:
            stats["excluded_invalid_timestamp"] += 1
            continue

        if avail_utc > cutoff_utc:
            stats["excluded_future_timestamp"] += 1
            continue

        copied = dict(item)
        copied["available_at"] = avail_utc.isoformat()
        kept.append(copied)
        stats["kept_count"] += 1

    return kept, stats


def enforce_fundamentals_cutoff(
    data: Any,
    information_cutoff: Any,
) -> Tuple[Any, Dict[str, Any]]:
    """Gate fundamental payloads against ``information_cutoff``.

    Live-only snapshot payloads without an explicit historical availability / filing
    timestamp are withheld when a historical cutoff is enforced.
    """
    if information_cutoff is None:
        return data, {"pit_enforced": False}

    cutoff_utc = parse_pit_timestamp(information_cutoff, require_tz=True)
    if not isinstance(data, dict) or not data:
        return {}, {"pit_enforced": True, "excluded_empty": True}

    candidate_sources: List[Dict[str, Any]] = [data]
    if isinstance(data.get("metrics"), dict):
        candidate_sources.append(data["metrics"])

    # Evaluate EVERY block (outer payload + nested metrics) so a newer/future nested
    # timestamp never slips past an older outer snapshot timestamp.
    found_timestamps: List[Tuple[datetime, str]] = []
    for src in candidate_sources:
        for key in ("available_at", "filed_at", "published_at", "as_of", "market_cap_as_of"):
            val = src.get(key)
            if val is not None and val != "":
                try:
                    ts = parse_pit_availability_timestamp(val)
                except (PointInTimeError, ValueError):
                    return {}, {
                        "pit_enforced": True,
                        "excluded_invalid_pit_timestamp": True,
                        "source_field": key,
                        "pit_cutoff": cutoff_utc.isoformat(),
                    }
                if ts > cutoff_utc:
                    return {}, {
                        "pit_enforced": True,
                        "excluded_future_fundamentals": True,
                        "available_at": ts.isoformat(),
                        "source_field": key,
                        "pit_cutoff": cutoff_utc.isoformat(),
                    }
                found_timestamps.append((ts, key))

    if not found_timestamps:
        return {}, {
            "pit_enforced": True,
            "excluded_missing_pit_timestamp": True,
            "pit_cutoff": cutoff_utc.isoformat(),
        }

    avail_utc, ts_field = max(found_timestamps, key=lambda pair: pair[0])
    return data, {
        "pit_enforced": True,
        "available_at": avail_utc.isoformat(),
        "source_field": ts_field,
        "pit_cutoff": cutoff_utc.isoformat(),
    }
