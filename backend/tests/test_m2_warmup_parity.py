from __future__ import annotations

import math
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from app.data.market_data_provider import AdjustmentMode, DataResult, DataStatus
from app.engines.prediction.feature_engineering import (
    ACTIVE_FEATURE_VERSION,
    FEATURE_NAMES,
    MIN_WARMUP_BARS,
    FeatureEngineer,
)
from app.engines.prediction.model import PredictionModel


def _make_trend_df(periods: int, start: str = "2024-06-03") -> pd.DataFrame:
    dates = pd.date_range(start, periods=periods, freq="B", tz="UTC")
    closes = [100.0 + i * 0.4 + math.sin(i * 0.2) * 2.0 for i in range(periods)]
    opens = [c - 0.3 for c in closes]
    highs = [max(o, c) + 0.8 for o, c in zip(opens, closes)]
    lows = [min(o, c) - 0.8 for o, c in zip(opens, closes)]
    vols = [10000.0 + (i % 7) * 500.0 for i in range(periods)]
    df = pd.DataFrame(
        {
            "Open": opens,
            "High": highs,
            "Low": lows,
            "Close": closes,
            "Volume": vols,
        },
        index=dates,
    )
    df.attrs["adjustment_mode"] = AdjustmentMode.SPLIT_ADJUSTED.value
    df.attrs["source"] = "twelvedata"
    return df


@pytest.mark.asyncio
async def test_historical_and_live_reject_99_bars_and_align_at_100_bar_warmup():
    assert MIN_WARMUP_BARS == 100
    fe = FeatureEngineer()

    df_99 = _make_trend_df(99)
    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(df_99, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")),
    ):
        with pytest.raises(ValueError, match="100\\+ daily bars"):
            await fe.build_features("AAPL", period="2y")
        with pytest.raises(ValueError, match="100\\+ daily bars"):
            await fe.build_live_features("AAPL")

    # 130 bars -> 99 burn-in bars dropped + 5 target bars dropped -> 26 historical rows starting at index 99 (bar #100)
    df_130 = _make_trend_df(130)
    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(df_130, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")),
    ):
        X, y = await fe.build_features("AAPL", period="2y")

    assert len(X) == 130 - 99 - 5
    assert X.index[0] == df_130.index[99]
    assert list(X.columns) == list(FEATURE_NAMES)
    assert X.attrs["feature_version"] == ACTIVE_FEATURE_VERSION
    assert X.attrs["min_warmup_bars"] == 100


@pytest.mark.asyncio
async def test_historical_row_vs_live_features_exact_numerical_and_schema_parity():
    fe = FeatureEngineer()
    df_160 = _make_trend_df(160)

    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(df_160, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")),
    ):
        X, _y = await fe.build_features("AAPL", period="2y")

    # Evaluate live features truncated identically at the exact last completed training bar
    target_ts = X.index[-1]
    df_up_to_target = df_160.loc[:target_ts].copy()
    assert len(df_up_to_target) >= 100

    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(df_up_to_target, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")),
    ):
        live_dict = await fe.build_live_features("AAPL")
        live_frame = await fe.build_live_feature_frame("AAPL")

    assert list(live_frame.columns) == list(X.columns)
    assert live_frame.dtypes.to_dict() == X.dtypes.to_dict()
    assert live_frame.attrs["feature_version"] == X.attrs["feature_version"]

    hist_row = X.loc[target_ts]
    for col in FEATURE_NAMES:
        h_val = float(hist_row[col])
        l_val = float(live_dict[col])
        if math.isnan(h_val):
            assert math.isnan(l_val), f"Expected NaN parity for {col}"
        else:
            assert l_val == pytest.approx(h_val, rel=1e-12, abs=1e-12), f"Parity mismatch on {col}"


@pytest.mark.asyncio
async def test_live_features_abstain_when_post_cleaning_observations_drop_below_100():
    fe = FeatureEngineer()
    df_100 = _make_trend_df(100)
    # Corrupt 3 interior closes to NaN so usable observations drop to 97 (< 100)
    df_100.iloc[10:13, df_100.columns.get_loc("Close")] = np.nan

    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(df_100, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")),
    ):
        with pytest.raises(ValueError, match="Insufficient|warm-up"):
            await fe.build_live_features("AAPL")


@pytest.mark.asyncio
async def test_prediction_model_abstains_on_schema_mismatch_or_insufficient_purged_train():
    pm = PredictionModel()

    # Versioned feature frame schema mismatch against FEATURE_NAMES -> must abstain
    bad_X = pd.DataFrame({"wrong_col": np.ones(40)})
    bad_X.attrs["feature_version"] = ACTIVE_FEATURE_VERSION
    bad_X.attrs["adjustment_mode"] = AdjustmentMode.SPLIT_ADJUSTED.value
    y = pd.Series(np.zeros(40))
    mock_xgb = MagicMock()

    with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
         patch.object(pm._feature_engineer, "build_features", AsyncMock(return_value=(bad_X, y))), \
         patch.object(pm._feature_engineer, "build_live_features", AsyncMock(return_value={"wrong_col": 1.0})):
        res = await pm.forecast("AAPL")
        assert res["error"] is True
        assert "schema mismatch" in res["message"].lower()

    # Too few samples remaining after 80/20 split + 5-bar purge (len=15 -> train_end=7 < 10)
    small_X = pd.DataFrame({c: np.ones(15) for c in FEATURE_NAMES})
    small_X.attrs["feature_version"] = ACTIVE_FEATURE_VERSION
    small_X.attrs["adjustment_mode"] = AdjustmentMode.SPLIT_ADJUSTED.value
    small_y = pd.Series(np.zeros(15))
    live_valid = {c: (np.nan if c in {"pe_ratio", "pb_ratio", "market_cap_log"} else 1.0) for c in FEATURE_NAMES}

    with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
         patch.object(pm._feature_engineer, "build_features", AsyncMock(return_value=(small_X, small_y))), \
         patch.object(pm._feature_engineer, "build_live_features", AsyncMock(return_value=live_valid)):
        res = await pm.forecast("TEST_SHORT")
        assert res["error"] is True
        assert "insufficient" in res["message"].lower()
