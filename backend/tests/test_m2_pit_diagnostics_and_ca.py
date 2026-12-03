from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from app.core.instrument_resolver import (
    detect_unexplained_price_discontinuities,
    get_corporate_actions,
    quarantine_corporate_action_bars,
    segment_ohlcv_by_continuity,
)
from app.core.pit import (
    PointInTimeError,
    enforce_fundamentals_cutoff,
    enforce_news_cutoff,
    enforce_ohlcv_cutoff,
    parse_pit_timestamp,
    resolve_bar_pit_timestamps,
)
from app.data.market_data_provider import (
    AdjustmentMode,
    DataResult,
    DataStatus,
    MarketDataProvider,
    OHLCVNormalizationDiagnostics,
    normalize_ohlcv,
    normalize_ohlcv_with_diagnostics,
)
from app.engines.prediction.backtester import Backtester
from app.engines.prediction.feature_engineering import FeatureEngineer
from app.engines.sentiment.engine import SentimentEngine


def _make_clean_df(start: str, periods: int, base_price: float = 100.0) -> pd.DataFrame:
    dates = pd.date_range(start, periods=periods, freq="B", tz="UTC")
    closes = [base_price + i * 0.5 for i in range(periods)]
    return pd.DataFrame(
        {
            "Open": [c - 0.5 for c in closes],
            "High": [c + 1.0 for c in closes],
            "Low": [c - 1.0 for c in closes],
            "Close": closes,
            "Volume": [10000.0 + i * 100 for i in range(periods)],
        },
        index=dates,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Finding 4: Point-in-Time Timestamps & Cutoffs
# ─────────────────────────────────────────────────────────────────────────────


def test_pit_daily_midnight_does_not_leak_before_exchange_close():
    # TwelveData / NSE daily bar labeled as 2025-01-15T00:00:00Z
    in_meta = resolve_bar_pit_timestamps("2025-01-15T00:00:00Z", "RELIANCE.NS", "1d")
    assert in_meta.available_at == datetime(2025, 1, 15, 10, 0, tzinfo=timezone.utc)  # 15:30 IST

    # Upstox daily bar labeled 2025-01-15T00:00:00+05:30 (18:30Z on Jan 14) must map to Jan 15 15:30 IST
    upstox_meta = resolve_bar_pit_timestamps("2025-01-15T00:00:00+05:30", "RELIANCE.NS", "1d")
    assert upstox_meta.available_at == datetime(2025, 1, 15, 10, 0, tzinfo=timezone.utc)

    # US winter (EST = UTC-5 -> 16:00 ET = 21:00Z) vs US summer (EDT = UTC-4 -> 16:00 ET = 20:00Z)
    us_winter = resolve_bar_pit_timestamps("2025-01-15T00:00:00Z", "AAPL", "1d")
    assert us_winter.available_at == datetime(2025, 1, 15, 21, 0, tzinfo=timezone.utc)

    us_summer = resolve_bar_pit_timestamps("2025-07-15T00:00:00Z", "AAPL", "1d")
    assert us_summer.available_at == datetime(2025, 7, 15, 20, 0, tzinfo=timezone.utc)

    # US early close Friday after Thanksgiving 2024-11-29: 13:00 EST = 18:00Z
    early_close = resolve_bar_pit_timestamps("2024-11-29T00:00:00Z", "AAPL", "1d")
    assert early_close.available_at == datetime(2024, 11, 29, 18, 0, tzinfo=timezone.utc)

    # Intraday 15m bar completes at open + 15m
    intra = resolve_bar_pit_timestamps("2025-01-15T09:30:00+05:30", "RELIANCE.NS", "15m")
    assert intra.bar_end_timestamp == datetime(2025, 1, 15, 4, 15, tzinfo=timezone.utc)


def test_pit_rejects_naive_cutoff_and_filters_future_ohlcv():
    with pytest.raises(PointInTimeError):
        parse_pit_timestamp("2025-01-15T10:00:00", require_tz=True)

    with pytest.raises(PointInTimeError):
        parse_pit_timestamp(datetime(2025, 1, 15, 10, 0), require_tz=True)

    df = _make_clean_df("2025-01-13", 5)  # Jan 13, 14, 15, 16, 17 midnight UTC
    # At 2025-01-15 09:59 UTC (15:29 IST), Jan 15 has NOT closed yet -> only Jan 13, Jan 14 eligible
    filtered_before = enforce_ohlcv_cutoff(df, "RELIANCE.NS", "2025-01-15T09:59:00Z", interval="1d")
    assert list(filtered_before.index.strftime("%Y-%m-%d")) == ["2025-01-13", "2025-01-14"]

    # At 2025-01-15 10:00 UTC (15:30 IST), Jan 15 IS available
    filtered_at = enforce_ohlcv_cutoff(df, "RELIANCE.NS", "2025-01-15T10:00:00Z", interval="1d")
    assert list(filtered_at.index.strftime("%Y-%m-%d")) == ["2025-01-13", "2025-01-14", "2025-01-15"]


def test_pit_news_and_fundamentals_cutoff_enforcement():
    cutoff = datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)
    past_ts = int(datetime(2025, 6, 15, 8, 0, tzinfo=timezone.utc).timestamp())
    future_ts = int(datetime(2025, 6, 15, 12, 1, tzinfo=timezone.utc).timestamp())

    news = [
        {"title": "Past bullish rally", "providerPublishTime": past_ts},
        {"title": "Future beat surge", "providerPublishTime": future_ts},
        {"title": "Undated rumor", "providerPublishTime": 0},
        {"title": "Naive string", "published_at": "2025-06-15T08:00:00"},
    ]
    kept, stats = enforce_news_cutoff(news, cutoff)
    assert len(kept) == 1
    assert kept[0]["title"] == "Past bullish rally"
    assert stats["excluded_future_timestamp"] == 1
    assert stats["excluded_missing_timestamp"] == 1
    assert stats["excluded_invalid_timestamp"] == 1

    # Unversioned live snapshot fundamentals must be withheld under historical cutoff
    no_pit_data, diag_missing = enforce_fundamentals_cutoff({"pe_ratio": 25.4}, cutoff)
    assert no_pit_data == {}
    assert diag_missing["excluded_missing_pit_timestamp"] is True

    # Future-dated fundamentals must be withheld
    future_fund, diag_future = enforce_fundamentals_cutoff({"pe_ratio": 25.4, "as_of": "2025-06-16"}, cutoff)
    assert future_fund == {}
    assert diag_future["excluded_future_fundamentals"] is True

    # Past-dated fundamentals accepted
    valid_fund, diag_ok = enforce_fundamentals_cutoff({"pe_ratio": 25.4, "as_of": "2025-06-14"}, cutoff)
    assert valid_fund["pe_ratio"] == 25.4
    assert diag_ok["pit_enforced"] is True


@pytest.mark.asyncio
async def test_sentiment_engine_pit_cutoff_determinism():
    cutoff = datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)
    past_ts = int(datetime(2025, 6, 15, 6, 0, tzinfo=timezone.utc).timestamp())
    future_ts = int(datetime(2025, 6, 15, 18, 0, tzinfo=timezone.utc).timestamp())

    mock_data = MagicMock()
    mock_data.get_company_info = AsyncMock(return_value=DataResult({"name": "Apple"}, DataStatus.SUCCESS, "finnhub"))
    mock_data.get_news = AsyncMock(
        return_value=DataResult(
            [
                {"title": "Strong profit growth beat", "publisher": "Reuters", "providerPublishTime": past_ts},
                {"title": "Massive fraud crash warning", "publisher": "Reuters", "providerPublishTime": future_ts},
            ],
            DataStatus.SUCCESS,
            "finnhub",
        )
    )

    class _NoopRedis:
        async def get(self, k):
            return None

        async def setex(self, k, t, v):
            return True

    engine = SentimentEngine()
    engine._data = mock_data

    with patch("app.dependencies.get_redis", AsyncMock(return_value=_NoopRedis())), \
         patch("time.time", return_value=future_ts + 86400):
        out = await engine.analyze("AAPL", information_cutoff=cutoff)

    assert out["news_count"] == 1
    assert out["overall_score"] > 0  # Future bearish article excluded
    assert out["computed_at"] == cutoff.isoformat()
    # 6h old relative to cutoff (exp(-0.005 * 6) = 0.97), NOT >30h from fake wall clock!
    assert out["sources"][0]["time_decay"] >= 0.96


@pytest.mark.asyncio
async def test_backtester_propagates_information_cutoff_without_disk_pollution():
    cutoff = "2025-06-15T12:00:00Z"
    df_full = _make_clean_df("2024-06-03", 300, base_price=150.0)

    seen_cutoffs = []

    async def _fake_get_history(symbol, period="2y", interval="1d", information_cutoff=None):
        seen_cutoffs.append(information_cutoff)
        out = enforce_ohlcv_cutoff(df_full, symbol, information_cutoff, interval=interval) if information_cutoff else df_full
        return DataResult(out, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")

    mock_xgb = MagicMock()
    mock_reg = MagicMock()
    mock_reg.predict.return_value = np.array([0.02])
    mock_xgb.XGBRegressor.return_value = mock_reg

    bt = Backtester()
    with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
         patch("app.engines.prediction.feature_engineering.market_data.get_history", side_effect=_fake_get_history), \
         patch.object(bt, "_save_result") as mock_save:
        res = await bt.run_backtest("AAPL", lookback_days=20, information_cutoff=cutoff)

    assert not res.get("error")
    assert seen_cutoffs == [cutoff]
    mock_save.assert_not_called()


# ─────────────────────────────────────────────────────────────────────────────
# Finding 5: OHLCV Normalization Diagnostics
# ─────────────────────────────────────────────────────────────────────────────


def test_normalize_ohlcv_with_diagnostics_captures_all_anomaly_categories():
    raw_rows = [
        {"date": "bad-date", "open": 100, "high": 101, "low": 99, "close": 100, "volume": 10},  # invalid timestamp
        {"date": "2025-01-03", "open": 100, "high": 105, "low": 95, "close": 102, "volume": 1000},  # out of order vs Jan 2
        {"date": "2025-01-02", "open": 100, "high": 102, "low": 98, "close": 101, "volume": 900},   # earlier date later in payload
        {"date": "2025-01-04", "open": "bad", "high": 105, "low": 95, "close": 102, "volume": 1000},  # non_numeric
        {"date": "2025-01-05", "open": float("inf"), "high": 105, "low": 95, "close": 102, "volume": 1000},  # non_finite
        {"date": "2025-01-06", "open": -10, "high": 105, "low": 95, "close": 102, "volume": 1000},  # non_positive_price
        {"date": "2025-01-07", "open": 100, "high": 105, "low": 95, "close": 102, "volume": -5},  # negative_volume
        {"date": "2025-01-08", "open": 100, "high": 99, "low": 95, "close": 102, "volume": 500},  # High < Close (OHLC violation)
        {"date": "2025-01-03", "open": 100, "high": 106, "low": 95, "close": 103, "volume": 1200},  # duplicate timestamp
    ]
    df, diag = normalize_ohlcv_with_diagnostics(raw_rows, source="upstox", adjustment_mode=AdjustmentMode.UNVERIFIED.value)

    assert isinstance(diag, OHLCVNormalizationDiagnostics)
    assert df is not None
    assert diag.input_rows == 9
    assert diag.valid_rows == 2
    assert diag.dropped_rows == 7
    assert diag.invalid_timestamps == 1
    assert diag.non_numeric_or_null_rows == 1
    assert diag.non_finite_rows == 1
    assert diag.non_positive_price_rows == 1
    assert diag.negative_volume_rows == 1
    assert diag.ohlc_consistency_violations == 1
    assert diag.duplicate_timestamps == 1
    assert diag.was_deduplicated is True
    assert diag.was_sorted is True
    assert diag.out_of_order_rows >= 1
    assert df.attrs["normalization_diagnostics"]["dropped_rows"] == 7
    # Backward-compatible wrapper produces identical DataFrame
    legacy = normalize_ohlcv(raw_rows, source="upstox", adjustment_mode=AdjustmentMode.UNVERIFIED.value)
    pd.testing.assert_frame_equal(df, legacy)


# ─────────────────────────────────────────────────────────────────────────────
# Finding 6: Corporate Action Quarantine & Cross-Window Continuity
# ─────────────────────────────────────────────────────────────────────────────


def test_corporate_action_lookup_quarantine_and_discontinuity_segmentation():
    assert len(get_corporate_actions("TATAMOTORS")) == 1
    assert len(get_corporate_actions("TMPV.NS")) == 1
    assert len(get_corporate_actions("TMCV.NS")) == 1

    # Boundary-spanning window around Tata Motors demerger (2025-10-24)
    # Includes pre-window bars (Aug 2025), quarantine bars (Sep-Nov 2025), and post bars (Dec 2025)
    dates = pd.date_range("2025-07-01", "2026-01-31", freq="B", tz="UTC")
    prices = [700.0 if d < pd.Timestamp("2025-10-24", tz="UTC") else 400.0 for d in dates]
    raw = pd.DataFrame(
        {
            "Open": prices,
            "High": [p + 5.0 for p in prices],
            "Low": [p - 5.0 for p in prices],
            "Close": prices,
            "Volume": [50000.0] * len(dates),
        },
        index=dates,
    )
    raw.attrs["adjustment_mode"] = AdjustmentMode.RAW_EXCHANGE.value

    filtered, q_records = quarantine_corporate_action_bars(raw, "TMPV.NS")
    assert q_records and q_records[0]["quarantined_bars"] > 0
    assert q_records[0]["boundary_crossed"] is True

    segments = segment_ohlcv_by_continuity(filtered, symbol="TMPV.NS")
    assert len(segments) == 2
    assert segments[0].index.max() < pd.Timestamp("2025-09-01", tz="UTC")
    assert segments[1].index.min() > pd.Timestamp("2025-11-30", tz="UTC")


def test_unexplained_price_discontinuity_detected_without_false_split_and_resets_live():
    df = _make_clean_df("2025-01-01", 120, base_price=1000.0)
    # Inject a sudden -55% unadjusted drop on bar 90 with RAW_EXCHANGE (post-break only 30 bars)
    df.iloc[90:, df.columns.get_loc("Open")] *= 0.45
    df.iloc[90:, df.columns.get_loc("High")] *= 0.45
    df.iloc[90:, df.columns.get_loc("Low")] *= 0.45
    df.iloc[90:, df.columns.get_loc("Close")] *= 0.45
    df.attrs["adjustment_mode"] = AdjustmentMode.RAW_EXCHANGE.value

    events = detect_unexplained_price_discontinuities(df, symbol="FAKE.NS", adjustment_mode="RAW_EXCHANGE")
    assert len(events) == 1
    assert events[0].classification == "unverified_price_discontinuity"
    assert events[0].action_required == "quarantine_and_reset_rolling"

    segments = segment_ohlcv_by_continuity(df, symbol="FAKE.NS", adjustment_mode="RAW_EXCHANGE")
    assert len(segments) == 2
    assert len(segments[0]) == 90
    assert len(segments[1]) == 30


@pytest.mark.asyncio
async def test_feature_engineer_resets_rolling_across_quarantined_and_broken_segments():
    # Two clean blocks >= 100 bars separated by a demerger quarantine break (prior to 2025-09-01 and after 2025-11-30)
    seg1 = _make_clean_df("2025-03-03", 130, base_price=700.0)
    seg1 = seg1[seg1.index < pd.Timestamp("2025-09-01", tz="UTC")]
    assert len(seg1) >= 120
    seg2 = _make_clean_df("2025-12-01", 130, base_price=400.0)
    combined = pd.concat([seg1, seg2])
    combined.attrs["adjustment_mode"] = AdjustmentMode.RAW_EXCHANGE.value

    fe = FeatureEngineer()
    with patch("app.engines.prediction.feature_engineering.market_data.get_history", AsyncMock(return_value=DataResult(combined, DataStatus.SUCCESS, "nse", adjustment_mode="RAW_EXCHANGE"))):
        X, y = await fe.build_features("TMPV.NS", period="2y")

    # No row inside seg1's tail 5 bars may bridge into seg2, and seg2 must re-warm for 100 bars before emitting rows!
    seg1_tail_start = seg1.index[-5]
    assert not ((X.index >= seg1_tail_start) & (X.index < seg2.index[0])).any()
    assert X[X.index >= seg2.index[0]].index.min() >= seg2.index[99]

    # Live features must reset to latest post-demerger segment and abstain when that segment < 100 bars!
    short_post = pd.concat([seg1, _make_clean_df("2025-12-01", 80, base_price=400.0)])
    short_post.attrs["adjustment_mode"] = AdjustmentMode.RAW_EXCHANGE.value
    with patch("app.engines.prediction.feature_engineering.market_data.get_history", AsyncMock(return_value=DataResult(short_post, DataStatus.SUCCESS, "nse", adjustment_mode="RAW_EXCHANGE"))):
        with pytest.raises(ValueError, match="100\\+ daily bars.*continuous"):
            await fe.build_live_features("TMPV.NS")
