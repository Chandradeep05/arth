from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from app.api.v1.market import get_ohlcv
from app.data.cache import CacheManager
from app.data.market_data_provider import (
    AdjustmentMode,
    AdjustmentModeConflictError,
    DataStatus,
    MarketDataProvider,
    ensure_consistent_adjustment_mode,
    normalize_ohlcv,
)
from app.engines.risk.engine import RiskEngine


def _sample_bars(n: int = 30) -> list[dict]:
    dates = pd.date_range("2025-01-01", periods=n, freq="B", tz="UTC")
    return [
        {
            "date": d.isoformat(),
            "open": 100.0 + i,
            "high": 102.0 + i,
            "low": 99.0 + i,
            "close": 101.0 + i,
            "volume": 1000 + i * 10,
        }
        for i, d in enumerate(dates)
    ]


def test_adjustment_mode_enum_and_consistency_guard():
    assert AdjustmentMode.DIVIDEND_ADJUSTED.value == "DIVIDEND_ADJUSTED"
    assert AdjustmentMode.SPLIT_ADJUSTED.value == "SPLIT_ADJUSTED"
    assert AdjustmentMode.RAW_EXCHANGE.value == "RAW_EXCHANGE"
    assert AdjustmentMode.UNVERIFIED.value == "UNVERIFIED"

    bars = _sample_bars(10)
    df_split_a = normalize_ohlcv(bars, source="twelvedata", adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED)
    df_split_b = normalize_ohlcv(bars, source="twelvedata", adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED)
    df_raw = normalize_ohlcv(bars, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE)
    df_unv = normalize_ohlcv(bars, source="upstox", adjustment_mode=AdjustmentMode.UNVERIFIED)

    assert ensure_consistent_adjustment_mode([df_split_a, df_split_b]) == AdjustmentMode.SPLIT_ADJUSTED

    with pytest.raises(AdjustmentModeConflictError, match="Incompatible OHLCV adjustment modes"):
        ensure_consistent_adjustment_mode([df_split_a, df_raw])

    with pytest.raises(AdjustmentModeConflictError, match="UNVERIFIED"):
        ensure_consistent_adjustment_mode([df_unv])

    assert ensure_consistent_adjustment_mode([df_unv], allow_unverified=True) == AdjustmentMode.UNVERIFIED

    df_no_attr = df_split_a.copy()
    df_no_attr.attrs.pop("adjustment_mode", None)
    with pytest.raises(AdjustmentModeConflictError, match="missing attrs"):
        ensure_consistent_adjustment_mode([df_no_attr])


def test_cache_key_segregates_provider_and_adjustment_mode():
    # Backward compatibility when provider omitted
    assert CacheManager.ohlcv_key("AAPL", "1y", "1d", adjustment_mode="RAW_EXCHANGE") == "ohlcv:AAPL:1y:1d:RAW_EXCHANGE"

    k_td_daily = CacheManager.ohlcv_key("RELIANCE.NS", "1y", "1d", adjustment_mode="SPLIT_ADJUSTED", provider="twelvedata")
    k_td_intra = CacheManager.ohlcv_key("RELIANCE.NS", "1y", "15m", adjustment_mode="UNVERIFIED", provider="twelvedata")
    k_upstox = CacheManager.ohlcv_key("RELIANCE.NS", "1y", "1d", adjustment_mode="UNVERIFIED", provider="upstox")
    k_nse = CacheManager.ohlcv_key("RELIANCE.NS", "1y", "1d", adjustment_mode="RAW_EXCHANGE", provider="nse")

    assert len({k_td_daily, k_td_intra, k_upstox, k_nse}) == 4


@pytest.mark.asyncio
async def test_upstox_candles_labeled_unverified_even_on_success():
    provider = MarketDataProvider()
    upstox_mock = MagicMock()
    # Even if an adapter dict returned an unverified adjustment hint, Upstox policy remains UNVERIFIED
    upstox_mock.get_ohlcv = AsyncMock(return_value={"bars": _sample_bars(15), "adjustment_mode": "RAW_EXCHANGE"})
    provider._get_upstox = lambda: upstox_mock
    provider._get_chain = lambda symbol, cap: ["upstox"]

    res = await provider.get_history("RELIANCE.NS", period="3mo", interval="1d")
    assert res.status == DataStatus.SUCCESS
    assert res.source == "upstox"
    assert res.adjustment_mode == AdjustmentMode.UNVERIFIED.value
    assert res.data.attrs["adjustment_mode"] == AdjustmentMode.UNVERIFIED.value


@pytest.mark.asyncio
async def test_twelvedata_daily_vs_intraday_and_nse_adjustment_policy():
    provider = MarketDataProvider()
    bars = _sample_bars(12)
    provider._twelve.get_ohlcv = AsyncMock(return_value={"bars": bars})
    provider._nse.get_ohlcv = AsyncMock(return_value={"bars": bars})

    provider._get_chain = lambda symbol, cap: ["twelvedata"]
    res_daily = await provider.get_history("AAPL", period="3mo", interval="1d")
    assert res_daily.adjustment_mode == AdjustmentMode.SPLIT_ADJUSTED.value
    assert res_daily.data.attrs["adjustment_mode"] == AdjustmentMode.SPLIT_ADJUSTED.value

    res_intra = await provider.get_history("AAPL", period="5d", interval="15m")
    assert res_intra.adjustment_mode == AdjustmentMode.UNVERIFIED.value
    assert res_intra.data.attrs["adjustment_mode"] == AdjustmentMode.UNVERIFIED.value

    provider._get_chain = lambda symbol, cap: ["nse"]
    res_nse = await provider.get_history("TCS.NS", period="3mo", interval="1d")
    assert res_nse.adjustment_mode == AdjustmentMode.RAW_EXCHANGE.value
    assert res_nse.data.attrs["adjustment_mode"] == AdjustmentMode.RAW_EXCHANGE.value


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str):
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None):
        self.store[key] = value
        return True

    async def setex(self, key: str, ttl: int, value: str):
        self.store[key] = value
        return True

    async def delete(self, key: str):
        self.store.pop(key, None)
        return 1


@pytest.mark.asyncio
async def test_risk_engine_preserves_provenance_and_segregates_fallback_cache():
    bars = _sample_bars(30)
    df_nse = normalize_ohlcv(bars, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)

    data_mock = MagicMock()
    data_mock.get_history_cache_identity = MagicMock(return_value=("twelvedata", AdjustmentMode.SPLIT_ADJUSTED.value))
    data_mock.get_company_info = AsyncMock(
        return_value=MagicMock(available=True, data={"metrics": {"beta": 1.1}}, source="finnhub")
    )
    # Fallback actually came from NSE RAW_EXCHANGE instead of primary twelvedata SPLIT_ADJUSTED
    data_mock.get_history = AsyncMock(
        return_value=MagicMock(
            available=True,
            data=df_nse,
            source="nse",
            adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value,
        )
    )

    redis = _FakeRedis()
    engine = RiskEngine()
    engine._data = data_mock
    seen_ohlcv = []

    from app.data import market_data_provider as mdp_mod
    real_norm = mdp_mod.normalize_ohlcv

    def _spy_norm(*args, **kwargs):
        res = real_norm(*args, **kwargs)
        seen_ohlcv.append(res)
        return res

    with patch("app.dependencies.get_redis", new=AsyncMock(return_value=redis)), \
         patch("app.data.market_data_provider.normalize_ohlcv", side_effect=_spy_norm):
        report = await engine.compute_risk("RELIANCE.NS")

    assert "composite_score" in report
    assert seen_ohlcv, "RiskEngine should reconstruct OHLCV DataFrame"
    assert seen_ohlcv[-1].attrs["source"] == "nse"
    assert seen_ohlcv[-1].attrs["adjustment_mode"] == AdjustmentMode.RAW_EXCHANGE.value

    expected_td_key = CacheManager.ohlcv_key("RELIANCE.NS", "3mo", "1d", adjustment_mode="SPLIT_ADJUSTED", provider="twelvedata")
    actual_nse_key = CacheManager.ohlcv_key("RELIANCE.NS", "3mo", "1d", adjustment_mode="RAW_EXCHANGE", provider="nse")
    # Primary cache slot must NOT be polluted by fallback provider payload
    assert expected_td_key not in redis.store
    assert actual_nse_key in redis.store


@pytest.mark.asyncio
async def test_market_ohlcv_endpoint_segregates_fallback_cache_key():
    from app.config import Settings

    bars = _sample_bars(15)
    df_upstox = normalize_ohlcv(bars, source="upstox", adjustment_mode=AdjustmentMode.UNVERIFIED.value)

    data_mock = MagicMock()
    data_mock.get_history_cache_identity = MagicMock(return_value=("twelvedata", AdjustmentMode.SPLIT_ADJUSTED.value))
    data_mock.get_history = AsyncMock(
        return_value=MagicMock(
            available=True,
            data=df_upstox,
            source="upstox",
            adjustment_mode=AdjustmentMode.UNVERIFIED.value,
        )
    )
    data_mock.get_source_label = MagicMock(return_value="Upstox (Unverified Adj)")
    redis = _FakeRedis()

    with patch("app.api.v1.market.market_data", data_mock):
        resp = await get_ohlcv(
            symbol="RELIANCE.NS",
            period="3mo",
            interval="1d",
            redis=redis,
            settings=Settings(),
        )
    assert len(resp.data) == 15

    td_key = CacheManager.ohlcv_key("RELIANCE.NS", "3mo", "1d", adjustment_mode="SPLIT_ADJUSTED", provider="twelvedata")
    upstox_key = CacheManager.ohlcv_key("RELIANCE.NS", "3mo", "1d", adjustment_mode="UNVERIFIED", provider="upstox")
    assert td_key not in redis.store
    assert upstox_key in redis.store
    assert resp.adjustment_mode == AdjustmentMode.UNVERIFIED.value


@pytest.mark.asyncio
async def test_prediction_model_rejects_mixed_mode_and_accepts_same_mode():
    import numpy as np
    from app.data.market_data_provider import DataResult
    from app.engines.prediction.model import PredictionModel

    bars = _sample_bars(240)
    df_raw_2y = normalize_ohlcv(bars, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)
    df_split_1y = normalize_ohlcv(bars[-150:], source="twelvedata", adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED.value)
    df_raw_1y = normalize_ohlcv(bars[-150:], source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)

    async def _mixed_hist(symbol, period="1y", interval="1d", **kw):
        if period == "2y":
            return DataResult(df_raw_2y, DataStatus.SUCCESS, "nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)
        return DataResult(df_split_1y, DataStatus.SUCCESS, "twelvedata", adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED.value)

    mock_xgb = MagicMock()
    mock_xgb.XGBRegressor.return_value.predict.side_effect = lambda d: np.zeros(len(d))

    pm = PredictionModel()
    with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
         patch("app.engines.prediction.feature_engineering.market_data.get_history", side_effect=_mixed_hist):
        res_mixed = await pm.forecast("RELIANCE.NS")
    assert res_mixed["error"] is True
    assert res_mixed.get("abstained") is True
    assert res_mixed.get("reason_code") == "ADJUSTMENT_MODE_CONFLICT"

    async def _same_hist(symbol, period="1y", interval="1d", **kw):
        df = df_raw_2y if period == "2y" else df_raw_1y
        return DataResult(df, DataStatus.SUCCESS, "nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)

    pm_same = PredictionModel()
    with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
         patch("app.engines.prediction.feature_engineering.market_data.get_history", side_effect=_same_hist), \
         patch("app.data.market_data_provider.market_data.get_quote", AsyncMock(return_value=DataResult({"price": 150.0}, DataStatus.SUCCESS, "nse"))):
        res_same = await pm_same.forecast("RELIANCE.NS")
    assert not res_same.get("error")
    assert res_same["model_info"]["adjustment_mode"] == AdjustmentMode.RAW_EXCHANGE.value


@pytest.mark.asyncio
async def test_feature_engineer_and_backtester_reject_unverified_and_missing_adjustment():
    from app.data.market_data_provider import DataResult
    from app.engines.prediction.backtester import Backtester
    from app.engines.prediction.feature_engineering import FeatureEngineer

    bars = _sample_bars(240)
    df_unv = normalize_ohlcv(bars, source="upstox", adjustment_mode=AdjustmentMode.UNVERIFIED.value)
    df_missing = normalize_ohlcv(bars, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)
    df_missing.attrs.pop("adjustment_mode", None)

    fe = FeatureEngineer()
    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(df_unv, DataStatus.SUCCESS, "upstox", adjustment_mode=AdjustmentMode.UNVERIFIED.value)),
    ):
        with pytest.raises(AdjustmentModeConflictError, match="UNVERIFIED"):
            await fe.build_features("RELIANCE.NS")
        with pytest.raises(AdjustmentModeConflictError, match="UNVERIFIED"):
            await fe.build_live_features("RELIANCE.NS")

    # RAW_EXCHANGE + UNVERIFIED direct cross-check
    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(df_unv, DataStatus.SUCCESS, "upstox", adjustment_mode=AdjustmentMode.UNVERIFIED.value)),
    ):
        with pytest.raises(AdjustmentModeConflictError):
            await fe.build_live_features("RELIANCE.NS", expected_adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)

    # SPLIT_ADJUSTED vs RAW_EXCHANGE direct cross-check
    df_raw = normalize_ohlcv(bars, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)
    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(df_raw, DataStatus.SUCCESS, "nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)),
    ):
        with pytest.raises(AdjustmentModeConflictError, match="Incompatible"):
            await fe.build_live_features("RELIANCE.NS", expected_adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED.value)

    # Missing adjustment_mode attr rejected
    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(df_missing, DataStatus.SUCCESS, "unknown", adjustment_mode=None)),
    ):
        with pytest.raises(AdjustmentModeConflictError, match="missing"):
            await fe.build_features("RELIANCE.NS")

    bt = Backtester()
    mock_xgb = MagicMock()
    with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
         patch(
             "app.engines.prediction.feature_engineering.market_data.get_history",
             AsyncMock(return_value=DataResult(df_unv, DataStatus.SUCCESS, "upstox", adjustment_mode=AdjustmentMode.UNVERIFIED.value)),
         ):
        bt_res = await bt.run_backtest("RELIANCE.NS")
    assert bt_res["error"] is True
    assert bt_res.get("abstained") is True
    assert bt_res.get("reason_code") == "ADJUSTMENT_MODE_CONFLICT"


@pytest.mark.asyncio
async def test_market_data_require_verified_adjustment_skips_unverified_and_indicators_segregate():
    from app.api.v1.market import get_indicators
    from app.config import Settings

    provider = MarketDataProvider()
    bars = _sample_bars(40)
    upstox_mock = MagicMock()
    upstox_mock.get_ohlcv = AsyncMock(return_value={"bars": bars})
    provider._get_upstox = lambda: upstox_mock
    provider._nse.get_ohlcv = AsyncMock(return_value={"bars": bars})
    provider._get_chain = lambda symbol, cap: ["upstox", "nse"]

    # Verified mode skips Upstox (UNVERIFIED) and falls back cleanly to NSE (RAW_EXCHANGE)
    res_verified = await provider.get_history("RELIANCE.NS", period="3mo", interval="1d", require_verified_adjustment=True)
    assert res_verified.status == DataStatus.SUCCESS
    assert res_verified.source == "nse"
    assert res_verified.adjustment_mode == AdjustmentMode.RAW_EXCHANGE.value

    # If only Upstox exists, verified mode refuses cleanly
    provider._get_chain = lambda symbol, cap: ["upstox"]
    res_blocked = await provider.get_history("RELIANCE.NS", period="3mo", interval="1d", require_verified_adjustment=True)
    assert res_blocked.status == DataStatus.UNSUPPORTED_CAPABILITY
    assert res_blocked.data is None

    # /indicators fallback segregates cache key by actual provider & adjustment_mode
    df_nse = normalize_ohlcv(bars, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)
    ind_mock = MagicMock()
    ind_mock.get_history_cache_identity = MagicMock(return_value=("twelvedata", AdjustmentMode.SPLIT_ADJUSTED.value))
    ind_mock.get_history = AsyncMock(
        return_value=MagicMock(available=True, data=df_nse, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)
    )
    ind_mock.get_source_label = MagicMock(return_value="NSE India")
    redis = _FakeRedis()

    with patch("app.api.v1.market.market_data", ind_mock):
        ind_resp = await get_indicators(symbol="RELIANCE.NS", redis=redis, settings=Settings())
    assert ind_resp["success"] is True
    assert ind_resp["data"]["adjustment_mode"] == AdjustmentMode.RAW_EXCHANGE.value
    assert CacheManager.indicators_key("RELIANCE.NS", adjustment_mode="SPLIT_ADJUSTED", provider="twelvedata") not in redis.store
    assert CacheManager.indicators_key("RELIANCE.NS", adjustment_mode="RAW_EXCHANGE", provider="nse") in redis.store


@pytest.mark.asyncio
async def test_unattributed_payload_defaults_unverified_and_zero_toctou_primary_write():
    from app.config import Settings

    # Unattributed DataFrame (missing both df.attrs['adjustment_mode'] and DataResult.adjustment_mode)
    # must NEVER silently adopt expected_adj ("SPLIT_ADJUSTED"); must report UNVERIFIED.
    bars = _sample_bars(30)
    dates = pd.date_range("2025-01-01", periods=30, freq="B", tz="UTC")
    df_unattributed = pd.DataFrame(
        {
            "Open": [b["open"] for b in bars],
            "High": [b["high"] for b in bars],
            "Low": [b["low"] for b in bars],
            "Close": [b["close"] for b in bars],
            "Volume": [b["volume"] for b in bars],
        },
        index=dates,
    )
    assert "adjustment_mode" not in df_unattributed.attrs

    class _SpyRedis(_FakeRedis):
        def __init__(self) -> None:
            super().__init__()
            self.write_log: list[str] = []

        async def set(self, key: str, value: str, ex: int | None = None):
            self.write_log.append(key)
            return await super().set(key, value, ex=ex)

        async def setex(self, key: str, ttl: int, value: str):
            self.write_log.append(key)
            return await super().setex(key, ttl, value)

    redis_ohlcv = _SpyRedis()
    mock_md = MagicMock()
    mock_md.get_history_cache_identity = MagicMock(return_value=("twelvedata", AdjustmentMode.SPLIT_ADJUSTED.value))
    mock_md.get_history = AsyncMock(
        return_value=MagicMock(available=True, data=df_unattributed, source="unknown_feed", adjustment_mode=None)
    )
    mock_md.get_source_label = MagicMock(return_value="Unknown")

    with patch("app.api.v1.market.market_data", mock_md):
        resp = await get_ohlcv("AAPL", period="3mo", interval="1d", redis=redis_ohlcv, settings=Settings())
    assert resp.adjustment_mode == AdjustmentMode.UNVERIFIED.value

    # RiskEngine zero TOCTOU: primary key must NEVER even be touched in write_log on fallback!
    redis_risk = _SpyRedis()
    df_nse = normalize_ohlcv(bars, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)
    risk_md = MagicMock()
    risk_md.get_history_cache_identity = MagicMock(return_value=("twelvedata", AdjustmentMode.SPLIT_ADJUSTED.value))
    risk_md.get_company_info = AsyncMock(return_value=MagicMock(available=True, data={"metrics": {"beta": 1.0}}, source="finnhub"))
    risk_md.get_history = AsyncMock(
        return_value=MagicMock(available=True, data=df_nse, source="nse", adjustment_mode=AdjustmentMode.RAW_EXCHANGE.value)
    )
    engine = RiskEngine()
    engine._data = risk_md
    with patch("app.dependencies.get_redis", AsyncMock(return_value=redis_risk)):
        risk_out = await engine.compute_risk("RELIANCE.NS")
    td_key = CacheManager.ohlcv_key("RELIANCE.NS", "3mo", "1d", adjustment_mode="SPLIT_ADJUSTED", provider="twelvedata")
    assert td_key not in redis_risk.write_log
    assert risk_out["ohlcv_adjustment_mode"] == AdjustmentMode.RAW_EXCHANGE.value
