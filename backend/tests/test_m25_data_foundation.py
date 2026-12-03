"""
Unit tests for ARTH Milestone M2.5: Data Foundation Remediation.

Validates:
1. Unified OHLCV Normalization parity between DataFrames, dicts, and lists.
2. Physical OHLC consistency validation (High >= Low, High >= Open, High >= Close, etc.).
3. Price positivity and non-negative volume filtering.
4. Timestamp sorting and deduplication.
5. Provider adjustment metadata recording in DataFrame attributes.
6. Indian index batch routing in market data provider.
7. Feature engineering abstention (no silent zero imputation on missing/unwarmed indicators).
8. Train/serve lookback parity (1y / 250+ bars) and scale-invariant feature definitions.
"""

from __future__ import annotations

import datetime
from unittest.mock import AsyncMock, MagicMock, patch
import numpy as np
import pandas as pd
import pytest

from app.data.market_data_provider import (
    DataResult,
    DataStatus,
    MarketDataProvider,
    normalize_ohlcv,
)
from app.engines.prediction.feature_engineering import (
    FEATURE_NAMES,
    FEATURE_NAMES_V1,
    FEATURE_NAMES_V2,
    FeatureEngineer,
)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Unified OHLCV Normalization Tests
# ─────────────────────────────────────────────────────────────────────────────

def _make_sample_raw_bars():
    base = datetime.datetime(2026, 1, 1, 9, 30)
    bars = []
    for i in range(10):
        t = (base + datetime.timedelta(days=i)).isoformat()
        bars.append({
            "timestamp": t,
            "open": 100.0 + i,
            "high": 105.0 + i,
            "low": 95.0 + i,
            "close": 102.0 + i,
            "volume": 1000.0 + i * 50,
        })
    return bars


def test_normalize_ohlcv_dataframe_list_parity():
    """DataFrames and lists of dicts must pass through identical normalization and yield identical output."""
    raw_list = _make_sample_raw_bars()
    raw_df = pd.DataFrame(raw_list)

    df_from_list = normalize_ohlcv(raw_list, source="test", adjustment_mode="SPLIT_ADJUSTED")
    df_from_df = normalize_ohlcv(raw_df, source="test", adjustment_mode="SPLIT_ADJUSTED")

    assert df_from_list is not None
    assert df_from_df is not None
    pd.testing.assert_frame_equal(df_from_list, df_from_df)
    assert df_from_list.attrs.get("adjustment_mode") == "SPLIT_ADJUSTED"
    assert df_from_df.attrs.get("adjustment_mode") == "SPLIT_ADJUSTED"
    assert df_from_list.attrs.get("source") == "test"


def test_normalize_ohlcv_physical_violations_filtered():
    """Physical OHLC consistency violations (High < Low, High < Open, Low > Close) must be filtered out."""
    # High < Low -> invalid, returns None when all rows are invalid
    bad_hl = [{
        "timestamp": "2026-01-01T10:00:00",
        "open": 100.0,
        "high": 90.0,
        "low": 95.0,
        "close": 92.0,
        "volume": 100.0,
    }]
    assert normalize_ohlcv(bad_hl) is None

    # High < Open -> invalid
    bad_ho = [{
        "timestamp": "2026-01-01T10:00:00",
        "open": 110.0,
        "high": 105.0,
        "low": 95.0,
        "close": 100.0,
        "volume": 100.0,
    }]
    assert normalize_ohlcv(bad_ho) is None

    # Low > Close -> invalid
    bad_lc = [{
        "timestamp": "2026-01-01T10:00:00",
        "open": 100.0,
        "high": 105.0,
        "low": 95.0,
        "close": 90.0,
        "volume": 100.0,
    }]
    assert normalize_ohlcv(bad_lc) is None


def test_normalize_ohlcv_negative_price_and_volume():
    """Negative prices or negative volume must be rejected (returning None if all rows invalid)."""
    bad_price = [{
        "timestamp": "2026-01-01T10:00:00",
        "open": -10.0,
        "high": 10.0,
        "low": -20.0,
        "close": 5.0,
        "volume": 100.0,
    }]
    assert normalize_ohlcv(bad_price) is None

    bad_vol = [{
        "timestamp": "2026-01-01T10:00:00",
        "open": 10.0,
        "high": 15.0,
        "low": 8.0,
        "close": 12.0,
        "volume": -50.0,
    }]
    assert normalize_ohlcv(bad_vol) is None


def test_normalize_ohlcv_sorting_and_deduplication():
    """Unordered bars must be sorted chronologically and duplicates deduplicated."""
    t1 = "2026-01-01T10:00:00"
    t2 = "2026-01-02T10:00:00"
    t3 = "2026-01-03T10:00:00"

    bars = [
        {"timestamp": t2, "open": 102.0, "high": 105.0, "low": 98.0, "close": 101.0, "volume": 100.0},
        {"timestamp": t1, "open": 100.0, "high": 103.0, "low": 97.0, "close": 99.0, "volume": 100.0},
        # Duplicate timestamp t2 with newer close and volume
        {"timestamp": t2, "open": 102.0, "high": 106.0, "low": 98.0, "close": 103.0, "volume": 150.0},
        {"timestamp": t3, "open": 104.0, "high": 107.0, "low": 101.0, "close": 105.0, "volume": 120.0},
    ]

    norm = normalize_ohlcv(bars)
    assert norm is not None
    assert len(norm) == 3
    # Ascending sort
    assert norm.index[0] == pd.to_datetime(t1, utc=True)
    assert norm.index[1] == pd.to_datetime(t2, utc=True)
    assert norm.index[2] == pd.to_datetime(t3, utc=True)
    # Deduplication kept last
    assert norm["Close"].iloc[1] == 103.0
    assert norm["Volume"].iloc[1] == 150.0


# ─────────────────────────────────────────────────────────────────────────────
# 2. Indian Index Batch Routing
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_batch_quotes_indian_index_routing():
    """Verify Indian indices (^NSEI, ^BSESN) route to Indian provider and not TwelveData."""
    provider = MarketDataProvider()

    mock_upstox = AsyncMock()
    mock_upstox.get_quote = AsyncMock(return_value={"price": 25000.0, "change": 100.0, "change_percent": 0.4})

    mock_twelve = AsyncMock()
    mock_twelve.get_batch_quotes = AsyncMock(return_value=[{"symbol": "AAPL", "price": 220.0}])

    provider._twelve = mock_twelve
    with patch.object(provider, "_get_upstox", return_value=mock_upstox):
        quotes = await provider.get_batch_quotes(["^NSEI", "RELIANCE.NS", "AAPL", "^GSPC"])

        # Upstox should be called for ^NSEI and RELIANCE.NS
        upstox_symbols = [call.args[0] for call in mock_upstox.get_quote.call_args_list]
        assert "^NSEI" in upstox_symbols
        assert "RELIANCE.NS" in upstox_symbols

        # TwelveData should be called for US symbols (AAPL, ^GSPC)
        td_symbols = mock_twelve.get_batch_quotes.call_args[0][0]
        assert "AAPL" in td_symbols
        assert "^GSPC" in td_symbols
        assert "^NSEI" not in td_symbols


# ─────────────────────────────────────────────────────────────────────────────
# 3. Feature Engineering Parity & Abstention
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_feature_engineering_abstention_on_unwarmed_indicators():
    """When indicator series cannot be computed, build_live_features must raise ValueError (no silent 0.0)."""
    # Create insufficient length data (e.g. only 20 bars, while MACD requires 35+)
    insufficient_bars = [
        {
            "Open": 100.0 + i,
            "High": 105.0 + i,
            "Low": 95.0 + i,
            "Close": 102.0 + i,
            "Volume": 1000.0,
        }
        for i in range(20)
    ]
    df = pd.DataFrame(insufficient_bars)

    mock_result = DataResult(
        data=df,
        status=DataStatus.SUCCESS,
        source="test",
    )

    fe = FeatureEngineer()
    with patch("app.engines.prediction.feature_engineering.market_data.get_history", AsyncMock(return_value=mock_result)):
        with pytest.raises(ValueError, match="need 100\\+ daily bars for indicator warm-up"):
            await fe.build_live_features("TEST")


@pytest.mark.asyncio
async def test_feature_engineering_lookback_parity():
    """Feature engineering build_live_features requests 1y lookback (~252 bars) for warm-up parity."""
    # Create 260 valid bars
    bars = [
        {
            "Open": 100.0 + i * 0.1,
            "High": 105.0 + i * 0.1,
            "Low": 95.0 + i * 0.1,
            "Close": 102.0 + i * 0.1,
            "Volume": 1000.0 + i * 10,
        }
        for i in range(260)
    ]
    df = pd.DataFrame(bars)
    dates = pd.date_range("2025-01-01", periods=260, freq="B")
    df.index = dates
    df.attrs["adjustment_mode"] = "RAW_EXCHANGE"

    mock_result = DataResult(
        data=df,
        status=DataStatus.SUCCESS,
        source="test",
        adjustment_mode="RAW_EXCHANGE",
    )

    fe = FeatureEngineer()
    mock_history = AsyncMock(return_value=mock_result)
    with patch("app.engines.prediction.feature_engineering.market_data.get_history", mock_history):
        feats = await fe.build_live_features("RELIANCE.NS")
        # Verify get_history was called with period="1y"
        mock_history.assert_awaited_once_with("RELIANCE.NS", period="1y", interval="1d")
        assert "rsi_14" in feats
        assert "macd_signal" in feats
        assert "macd_signal_norm" in feats
        assert "bb_position" in feats


def test_feature_names_v2_scale_invariance():
    """FEATURE_NAMES_V2 includes scale-invariant macd_signal_norm."""
    assert "macd_signal_norm" in FEATURE_NAMES_V2
    assert "macd_signal" in FEATURE_NAMES_V1
    assert "macd_signal_norm" not in FEATURE_NAMES_V1


# ─────────────────────────────────────────────────────────────────────────────
# 9. ARTH-50 Benchmark & Cohort Invariant Verification
# ─────────────────────────────────────────────────────────────────────────────

def test_arth50_canonical_composition_and_pinned_hash():
    """Verify ARTH-50 benchmark composition: 50 unique instruments, 25 NSE, 25 US, and literal SHA-256."""
    from app.core.arth50 import (
        ARTH_50_SYMBOLS,
        PINNED_ARTH_50_HASH,
        ARTH_50_HASH,
        get_arth50_indian_symbols,
        get_arth50_us_symbols,
    )
    from app.core.instrument_resolver import resolve_instrument, Market

    # 1. Exact count and uniqueness
    assert len(ARTH_50_SYMBOLS) == 50
    assert len(set(ARTH_50_SYMBOLS)) == 50

    # 2. Balanced 25 IN / 25 US split
    in_syms = get_arth50_indian_symbols()
    us_syms = get_arth50_us_symbols()
    assert len(in_syms) == 25
    assert len(us_syms) == 25
    assert len(in_syms) + len(us_syms) == 50

    for sym in in_syms:
        assert sym.endswith(".NS")
        res = resolve_instrument(sym)
        assert res.market == Market.IN
        assert res.is_supported is True

    for sym in us_syms:
        assert not sym.endswith(".NS")
        res = resolve_instrument(sym)
        assert res.market == Market.US
        assert res.is_supported is True

    # 3. Literal pinned hash verification
    assert ARTH_50_HASH == PINNED_ARTH_50_HASH
    assert PINNED_ARTH_50_HASH == "e4a8efc14cbe1a8fbb9c7db48dd578ce658f50fd7c1440eb1766fdfef37da2c3"

    # 4. Cohort is benchmark only, not product allowlist
    # High-profile active instruments not in ARTH-50 must remain supported
    res_dis = resolve_instrument("DIS")
    assert res_dis.is_supported is True
    res_wipro = resolve_instrument("WIPRO.NS")
    assert res_wipro.is_supported is True


def test_normalize_ohlcv_rejects_missing_datetime():
    """DataFrames without DatetimeIndex or timestamp column must be rejected (no RangeIndex leakage)."""
    df_no_dt = pd.DataFrame({
        "Open": [100.0, 101.0],
        "High": [105.0, 106.0],
        "Low": [95.0, 96.0],
        "Close": [102.0, 103.0],
        "Volume": [1000.0, 1100.0],
    })
    # Has valid OHLCV columns, but only RangeIndex(0, 2)
    assert normalize_ohlcv(df_no_dt) is None


# ─────────────────────────────────────────────────────────────────────────────
# 10. TwelveData AdjustmentMode & Request Parameter Semantics
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("interval,expected_td_interval", [
    ("1d", "1day"),
    ("1wk", "1week"),
    ("1mo", "1month"),
])
async def test_twelvedata_daily_weekly_monthly_sends_adjust_splits(interval, expected_td_interval):
    """
    TwelveData /time_series supports adjust=splits for daily, weekly, and monthly bars.
    Adapter must explicitly send adjust='splits' and label metadata SPLIT_ADJUSTED.
    """
    from app.data.adapters.twelvedata import TwelveDataAdapter, _cache

    _cache.clear()
    adapter = TwelveDataAdapter()
    captured_calls = []

    async def fake_throttled(endpoint, params, cache_key=None, cache_ttl=0, quota_count=1):
        captured_calls.append((endpoint, dict(params), cache_key))
        return {
            "values": [
                {"datetime": "2026-01-05", "open": "200.0", "high": "205.0", "low": "198.0", "close": "203.0", "volume": "5000"},
                {"datetime": "2026-01-02", "open": "199.0", "high": "204.0", "low": "197.0", "close": "201.0", "volume": "4800"},
            ]
        }

    with patch.object(adapter, "_throttled_request", side_effect=fake_throttled):
        adapter_res = await adapter.get_ohlcv("AAPL", period="1mo", interval=interval)

    assert len(captured_calls) == 1
    endpoint, req_params, _ = captured_calls[0]
    assert endpoint == "time_series"
    assert req_params["interval"] == expected_td_interval
    assert req_params.get("adjust") == "splits"
    assert adapter_res is not None
    assert adapter_res.get("adjustment_mode") == "SPLIT_ADJUSTED"

    # End-to-end MarketDataProvider.get_history preserves SPLIT_ADJUSTED
    provider = MarketDataProvider.__new__(MarketDataProvider)
    provider._twelve = MagicMock()
    provider._twelve.get_ohlcv = AsyncMock(return_value=adapter_res)
    provider._nse = MagicMock()
    provider._get_upstox = MagicMock(return_value=None)
    provider._normalize_symbol = lambda s: s
    provider._get_chain = lambda s, op: ["twelvedata"]

    hist_res = await provider.get_history("AAPL", period="1mo", interval=interval)
    assert hist_res.status == DataStatus.SUCCESS
    assert hist_res.data is not None and not hist_res.data.empty
    assert hist_res.data.attrs.get("adjustment_mode") == "SPLIT_ADJUSTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("interval,expected_td_interval", [
    ("1h", "1h"),
    ("5m", "5min"),
    ("15m", "15min"),
    ("1m", "1min"),
    ("4h", "1day"),  # unrecognized fallback interval must NOT be promoted to SPLIT_ADJUSTED
])
async def test_twelvedata_intraday_and_unknown_intervals_do_not_claim_split_adjusted(interval, expected_td_interval):
    """
    Per TwelveData docs, intraday bars are unadjusted (not split-adjusted).
    Adapter must NOT send adjust=splits for intraday/unknown intervals, and
    MarketDataProvider must label them UNVERIFIED (never SPLIT_ADJUSTED or RAW_EXCHANGE).
    """
    from app.data.adapters.twelvedata import TwelveDataAdapter, _cache

    _cache.clear()
    adapter = TwelveDataAdapter()
    captured_calls = []

    async def fake_throttled(endpoint, params, cache_key=None, cache_ttl=0, quota_count=1):
        captured_calls.append((endpoint, dict(params), cache_key))
        return {
            "values": [
                {"datetime": "2026-01-05", "open": "200.0", "high": "205.0", "low": "198.0", "close": "203.0", "volume": "5000"},
            ]
        }

    with patch.object(adapter, "_throttled_request", side_effect=fake_throttled):
        adapter_res = await adapter.get_ohlcv("AAPL", period="1mo", interval=interval)

    assert len(captured_calls) == 1
    endpoint, req_params, _ = captured_calls[0]
    assert endpoint == "time_series"
    assert req_params["interval"] == expected_td_interval
    assert "adjust" not in req_params
    assert adapter_res is not None
    assert adapter_res.get("adjustment_mode") == "UNVERIFIED"

    # MarketDataProvider must preserve UNVERIFIED (both with dict response and legacy list response)
    provider = MarketDataProvider.__new__(MarketDataProvider)
    provider._twelve = MagicMock()
    provider._twelve.get_ohlcv = AsyncMock(return_value=adapter_res["bars"])
    provider._nse = MagicMock()
    provider._get_upstox = MagicMock(return_value=None)
    provider._normalize_symbol = lambda s: s
    provider._get_chain = lambda s, op: ["twelvedata"]

    hist_res = await provider.get_history("AAPL", period="1mo", interval=interval)
    assert hist_res.status == DataStatus.SUCCESS
    actual_mode = hist_res.data.attrs.get("adjustment_mode")
    assert actual_mode == "UNVERIFIED", (
        f"Intraday/unrecognized TwelveData interval '{interval}' must be UNVERIFIED, got '{actual_mode}'"
    )
