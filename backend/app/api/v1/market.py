"""
Market data API endpoints.

Provides REST endpoints for:
- Stock quotes (cached, with freshness metadata)
- Historical OHLCV data
- Market indices (NIFTY 50, SENSEX, S&P 500, NASDAQ)
- Stock search
- Technical indicators

All responses include:
- FreshnessMetadata (source, timestamp, staleness flag, delay label)
- Trace ID (from middleware)
- Graceful degradation (cached data if source fails)
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import math

from fastapi import APIRouter, Depends, Query

from app.config import Settings, get_settings
import pandas as pd
from app.core.exceptions import DataSourceError, SymbolNotFoundError
from app.core.logging import get_logger
from app.data.cache import CacheManager
from app.data.market_data_provider import market_data
from app.dependencies import get_redis
from app.models.schemas.market import (
    FreshnessMetadata,
    MarketIndex,
    MarketOverviewResponse,
    OHLCVBar,
    OHLCVResponse,
    SearchResponse,
    SearchResult,
    StockQuote,
    StockQuoteResponse,
)
from app.core.market_calendar import (
    NSE_HOLIDAYS,
    US_HOLIDAYS,
    NYSE_EARLY_CLOSES,
    get_detailed_market_status,
    get_market_state,
    is_nse_holiday,
    is_us_holiday,
    is_us_early_close,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/market", tags=["market"])

# Alias for backwards compatibility with any internal caller
_yahoo_adapter = market_data


def _raise_data_error(symbol: str):
    """Raise the appropriate error when data source returns no data.

    Checks health across underlying providers (Upstox, NSE, TwelveData)
    to detect rate limiting and provider circuit trips.
    """
    is_indian = symbol.upper().endswith(('.NS', '.BO'))
    chain = ["upstox", "nse"] if is_indian else ["twelvedata", "finnhub"]
    health_dict = market_data.get_health()

    is_rate_limited = False
    is_circuit_open = False
    is_recent_failure = False

    for prov in chain:
        h = health_dict.get(prov, {})
        err = str(h.get("last_error_message", "")).lower()
        if any(kw in err for kw in ["rate", "429", "too many", "crumb", "cooldown"]):
            is_rate_limited = True
        if h.get("circuit_state", "closed") != "closed":
            is_circuit_open = True
        if h.get("failure_count", 0) > 0 and h.get("last_failure") is not None:
            is_recent_failure = True

    # Also check TwelveData cooldown directly
    twelvedata_adapter = market_data._twelve
    if not is_indian and twelvedata_adapter:
        try:
            if getattr(twelvedata_adapter, "is_cooling_down", False) or bool(twelvedata_adapter._cache_get("_rate_limit_cooldown")):
                is_rate_limited = True
        except Exception:
            pass

    if is_rate_limited or is_circuit_open or is_recent_failure:
        raise DataSourceError(
            source="MarketDataProvider",
            message=f"Data for '{symbol}' temporarily unavailable — data provider rate limited or failing. Try again in ~60s.",
        )
    raise SymbolNotFoundError(symbol)


# (Exchange calendar & session logic imported from canonical app.core.market_calendar)


def _make_freshness(
    source: str = "MarketDataProvider",
    cache_hit: bool = False,
    quote_timestamp: datetime | str | None = None,
    market_or_symbol: str = "us",
    settings: Settings | None = None,
) -> FreshnessMetadata:
    """Build freshness metadata for a response, evaluating authentic quote age and market session."""
    now_utc = datetime.now(timezone.utc)
    market_state, session_label = get_market_state(market_or_symbol, now_utc)

    # Parse timestamp without fabrication
    ts: datetime | None = None
    if quote_timestamp is not None:
        if isinstance(quote_timestamp, str):
            try:
                ts = datetime.fromisoformat(quote_timestamp)
            except Exception:
                ts = None
        elif isinstance(quote_timestamp, datetime):
            ts = quote_timestamp

        if ts is not None:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            else:
                ts = ts.astimezone(timezone.utc)

    # When exchange is not actively open (closed, pre-market, post-market, holiday, or unknown),
    # market status remains strictly distinct from quote freshness.
    if market_state != "open":
        if market_state == "unknown":
            label = "calendar unknown"
        elif session_label == "Market Holiday":
            label = "market holiday"
        elif market_state in ("pre-market", "pre_open"):
            label = "pre-market"
        elif market_state == "post-market":
            label = "post-market"
        else:
            label = "last close"
        return FreshnessMetadata(
            source=source,
            timestamp=ts,
            is_stale=False,
            delay_label=label,
            cache_hit=cache_hit,
            market_state=market_state,
        )

    # During market hours: evaluate actual provider age if timestamp exists
    source_lower = source.lower()
    is_delayed_source = any(k in source_lower for k in ("twelvedata", "twelve data", "finnhub", "yahoo"))

    if ts is not None:
        age_seconds = max(0.0, (now_utc - ts).total_seconds())
        threshold_seconds = 1800.0 if is_delayed_source else 300.0
        is_stale = age_seconds > threshold_seconds

        if is_stale:
            delay_label = f"~{int(age_seconds // 60)}m delayed (stale)"
        else:
            delay_label = "~15s delayed" if is_delayed_source else "real-time"

        return FreshnessMetadata(
            source=source,
            timestamp=ts,
            is_stale=is_stale,
            delay_label=delay_label,
            cache_hit=cache_hit,
            market_state=market_state,
        )

    # If no provider timestamp: truthful reporting (timestamp=None, delay='timestamp unavailable')
    return FreshnessMetadata(
        source=source,
        timestamp=None,
        is_stale=True,
        delay_label="timestamp unavailable",
        cache_hit=cache_hit,
        market_state=market_state,
    )


@router.get("/quote/{symbol}", response_model=StockQuoteResponse)
async def get_quote(
    symbol: str,
    redis=Depends(get_redis),
    settings: Settings = Depends(get_settings),
):
    """
    Get current stock quote for a symbol.

    Examples:
    - /api/v1/market/quote/RELIANCE.NS (NSE)
    - /api/v1/market/quote/AAPL (US)
    - /api/v1/market/quote/TCS.BO (BSE)
    """
    cache = CacheManager(redis)

    async def _fetch_quote(sym: str = None, symbol: str = None) -> dict | None:
        s = sym or symbol
        res = await market_data.get_quote(s)
        if res and res.available and isinstance(res.data, dict):
            d = dict(res.data)
            d["_source"] = res.source or "MarketDataProvider"
            return d
        return None

    data = await cache.get_or_fetch(
        key=cache.quote_key(symbol),
        fetch_func=_fetch_quote,
        ttl=settings.redis_cache_ttl_tick,
        sym=symbol,
    )

    if data is None:
        _raise_data_error(symbol)

    cache_hit = data.pop("_cache_hit", False)
    source_name = data.pop("_source", None)
    data.pop("_cached_at", None)
    data.pop("_validation", None)  # Validation metadata from DataQualityValidator

    source_label = market_data.get_source_label(symbol, source_name)
    quote_ts = data.get("timestamp")

    return StockQuoteResponse(
        data=StockQuote(**data),
        freshness=_make_freshness(
            source=source_label,
            cache_hit=cache_hit,
            quote_timestamp=quote_ts,
            market_or_symbol=symbol,
        ),
    )


@router.get("/ohlcv/{symbol}", response_model=OHLCVResponse)
async def get_ohlcv(
    symbol: str,
    period: str = Query(default="1mo", description="1d, 5d, 1mo, 3mo, 6mo, 1y, 2y, 5y, max"),
    interval: str = Query(default="1d", description="1m, 5m, 15m, 1h, 1d, 1wk, 1mo"),
    redis=Depends(get_redis),
    settings: Settings = Depends(get_settings),
):
    """Get historical OHLCV data for charting."""
    cache = CacheManager(redis)
    if hasattr(market_data, "get_history_cache_identity"):
        primary_provider, expected_adj = market_data.get_history_cache_identity(symbol, interval)
    else:
        primary_provider, expected_adj = None, "UNVERIFIED"
    cache_key = cache.ohlcv_key(
        symbol,
        period,
        interval,
        adjustment_mode=expected_adj,
        provider=primary_provider,
    )
    cache_hit = False

    def _normalize_ohlcv_bar(raw: dict) -> dict | None:
        if not isinstance(raw, dict):
            return None
        dt_val = (
            raw.get("date")
            or raw.get("Datetime")
            or raw.get("datetime")
            or raw.get("time")
            or raw.get("timestamp")
            or raw.get("t")
        )
        if dt_val is None:
            return None
        if hasattr(dt_val, "isoformat"):
            date_str = dt_val.isoformat()
        elif isinstance(dt_val, (int, float)) and not isinstance(dt_val, bool):
            ts_sec = dt_val / 1000.0 if dt_val > 1e11 else dt_val
            try:
                date_str = datetime.fromtimestamp(ts_sec, tz=timezone.utc).isoformat()
            except Exception:
                date_str = str(dt_val)
        else:
            date_str = str(dt_val)

        def _val(*keys, fallback=0.0):
            for k in keys:
                v = raw.get(k)
                if v is not None and v != "":
                    try:
                        f = float(v)
                        if not (math.isnan(f) or math.isinf(f)):
                            return f
                    except (ValueError, TypeError):
                        pass
            return fallback

        close = _val("close", "Close", "c")
        if close <= 0:
            return None

        open_p = _val("open", "Open", "o", fallback=close)
        high_p = _val("high", "High", "h", fallback=max(open_p, close))
        low_p = _val("low", "Low", "l", fallback=min(open_p, close))
        vol = int(_val("volume", "Volume", "v", "vol", fallback=0))

        if open_p <= 0 or high_p <= 0 or low_p <= 0:
            return None

        return {
            "date": date_str,
            "open": round(open_p, 2),
            "high": round(high_p, 2),
            "low": round(low_p, 2),
            "close": round(close, 2),
            "volume": max(0, vol),
            "adj_close": None,
        }

    from app.data.market_data_provider import (
        AdjustmentMode,
        ensure_consistent_adjustment_mode,
        summarize_ohlcv_diagnostics,
        sync_adjustment_mode_attr,
    )

    # Try cache first (stored as {"bars": [...], "_source": ..., "_adjustment_mode": ...})
    cached = await cache.get(cache_key)
    response_adj = expected_adj
    diag_summary = None
    if cached and "bars" in cached and cached.get("_adjustment_mode") == expected_adj:
        cached.pop("_cache_hit", None)
        cached.pop("_cached_at", None)
        raw_bars = cached["bars"]
        bars = [_normalize_ohlcv_bar(b) for b in raw_bars if _normalize_ohlcv_bar(b)] if isinstance(raw_bars, list) else []
        source_name = cached.get("_source")
        response_adj = cached.get("_adjustment_mode") or AdjustmentMode.UNVERIFIED.value
        diag_summary = summarize_ohlcv_diagnostics(cached.get("_diagnostics"))
        cache_hit = True
    else:
        # Fetch fresh from MarketDataProvider
        result = await market_data.get_history(symbol, period=period, interval=interval)
        if result is None or not result.available or result.data is None:
            _raise_data_error(symbol)

        df = result.data
        source_name = result.source
        raw_diag = getattr(result, "diagnostics", None) or (
            df.attrs.get("normalization_diagnostics") if isinstance(df, pd.DataFrame) else None
        )
        diag_summary = summarize_ohlcv_diagnostics(raw_diag)
        bars = []
        raw_result_adj = getattr(result, "adjustment_mode", None)
        if not isinstance(raw_result_adj, str):
            raw_result_adj = None
        actual_adj = raw_result_adj or AdjustmentMode.UNVERIFIED.value
        if isinstance(df, pd.DataFrame):
            df = sync_adjustment_mode_attr(df, raw_result_adj or AdjustmentMode.UNVERIFIED.value)
            if not df.empty:
                actual_adj = ensure_consistent_adjustment_mode([df], allow_unverified=True).value
            for dt, row in df.iterrows():
                dt_str = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
                bar_dict = {
                    "date": dt_str,
                    "open": row.get("Open") if "Open" in row else row.get("open"),
                    "high": row.get("High") if "High" in row else row.get("high"),
                    "low": row.get("Low") if "Low" in row else row.get("low"),
                    "close": row.get("Close") if "Close" in row else row.get("close"),
                    "volume": row.get("Volume") if "Volume" in row else row.get("volume"),
                }
                norm = _normalize_ohlcv_bar(bar_dict)
                if norm:
                    bars.append(norm)
        elif isinstance(df, dict) and "bars" in df:
            bars = [_normalize_ohlcv_bar(b) for b in df["bars"] if _normalize_ohlcv_bar(b)]
        elif isinstance(df, list):
            bars = [_normalize_ohlcv_bar(b) for b in df if _normalize_ohlcv_bar(b)]

        response_adj = actual_adj
        write_key = cache.ohlcv_key(
            symbol,
            period,
            interval,
            adjustment_mode=actual_adj,
            provider=source_name or primary_provider,
        )
        cache_payload: Dict[str, Any] = {
            "bars": bars,
            "_source": source_name,
            "_adjustment_mode": actual_adj,
        }
        if diag_summary is not None:
            cache_payload["_diagnostics"] = diag_summary
        # Cache as a dict wrapper so CacheManager can add metadata
        await cache.set(
            write_key,
            cache_payload,
            ttl=settings.redis_cache_ttl_indicators,
        )

    source_label = market_data.get_source_label(symbol, source_name)

    valid_bars = []
    for b in bars:
        norm = _normalize_ohlcv_bar(b)
        if norm:
            try:
                valid_bars.append(OHLCVBar(**norm))
            except Exception:
                continue

    return OHLCVResponse(
        symbol=symbol.upper(),
        timeframe=interval,
        adjustment_mode=response_adj,
        data=valid_bars,
        diagnostics=diag_summary,
        freshness=_make_freshness(source=source_label, cache_hit=cache_hit, market_or_symbol=symbol),
    )


@router.get("/indices", response_model=MarketOverviewResponse)
async def get_indices(
    redis=Depends(get_redis),
    settings: Settings = Depends(get_settings),
):
    """Get major market indices: NIFTY 50, SENSEX, S&P 500, NASDAQ."""
    cache = CacheManager(redis)
    cache_key = cache.indices_key()
    cache_hit = False

    # Try cache first
    cached = await cache.get(cache_key)
    if cached and "indices" in cached:
        cached.pop("_cache_hit", None)
        cached.pop("_cached_at", None)
        indices_list = cached["indices"]
        cache_hit = True
    else:
        # Fetch fresh via MarketDataProvider
        indices_list = await market_data.get_market_indices()
        if indices_list:
            await cache.set(cache_key, {"indices": indices_list}, ttl=settings.redis_cache_ttl_tick)
        else:
            indices_list = []

    parsed_indices = []
    for idx in indices_list:
        try:
            if isinstance(idx, dict):
                idx_copy = dict(idx)
                if "value" not in idx_copy or idx_copy["value"] is None:
                    idx_copy["value"] = idx_copy.get("price", 0.0)
                if "change" not in idx_copy or idx_copy["change"] is None:
                    idx_copy["change"] = 0.0
                if "change_percent" not in idx_copy or idx_copy["change_percent"] is None:
                    idx_copy["change_percent"] = 0.0
                parsed_indices.append(MarketIndex(**idx_copy))
            else:
                parsed_indices.append(MarketIndex(**idx))
        except Exception as e:
            logger.warning("skipping_malformed_index", index_data=str(idx)[:200], error=str(e))

    return MarketOverviewResponse(
        indices=parsed_indices,
        freshness=_make_freshness(source="MarketDataProvider", cache_hit=cache_hit),
    )


@router.get("/search", response_model=SearchResponse)
async def search_stocks(
    q: str = Query(description="Search query (stock name or symbol)"),
):
    """Search for stocks by name or symbol."""
    results = await market_data.search(q)

    return SearchResponse(
        query=q,
        results=[SearchResult(**r) for r in results],
    )


@router.get("/company/{symbol}")
async def get_company_info(
    symbol: str,
    redis=Depends(get_redis),
    settings: Settings = Depends(get_settings),
):
    """Get company fundamentals and metadata."""
    cache = CacheManager(redis)

    async def _fetch_company(sym: str = None, symbol: str = None) -> dict | None:
        s = sym or symbol
        res = await market_data.get_company_info(s)
        if res and res.available and isinstance(res.data, dict):
            d = dict(res.data)
            d["_source"] = res.source or "MarketDataProvider"
            return d
        return None

    data = await cache.get_or_fetch(
        key=cache.company_key(symbol),
        fetch_func=_fetch_company,
        ttl=settings.redis_cache_ttl_fundamentals,
        sym=symbol,
    )

    if data is None:
        _raise_data_error(symbol)

    cache_hit = data.pop("_cache_hit", False)
    source_name = data.pop("_source", None)
    data.pop("_cached_at", None)

    source_label = market_data.get_source_label(symbol, source_name)

    return {
        "success": True,
        "data": data,
        "freshness": _make_freshness(source=source_label, cache_hit=cache_hit, market_or_symbol=symbol).model_dump(),
    }


@router.get("/indicators/{symbol}")
async def get_indicators(
    symbol: str,
    redis=Depends(get_redis),
    settings: Settings = Depends(get_settings),
):
    """Get computed technical indicators for a symbol."""
    from app.engines.market.indicators import compute_indicators
    from app.data.market_data_provider import (
        AdjustmentMode,
        ensure_consistent_adjustment_mode,
        sync_adjustment_mode_attr,
    )

    cache = CacheManager(redis)
    if hasattr(market_data, "get_history_cache_identity"):
        primary_provider, expected_adj = market_data.get_history_cache_identity(symbol, "1d")
    else:
        primary_provider, expected_adj = None, AdjustmentMode.UNVERIFIED.value
    ind_cache_key = cache.indicators_key(symbol, adjustment_mode=expected_adj, provider=primary_provider)

    # Try cache first or stampede-protected fetch
    cached = await cache.get(ind_cache_key)
    was_cached = cached is not None
    if not was_cached:
        async def _fetch_and_compute(sym: str = None, symbol: str = None) -> dict | None:
            s = sym or symbol
            res = await market_data.get_history(s, period="3mo", interval="1d")
            if not res or not res.available or res.data is None:
                return None
            df = res.data
            raw_res_adj = getattr(res, "adjustment_mode", None)
            if not isinstance(raw_res_adj, str):
                raw_res_adj = None
            actual_adj = raw_res_adj or AdjustmentMode.UNVERIFIED.value
            bars = []
            if isinstance(df, pd.DataFrame):
                df = sync_adjustment_mode_attr(df, raw_res_adj or AdjustmentMode.UNVERIFIED.value)
                if not df.empty:
                    actual_adj = ensure_consistent_adjustment_mode([df], allow_unverified=True).value
                for _, row in df.iterrows():
                    bars.append({
                        "open": float(row["Open"]),
                        "high": float(row["High"]),
                        "low": float(row["Low"]),
                        "close": float(row["Close"]),
                        "volume": int(row["Volume"]),
                    })
            elif isinstance(df, dict) and "bars" in df:
                bars = df["bars"]
            elif isinstance(df, list):
                bars = df
            computed = compute_indicators(bars)
            if isinstance(computed, dict):
                actual_src = res.source or primary_provider
                computed["_source"] = actual_src
                computed["_adjustment_mode"] = actual_adj
                target_key = cache.indicators_key(s, adjustment_mode=actual_adj, provider=actual_src)
                if target_key != ind_cache_key:
                    computed["_cache_write_key"] = target_key
            return computed

        indicators = await cache.get_or_fetch(
            key=ind_cache_key,
            fetch_func=_fetch_and_compute,
            ttl=settings.redis_cache_ttl_indicators,
            sym=symbol,
        )
    else:
        indicators = cached

    if indicators is None:
        return {
            "success": False,
            "message": "Insufficient data for indicator computation",
        }

    indicators.pop("_cache_hit", None)
    indicators.pop("_cached_at", None)
    indicators.pop("_cache_write_key", None)
    ind_source = indicators.pop("_source", None)
    ind_adj = indicators.pop("_adjustment_mode", None) or AdjustmentMode.UNVERIFIED.value
    indicators.setdefault("adjustment_mode", ind_adj)

    source_label = market_data.get_source_label(symbol, ind_source)

    return {
        "success": True,
        "data": {"symbol": symbol.upper(), **indicators},
        "freshness": _make_freshness(source=source_label, cache_hit=was_cached, market_or_symbol=symbol).model_dump(),
    }


@router.post("/batch-quotes")
async def batch_quotes(
    request: dict,
    redis=Depends(get_redis),
    settings: Settings = Depends(get_settings),
):
    """Batch-fetch quotes for multiple symbols.

    Body: {"symbols": ["RELIANCE.NS", "TCS.NS", ...]}

    Results are cached for 30 seconds.
    """
    symbols = request.get("symbols", [])
    if not symbols:
        return {"success": True, "data": []}

    # Cap at 50 symbols
    symbols = symbols[:50]

    cache = CacheManager(redis)
    cache_key = "batch_quotes:" + ":".join(sorted(s.upper() for s in symbols))

    # Try cache first (30s TTL for dashboard freshness)
    cached = await cache.get(cache_key)
    if cached and "quotes" in cached:
        cached.pop("_cache_hit", None)
        cached.pop("_cached_at", None)
        first_sym = symbols[0] if symbols else "us"
        return {
            "success": True,
            "data": cached["quotes"],
            "count": len(cached["quotes"]),
            "freshness": _make_freshness(source="MarketDataProvider", cache_hit=True, market_or_symbol=first_sym).model_dump(),
        }

    # Fetch fresh via market_data
    quotes = await market_data.get_batch_quotes(symbols)

    if quotes:
        await cache.set(cache_key, {"quotes": quotes}, ttl=30)

    first_sym = symbols[0] if symbols else "us"
    return {
        "success": True,
        "data": quotes,
        "count": len(quotes),
        "freshness": _make_freshness(source="MarketDataProvider", cache_hit=False, market_or_symbol=first_sym).model_dump(),
    }


@router.get("/health")
async def market_health():
    """Health check for the market data subsystem with market states and active sources."""
    health_dict = market_data.get_health()
    all_healthy = any(
        h.get("is_healthy", False) if isinstance(h, dict) else getattr(h, "is_healthy", False)
        for h in health_dict.values()
    ) if health_dict else False

    primary_health = health_dict.get("upstox") or health_dict.get("twelvedata") or {}
    india_detail = get_detailed_market_status("india")
    us_detail = get_detailed_market_status("us")
    india_state, india_label = india_detail.legacy_state, india_detail.label
    us_state, us_label = us_detail.legacy_state, us_detail.label

    active_sources = []
    for name, h in health_dict.items():
        is_up = h.get("is_healthy", False) if isinstance(h, dict) else getattr(h, "is_healthy", False)
        if is_up:
            active_sources.append(market_data.get_source_label("", name))

    return {
        "adapter": primary_health,
        "providers": health_dict,
        "active_sources": active_sources,
        "status": "healthy" if all_healthy else "degraded",
        "markets": {
            "india": {
                "state": india_state,
                "market_status": india_detail.status.value,
                "session": india_label,
                "exchange": india_detail.exchange,
                "timezone": india_detail.timezone,
                "calendar_verified": india_detail.calendar_coverage_verified,
            },
            "us": {
                "state": us_state,
                "market_status": us_detail.status.value,
                "session": us_label,
                "exchange": us_detail.exchange,
                "timezone": us_detail.timezone,
                "calendar_verified": us_detail.calendar_coverage_verified,
            },
        },
    }
