"""
ARTH Validated Indian Calendar Ingestion & Reconciliation Adapter (Upstox Public Reference).

Architecture boundaries (proportionate M2 exit remediation):
- Authoritative offline baseline lives in app.core.market_calendar (2024–2026 verified).
- This module parses and validates Upstox public Indian calendar responses
  (`/v2/market/holidays`, `/v2/market/holidays/{date}`, `/v2/market/timings/{date}`)
  into normalized day records, enforcing:
    1. Equity exchange filtering (`NSE` / `BSE`) across `closed_exchanges` and `open_exchanges`.
    2. Distinction between `TRADING_HOLIDAY`, `SETTLEMENT_HOLIDAY`, and `SPECIAL_TIMING`.
    3. Validation of open/close epoch ms in `Asia/Kolkata` with strict `close > open` check.
    4. Quarantine on any conflict against the verified baseline or corrupt payload.
    5. Redis cache only — never executes network I/O inside runtime indicators,
       feature engineering, prediction, or backtesting loops.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import httpx

from app.core.logging import get_logger
from app.core.market_calendar import EXCHANGE_CALENDAR_SPECS, TZ_IST

logger = get_logger(__name__)

UPSTOX_API_BASE = "https://api.upstox.com"
_CALENDAR_MIN_UPSTOX_DATE = date(2023, 1, 1)


class CalendarSnapshotStatus(str, Enum):
    ACTIVE = "active"
    QUARANTINED = "quarantined"


@dataclass(frozen=True)
class CalendarDayRecord:
    """Normalized, verified single-exchange single-day schedule entry."""
    exchange: str
    trading_date: date
    is_trading_day: bool
    day_type: str  # REGULAR | TRADING_HOLIDAY | SETTLEMENT_HOLIDAY | SPECIAL_TIMING | WEEKEND
    session_open_ist: Optional[time] = None
    session_close_ist: Optional[time] = None
    description: str = ""
    source: str = "upstox"


@dataclass
class CalendarReconciliationResult:
    """Outcome of validating and reconciling candidate provider data against baseline."""
    status: CalendarSnapshotStatus
    records: List[CalendarDayRecord] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def _epoch_ms_to_ist_time(ms: Any, expected_date: date) -> Optional[time]:
    """Convert UTC epoch milliseconds into exchange-local IST time, verifying calendar date."""
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        return None
    try:
        dt_utc = datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc)
        dt_ist = dt_utc.astimezone(TZ_IST)
        if dt_ist.date() != expected_date:
            return None
        return dt_ist.time().replace(microsecond=0)
    except (ValueError, OSError, OverflowError):
        return None


def parse_upstox_indian_holiday_entry(
    entry: Dict[str, Any],
    exchange: str = "NSE",
) -> Tuple[Optional[CalendarDayRecord], Optional[str]]:
    """
    Validate and parse one entry from Upstox `/v2/market/holidays` or `/holidays/{date}`
    strictly for the specified Indian equity exchange (`NSE` or `BSE`).

    Returns (CalendarDayRecord | None, error_reason | None).
    """
    ex = exchange.strip().upper()
    if ex not in ("NSE", "BSE"):
        return None, f"Unsupported Indian equity exchange '{exchange}'"

    raw_date = entry.get("date")
    try:
        d = date.fromisoformat(str(raw_date))
    except (TypeError, ValueError):
        return None, f"Invalid holiday entry date: {raw_date!r}"

    holiday_type = str(entry.get("holiday_type") or "").strip().upper()
    if holiday_type not in ("TRADING_HOLIDAY", "SETTLEMENT_HOLIDAY", "SPECIAL_TIMING"):
        return None, f"Unknown holiday_type {holiday_type!r} on {d.isoformat()}"

    description = str(entry.get("description") or "").strip()
    closed_exchanges = {str(x).upper() for x in (entry.get("closed_exchanges") or [])}
    open_entries = [
        o for o in (entry.get("open_exchanges") or [])
        if isinstance(o, dict) and str(o.get("exchange", "")).upper() == ex
    ]

    # Case 1: Equity exchange explicitly listed as closed
    if ex in closed_exchanges and not open_entries:
        return CalendarDayRecord(
            exchange=ex,
            trading_date=d,
            is_trading_day=False,
            day_type=holiday_type,
            description=description,
        ), None

    # Case 2: Equity exchange listed as open (e.g., SETTLEMENT_HOLIDAY or SPECIAL_TIMING)
    if open_entries:
        oe = open_entries[0]
        open_t = _epoch_ms_to_ist_time(oe.get("start_time"), d)
        close_t = _epoch_ms_to_ist_time(oe.get("end_time"), d)
        if open_t is None or close_t is None or close_t <= open_t:
            return None, (
                f"Invalid open_exchanges session bounds for {ex} on {d.isoformat()}: "
                f"start={oe.get('start_time')}, end={oe.get('end_time')}"
            )
        return CalendarDayRecord(
            exchange=ex,
            trading_date=d,
            is_trading_day=True,
            day_type=holiday_type,
            session_open_ist=open_t,
            session_close_ist=close_t,
            description=description,
        ), None

    # Case 3: Settlement holiday where equity exchange is neither in closed_exchanges nor open_exchanges
    if holiday_type == "SETTLEMENT_HOLIDAY":
        return CalendarDayRecord(
            exchange=ex,
            trading_date=d,
            is_trading_day=True,
            day_type="SETTLEMENT_HOLIDAY",
            session_open_ist=time(9, 15),
            session_close_ist=time(15, 30),
            description=description,
        ), None

    return None, f"Ambiguous Upstox holiday record for {ex} on {d.isoformat()}"


def parse_upstox_indian_timing_response(
    payload: Dict[str, Any],
    target_date: date,
    exchange: str = "NSE",
) -> Tuple[Optional[CalendarDayRecord], Optional[str]]:
    """
    Validate `/v2/market/timings/{date}` payload for `NSE` or `BSE`.

    Empty `data: []` is returned as `(None, "empty_timings_requires_holiday_corroboration")`
    so empty API responses are NEVER treated blindly as proof of a trading day or coverage.
    """
    ex = exchange.strip().upper()
    if ex not in ("NSE", "BSE"):
        return None, f"Unsupported Indian equity exchange '{exchange}'"
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return None, "Invalid Upstox timings status envelope"

    rows = payload.get("data")
    if not isinstance(rows, list):
        return None, "Upstox timings 'data' is not a list"

    if len(rows) == 0:
        return None, "empty_timings_requires_holiday_corroboration"

    ex_rows = [r for r in rows if isinstance(r, dict) and str(r.get("exchange", "")).upper() == ex]
    if not ex_rows:
        return None, f"Target exchange '{ex}' absent from Upstox timings for {target_date.isoformat()}"

    row = ex_rows[0]
    open_t = _epoch_ms_to_ist_time(row.get("start_time"), target_date)
    close_t = _epoch_ms_to_ist_time(row.get("end_time"), target_date)
    if open_t is None or close_t is None or close_t <= open_t:
        return None, (
            f"Invalid Upstox session timing for {ex} on {target_date.isoformat()}: "
            f"start={row.get('start_time')}, end={row.get('end_time')}"
        )

    day_type = "REGULAR" if (open_t == time(9, 15) and close_t == time(15, 30)) else "SPECIAL_TIMING"
    return CalendarDayRecord(
        exchange=ex,
        trading_date=target_date,
        is_trading_day=True,
        day_type=day_type,
        session_open_ist=open_t,
        session_close_ist=close_t,
    ), None


def reconcile_indian_calendar_records(
    candidate_records: List[CalendarDayRecord],
    exchange: str = "NSE",
) -> CalendarReconciliationResult:
    """
    Reconcile parsed provider records against verified official exchange baseline.

    Any conflict on overlapping verified dates quarantines the batch cleanly so unverified
    upstream anomalies cannot silently overwrite confirmed schedules.
    """
    ex = exchange.strip().upper()
    spec = EXCHANGE_CALENDAR_SPECS.get(ex)
    result = CalendarReconciliationResult(status=CalendarSnapshotStatus.ACTIVE)
    seen_dates: Dict[date, CalendarDayRecord] = {}

    for rec in candidate_records:
        if rec.exchange != ex:
            result.errors.append(f"Mismatched exchange {rec.exchange} in {ex} reconciliation batch")
            continue
        if rec.trading_date in seen_dates:
            prev = seen_dates[rec.trading_date]
            if prev != rec:
                result.conflicts.append(
                    f"Conflicting duplicate records for {ex} on {rec.trading_date.isoformat()}"
                )
            continue
        seen_dates[rec.trading_date] = rec

        if spec and spec.coverage_start <= rec.trading_date <= spec.coverage_end:
            dtup = (rec.trading_date.year, rec.trading_date.month, rec.trading_date.day)
            baseline_special = spec.special_sessions.get(dtup)
            baseline_holiday = dtup in spec.confirmed_holidays

            if baseline_special is not None:
                b_open, b_close, _ = baseline_special
                if (not rec.is_trading_day) or rec.session_open_ist != b_open or rec.session_close_ist != b_close:
                    result.conflicts.append(
                        f"{ex} {rec.trading_date.isoformat()} special session mismatch: "
                        f"provider=({rec.is_trading_day}, {rec.session_open_ist}-{rec.session_close_ist}) "
                        f"vs official=(True, {b_open}-{b_close})"
                    )
            elif baseline_holiday and rec.is_trading_day:
                result.conflicts.append(
                    f"{ex} {rec.trading_date.isoformat()} marked trading day by provider but confirmed holiday in baseline"
                )
            elif (not baseline_holiday) and rec.trading_date.weekday() < 5 and (not rec.is_trading_day):
                result.conflicts.append(
                    f"{ex} {rec.trading_date.isoformat()} marked holiday by provider but regular trading day in baseline"
                )

    result.records = sorted(seen_dates.values(), key=lambda r: r.trading_date)
    if result.conflicts or result.errors:
        result.status = CalendarSnapshotStatus.QUARANTINED
        logger.warning(
            "upstox_calendar_snapshot_quarantined",
            exchange=ex,
            conflicts=result.conflicts[:5],
            errors=result.errors[:5],
        )
    return result


async def fetch_upstox_indian_holidays(
    target_date: Optional[date] = None,
    token: Optional[str] = None,
    timeout: float = 10.0,
) -> Optional[Dict[str, Any]]:
    """
    Optional ingestion helper for Upstox public `/v2/market/holidays` endpoint.

    Must ONLY be called from offline/maintenance sync jobs, never from runtime feature,
    indicator, or backtest code paths.
    """
    if target_date is not None and target_date < _CALENDAR_MIN_UPSTOX_DATE:
        return None
    suffix = f"/{target_date.isoformat()}" if target_date else ""
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{UPSTOX_API_BASE}/v2/market/holidays{suffix}", headers=headers)
            if resp.status_code != 200:
                logger.warning("upstox_calendar_fetch_failed", status=resp.status_code, suffix=suffix)
                return None
            return resp.json()
    except Exception as exc:
        logger.warning("upstox_calendar_fetch_error", error=str(exc), suffix=suffix)
        return None
