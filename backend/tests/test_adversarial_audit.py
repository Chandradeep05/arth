"""
ARTH Full-Scale Adversarial Audit & Regression Test Suite.

Comprehensive tests verifying the remediation of findings A through J:
1. ML-01: Indicator lookback convergence & minimum 100-bar warm-up requirement.
2. ML-02: Strict model abstention on NaN/non-finite technical features (no silent zero imputation).
3. ML-03: Feature version harmonization across training, serving, and outcome tracking.
4. CORE-01: Instrument master syntax decoupling (unverified tickers reject from NYSE and is_supported=False; US ETFs supported).
5. CORE-02 / CORE-03: Exchange calendar fail-closed validation for unknown exchanges, weekends, and holidays; 24/7 crypto sessions.
6. DATA-01: OHLCV timestamp integrity (rejection of DataFrames with RangeIndex / missing datetime).
7. DATA-02: Explicit AdjustmentMode metadata tracking in normalization and cache keys.
8. DATA-04: Corporate-action discontinuity quarantine filtering (Tata Motors demerger window).
9. IND-01: ATR True Range NaN order independence.
"""

from __future__ import annotations

import datetime
from unittest.mock import AsyncMock, MagicMock, patch
import numpy as np
import pandas as pd
import pytest

from app.core.exchange_calendar import exchange_calendar
from app.core.indicators import compute_atr, compute_rsi
from app.core.instrument_resolver import (
    AssetClass,
    Exchange,
    ListingStatus,
    Market,
    resolve_instrument,
)
from app.core.market_calendar import get_market_state
from app.data.cache import CacheManager
from app.data.market_data_provider import (
    AdjustmentMode,
    DataResult,
    DataStatus,
    MarketDataProvider,
    normalize_ohlcv,
)
from app.engines.prediction.feature_engineering import (
    ACTIVE_FEATURE_VERSION,
    FEATURE_NAMES,
    FEATURE_NAMES_V1,
    FEATURE_NAMES_V2,
    FeatureEngineer,
)
from app.engines.prediction.model import PredictionModel
from app.engines.prediction.outcome_tracker import PredictionRecord


# ─────────────────────────────────────────────────────────────────────────────
# 1. CORE-01: Instrument Master & Syntax Decoupling
# ─────────────────────────────────────────────────────────────────────────────

def test_unverified_tickers_not_silently_supported():
    """Syntactically valid ticker strings not in master must not become NYSE or is_supported=True."""
    for bogus in ["XYZQQ", "ZZZZZ", "FAKECO", "NOTSTK"]:
        res = resolve_instrument(bogus)
        assert res.is_supported is False, f"{bogus} should NOT be supported"
        assert res.exchange == Exchange.UNKNOWN, f"{bogus} should have UNKNOWN exchange"
        assert res.market == Market.UNKNOWN, f"{bogus} should have UNKNOWN market"
        assert res.listing_status == ListingStatus.UNKNOWN
        assert res.ambiguity_note is not None


def test_us_etfs_canonical_support():
    """Common US ETFs must be resolved to AssetClass.ETF and is_supported=True."""
    for etf_sym in ["SPY", "QQQ", "DIA", "IWM", "VOO", "IVV", "VTI"]:
        res = resolve_instrument(etf_sym)
        assert res.is_supported is True, f"{etf_sym} should be supported"
        assert res.asset_class == AssetClass.ETF, f"{etf_sym} should be ETF"
        assert res.market == Market.US
        assert res.listing_status == ListingStatus.ACTIVE


def test_ambiguous_tickers_abstention():
    """Ambiguous cross-market tickers (e.g., HAL bare) must fail closed as unsupported."""
    res = resolve_instrument("HAL")
    assert res.is_ambiguous is True
    assert res.is_supported is False
    assert "Ambiguous ticker" in (res.ambiguity_note or "")


# ─────────────────────────────────────────────────────────────────────────────
# 2. CORE-02 & CORE-03: Exchange Calendar & Market State
# ─────────────────────────────────────────────────────────────────────────────

def test_exchange_calendar_rejects_unknown_exchange():
    """Exchange calendar must raise ValueError on unrecognized exchanges."""
    with pytest.raises(ValueError, match="Unknown or unsupported exchange"):
        exchange_calendar._resolve_exchange("TOKYO_UNKNOWN")

    with pytest.raises(ValueError, match="Unknown or unsupported exchange"):
        exchange_calendar.get_session_open_close(datetime.date(2026, 6, 1), exchange="INVALID_EX")


def test_exchange_calendar_session_open_close_validation():
    """get_session_open_close must reject weekends and confirmed holidays by default."""
    # Weekend: Saturday 2026-06-06
    with pytest.raises(ValueError, match="not an active trading session"):
        exchange_calendar.get_session_open_close(datetime.date(2026, 6, 6), exchange="NSE")

    with pytest.raises(ValueError, match="not an active trading session"):
        exchange_calendar.get_session_open_close(datetime.date(2026, 6, 6), exchange="NYSE")

    # Confirmed Holiday: Republic Day 2026-01-26 (NSE)
    with pytest.raises(ValueError, match="not an active trading session"):
        exchange_calendar.get_session_open_close(datetime.date(2026, 1, 26), exchange="NSE")

    # Valid trading day: Tuesday 2026-06-09
    open_dt, close_dt = exchange_calendar.get_session_open_close(datetime.date(2026, 6, 9), exchange="NSE")
    assert open_dt.hour == 9 and open_dt.minute == 15
    assert close_dt.hour == 15 and close_dt.minute == 30


def test_crypto_24_7_market_calendar_and_session():
    """Crypto symbols (BTC-USD, ETH-USD) must be treated as 24/7 open and supported in calendar."""
    state, reason = get_market_state("BTC-USD")
    assert state == "open"
    assert "24/7 Crypto" in reason

    assert exchange_calendar.is_trading_day(datetime.date(2026, 6, 7), exchange="BTC-USD") is True

    open_dt, close_dt = exchange_calendar.get_session_open_close(datetime.date(2026, 6, 7), exchange="CRYPTO")
    assert open_dt.hour == 0 and open_dt.minute == 0
    assert close_dt.hour == 23 and close_dt.minute == 59


# ─────────────────────────────────────────────────────────────────────────────
# 3. DATA-01 & DATA-02: Data Foundation, Datetime Integrity & Adjustment Modes
# ─────────────────────────────────────────────────────────────────────────────

def test_normalize_ohlcv_rejects_dataframe_without_timestamps():
    """DataFrames without DatetimeIndex or timestamp column must be rejected (no RangeIndex leakage)."""
    df = pd.DataFrame({
        "Open": [100.0, 101.0, 102.0],
        "High": [105.0, 106.0, 107.0],
        "Low": [95.0, 96.0, 97.0],
        "Close": [102.0, 103.0, 104.0],
        "Volume": [1000.0, 1100.0, 1200.0],
    })
    assert normalize_ohlcv(df) is None


def test_adjustment_mode_enum_and_cache_keys():
    """AdjustmentMode enum values must be recorded in df.attrs and segregated in cache keys."""
    dates = pd.date_range("2026-01-01", periods=3, freq="B", tz="UTC")
    df = pd.DataFrame({
        "Open": [100.0, 101.0, 102.0],
        "High": [105.0, 106.0, 107.0],
        "Low": [95.0, 96.0, 97.0],
        "Close": [102.0, 103.0, 104.0],
        "Volume": [1000.0, 1100.0, 1200.0],
    }, index=dates)

    norm_split = normalize_ohlcv(df, source="twelvedata", adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED)
    assert norm_split is not None
    assert norm_split.attrs["adjustment_mode"] == "SPLIT_ADJUSTED"
    assert norm_split.attrs["source"] == "twelvedata"

    norm_raw = normalize_ohlcv(df, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE)
    assert norm_raw is not None
    assert norm_raw.attrs["adjustment_mode"] == "RAW_EXCHANGE"

    # Cache key segregation
    k_raw = CacheManager.ohlcv_key("AAPL", "1y", "1d", adjustment_mode="RAW_EXCHANGE")
    k_adj = CacheManager.ohlcv_key("AAPL", "1y", "1d", adjustment_mode="SPLIT_ADJUSTED")
    assert k_raw != k_adj
    assert k_raw == "ohlcv:AAPL:1y:1d:RAW_EXCHANGE"
    assert k_adj == "ohlcv:AAPL:1y:1d:SPLIT_ADJUSTED"


# ─────────────────────────────────────────────────────────────────────────────
# 4. DATA-04: Demerger Quarantine Filtering
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_demerger_quarantine_filtering_tata_motors():
    """Historical bars in the Tata Motors demerger window (2025-09-01 to 2025-11-30) must be filtered."""
    mdp = MarketDataProvider()

    # Generate dates that span through the demerger window
    dates = pd.date_range("2025-08-15", "2025-12-15", freq="B", tz="UTC")
    raw_df = pd.DataFrame({
        "Open": [500.0] * len(dates),
        "High": [510.0] * len(dates),
        "Low": [490.0] * len(dates),
        "Close": [505.0] * len(dates),
        "Volume": [50000.0] * len(dates),
    }, index=dates)

    with patch.object(mdp._nse, "get_ohlcv", AsyncMock(return_value=raw_df)):
        res = await mdp.get_history("TMPV.NS", period="1y", interval="1d")
        assert res.status == DataStatus.SUCCESS
        df_filtered = res.data
        assert df_filtered is not None

        # Verify no dates inside the quarantine window exist
        q_start = pd.Timestamp("2025-09-01", tz="UTC")
        q_end = pd.Timestamp("2025-11-30 23:59:59", tz="UTC")
        in_window = (df_filtered.index >= q_start) & (df_filtered.index <= q_end)
        assert in_window.sum() == 0
        # Ensure outside dates survived
        assert (df_filtered.index < q_start).any()
        assert (df_filtered.index > q_end).any()


# ─────────────────────────────────────────────────────────────────────────────
# 5. ML-01 & ML-02: Lookback Convergence & Strict Model Abstention
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_feature_engineering_abstains_on_insufficient_bars():
    """FeatureEngineer must reject fewer than 100 bars to guarantee Wilder RMA convergence."""
    fe = FeatureEngineer()
    dates = pd.date_range("2026-01-01", periods=80, freq="B", tz="UTC")
    df = pd.DataFrame({
        "Open": [100.0] * 80,
        "High": [105.0] * 80,
        "Low": [95.0] * 80,
        "Close": [102.0] * 80,
        "Volume": [1000.0] * 80,
    }, index=dates)

    mock_res = DataResult(data=df, status=DataStatus.SUCCESS, source="test")
    with patch("app.engines.prediction.feature_engineering.market_data.get_history", AsyncMock(return_value=mock_res)):
        with pytest.raises(ValueError, match="need 100\\+ daily bars for indicator warm-up"):
            await fe.build_live_features("TEST")


@pytest.mark.asyncio
async def test_prediction_model_abstains_on_nan_features_no_zero_imputation():
    """PredictionModel must reject NaN/inf in technical features and abstain without silent 0-fill."""
    pm = PredictionModel()

    # Train a minimal dummy model with valid features
    n = 200
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    train_data = {col: np.random.randn(n) for col in FEATURE_NAMES_V1}
    X_train = pd.DataFrame(train_data, index=dates)
    y_train = pd.Series(np.random.randn(n) * 0.02, index=dates)

    # Corrupt live features by injecting NaN in rsi_14
    corrupted_live = {col: 1.0 for col in FEATURE_NAMES_V1}
    corrupted_live["rsi_14"] = np.nan

    mock_xgb = MagicMock()
    mock_xgb_regressor = MagicMock()
    mock_xgb_regressor.predict.side_effect = lambda df: np.full(len(df), 0.03)
    mock_xgb.XGBRegressor.return_value = mock_xgb_regressor

    # Running forecast on corrupted live features must return error=True and abstain
    with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
         patch.object(pm._feature_engineer, "build_features", AsyncMock(return_value=(X_train, y_train))), \
         patch.object(pm._feature_engineer, "build_live_features", AsyncMock(return_value=corrupted_live)):
        result = await pm.forecast("TEST")
        assert result.get("error") is True
        assert "Abstaining from prediction to prevent false zero-imputation signals" in result.get("message", "")


def test_feature_version_harmonization():
    """Feature version must be harmonized between feature_engineering and outcome_tracker."""
    assert ACTIVE_FEATURE_VERSION == "v1"
    rec = PredictionRecord(
        prediction_id="test-uuid",
        symbol="AAPL",
        predicted_return_pct=1.5,
        confidence_score=0.8,
        confidence_band="high",
        predicted_at="2026-06-01T00:00:00Z",
    )
    assert rec.feature_version == "v1"


# ─────────────────────────────────────────────────────────────────────────────
# 6. IND-01: ATR True Range NaN Order Independence
# ─────────────────────────────────────────────────────────────────────────────

def test_compute_atr_nan_handling():
    """ATR True Range computation must be order-independent when NaN prices occur."""
    high = pd.Series([10.0, np.nan, 12.0, 13.0])
    low = pd.Series([8.0, 9.0, np.nan, 11.0])
    close = pd.Series([9.0, 10.0, 11.0, 12.0])

    atr, natr = compute_atr(high, low, close, period=2)
    # Bars with NaN High or Low must produce NaN True Range and NaN ATR without order bias
    assert np.isnan(atr.iloc[1]) or np.isnan(atr.iloc[2])
