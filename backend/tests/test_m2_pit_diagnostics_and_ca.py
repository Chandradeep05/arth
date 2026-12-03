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


def test_pit_rejects_compact_dates_and_normalizes_unix_and_date_consistency():
    from datetime import date

    for bad_compact in ("20260115", 20260115, "19991231", "0"):
        with pytest.raises(PointInTimeError):
            parse_pit_timestamp(bad_compact, require_tz=True)

    sec_dt = parse_pit_timestamp(1736899200, require_tz=True)
    ms_dt = parse_pit_timestamp(1736899200000, require_tz=True)
    assert sec_dt == datetime(2025, 1, 15, 0, 0, tzinfo=timezone.utc)
    assert ms_dt == sec_dt

    # Fiscal period / period_end must never act as public availability date (prevents filing-lag look-ahead)
    cutoff_midday = datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)
    period_only, diag_period = enforce_fundamentals_cutoff(
        {"pe_ratio": 22.0, "period": "2025-03-31", "period_end": "2025-03-31"},
        cutoff_midday,
    )
    assert period_only == {}
    assert diag_period["excluded_missing_pit_timestamp"] is True

    # Python date and ISO date strings must both normalize conservatively to 23:59:59 UTC
    iso_res, iso_diag = enforce_fundamentals_cutoff({"pe_ratio": 22.0, "filed_at": "2025-06-15"}, cutoff_midday)
    date_res, date_diag = enforce_fundamentals_cutoff({"pe_ratio": 22.0, "filed_at": date(2025, 6, 15)}, cutoff_midday)
    assert iso_res == {} and date_res == {}
    assert iso_diag["available_at"] == "2025-06-15T23:59:59+00:00"
    assert date_diag["available_at"] == "2025-06-15T23:59:59+00:00"

    cutoff_eod = datetime(2025, 6, 15, 23, 59, 59, tzinfo=timezone.utc)
    iso_ok, _ = enforce_fundamentals_cutoff({"pe_ratio": 22.0, "filed_at": "2025-06-15"}, cutoff_eod)
    date_ok, _ = enforce_fundamentals_cutoff({"pe_ratio": 22.0, "filed_at": date(2025, 6, 15)}, cutoff_eod)
    assert iso_ok["pe_ratio"] == 22.0
    assert date_ok["pe_ratio"] == 22.0

    # Naive timestamp strings in filed_at rejected
    naive_res, naive_diag = enforce_fundamentals_cutoff(
        {"pe_ratio": 22.0, "filed_at": "2025-06-15T10:00:00"},
        cutoff_midday,
    )
    assert naive_res == {}
    assert naive_diag["excluded_invalid_pit_timestamp"] is True


@pytest.mark.asyncio
async def test_market_data_get_company_info_pit_gating():
    cutoff = datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)
    mdp = MarketDataProvider()
    mdp._finnhub = MagicMock()
    mdp._nse = MagicMock()
    mdp._nse.get_company_info = AsyncMock(return_value={"market_cap": 999999999})
    mdp.get_quote = AsyncMock(side_effect=AssertionError("Live quote must not be called under PIT cutoff"))

    with patch.object(mdp, "_get_chain", return_value=["finnhub"]):
        # Unversioned live payload withheld under cutoff without touching NSE live enrichment
        mdp._finnhub.get_company_info = AsyncMock(return_value={"name": "TCS", "metrics": {"pe_ratio": 28.0}})
        res_unversioned = await mdp.get_company_info("TCS.NS", information_cutoff=cutoff)
        assert res_unversioned.status == DataStatus.EMPTY_DATA
        assert res_unversioned.data is None
        mdp._nse.get_company_info.assert_not_awaited()

        # Future filed payload withheld
        mdp._finnhub.get_company_info = AsyncMock(
            return_value={"name": "TCS", "filed_at": "2025-06-20T00:00:00Z", "metrics": {"pe_ratio": 99.0}}
        )
        res_future = await mdp.get_company_info("TCS.NS", information_cutoff=cutoff)
        assert res_future.status == DataStatus.EMPTY_DATA

        # Past filed payload allowed cleanly without calling live get_quote
        mdp._finnhub.get_company_info = AsyncMock(
            return_value={"name": "TCS", "filed_at": "2025-06-10T00:00:00Z", "metrics": {"pe_ratio": 25.0}}
        )
        res_valid = await mdp.get_company_info("TCS.NS", information_cutoff=cutoff)
        assert res_valid.available is True
        assert res_valid.data["metrics"]["pe_ratio"] == 25.0


@pytest.mark.asyncio
async def test_risk_engine_pit_cutoff_excludes_future_bars_and_unversioned_fundamentals():
    from app.engines.risk.engine import RiskEngine

    cutoff = datetime(2025, 4, 15, 22, 0, tzinfo=timezone.utc)
    df_full = _make_clean_df("2025-01-01", 100, base_price=100.0)
    # Poison post-cutoff close prices dramatically; volatility would spike if leaked
    df_full.loc[df_full.index > pd.Timestamp("2025-04-15", tz="UTC"), "Close"] = 5000.0
    df_full.attrs["adjustment_mode"] = AdjustmentMode.SPLIT_ADJUSTED.value

    mock_data = MagicMock()
    mock_data.get_history_cache_identity = MagicMock(return_value=("twelvedata", "SPLIT_ADJUSTED"))
    mock_data.get_company_info = AsyncMock(
        return_value=DataResult(
            {"name": "AAPL", "filed_at": "2025-06-01T00:00:00Z", "metrics": {"debt_to_equity": 10.0, "pe_ratio": -5.0}},
            DataStatus.SUCCESS,
            "finnhub",
        )
    )
    mock_data.get_history = AsyncMock(
        return_value=DataResult(df_full, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")
    )

    engine = RiskEngine()
    engine._data = mock_data

    with patch("app.dependencies.get_redis", AsyncMock(side_effect=AssertionError("Must not read live Redis cache under PIT"))):
        risk_out = await engine.compute_risk("AAPL", information_cutoff=cutoff)

    assert risk_out["information_cutoff"] == cutoff.isoformat()
    assert risk_out["computed_at"] == cutoff.isoformat()
    vol_dim = next(d for d in risk_out["dimensions"] if d["dimension"] == "volatility")
    fin_dim = next(d for d in risk_out["dimensions"] if d["dimension"] == "financial_health")
    # Post-cutoff 5000.0 price spike excluded -> volatility remains low
    assert vol_dim["available"] is True
    assert vol_dim["score"] < 40.0
    # Future fundamentals withheld -> financial health unavailable with honest factor
    assert fin_dim["available"] is False
    assert fin_dim["factors"] == ["Limited fundamental data available"]


@pytest.mark.asyncio
async def test_prediction_model_and_backtester_fail_closed_and_isolate_pit():
    from app.engines.prediction.model import PredictionModel

    cutoff1 = datetime(2025, 6, 15, 22, 0, tzinfo=timezone.utc)
    cutoff2 = datetime(2025, 7, 15, 22, 0, tzinfo=timezone.utc)
    df_full = _make_clean_df("2024-06-03", 300, base_price=150.0)
    df_full.attrs["adjustment_mode"] = AdjustmentMode.SPLIT_ADJUSTED.value

    seen_cutoffs = []

    async def _fake_get_history(symbol, period="2y", interval="1d", information_cutoff=None, **kw):
        seen_cutoffs.append((period, information_cutoff))
        out = enforce_ohlcv_cutoff(df_full, symbol, information_cutoff, interval=interval) if information_cutoff else df_full
        return DataResult(out, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")

    mock_xgb = MagicMock()
    mock_reg = MagicMock()
    mock_reg.predict.side_effect = lambda arr: np.full(len(arr), 0.01)
    mock_xgb.XGBRegressor.return_value = mock_reg

    pm = PredictionModel()
    with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
         patch("app.engines.prediction.feature_engineering.market_data.get_history", side_effect=_fake_get_history), \
         patch("app.data.market_data_provider.market_data.get_quote", AsyncMock(side_effect=AssertionError("Must not call live get_quote under PIT"))):
        res1 = await pm.forecast("AAPL", information_cutoff=cutoff1)
        res2 = await pm.forecast("AAPL", information_cutoff=cutoff2)

    assert not res1.get("error")
    assert not res2.get("error")
    assert res1["generated_at"] == cutoff1.isoformat()
    assert res2["generated_at"] == cutoff2.isoformat()
    assert res1["model_info"]["information_cutoff"] == cutoff1.isoformat()
    assert res2["model_info"]["information_cutoff"] == cutoff2.isoformat()
    assert res1["model_info"]["latest_close"] < res2["model_info"]["latest_close"]
    assert ("2y", cutoff1) in seen_cutoffs and ("1y", cutoff1) in seen_cutoffs
    assert ("2y", cutoff2) in seen_cutoffs and ("1y", cutoff2) in seen_cutoffs

    # Fail-closed when downstream feature builder does not accept information_cutoff
    class _NoPitFE:
        async def build_features(self, symbol, period="2y"):
            raise AssertionError("Should not run")

    bt = Backtester()
    bt._feature_engineer = _NoPitFE()
    pm_fail = PredictionModel()
    pm_fail._feature_engineer = _NoPitFE()
    with patch.dict("sys.modules", {"xgboost": mock_xgb}):
        with pytest.raises(PointInTimeError):
            await bt.run_backtest("AAPL", lookback_days=20, information_cutoff=cutoff1)
        with pytest.raises(PointInTimeError):
            await pm_fail.forecast("AAPL", information_cutoff=cutoff1)


@pytest.mark.asyncio
async def test_research_engine_pit_isolation():
    from types import SimpleNamespace
    from app.engines.research.engine import ResearchEngine

    cutoff = datetime(2025, 6, 15, 22, 0, tzinfo=timezone.utc)
    df_full = _make_clean_df("2025-03-01", 90, base_price=100.0)
    df_full.loc[df_full.index > pd.Timestamp("2025-06-15", tz="UTC"), "Close"] = 9999.0
    df_full.attrs["adjustment_mode"] = AdjustmentMode.SPLIT_ADJUSTED.value

    mock_data = MagicMock()
    mock_data.get_source_label = MagicMock(return_value="TwelveData + Finnhub")
    mock_data.get_company_info = AsyncMock(
        return_value=DataResult(
            {"name": "AAPL", "filed_at": "2025-06-01T00:00:00Z", "metrics": {"pe_ratio": 25.0}},
            DataStatus.SUCCESS,
            "finnhub",
        )
    )
    mock_data.get_history = AsyncMock(
        return_value=DataResult(df_full, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")
    )

    mock_cache = MagicMock()
    mock_cache.set = AsyncMock()

    mock_llm = MagicMock()
    mock_llm.generate = AsyncMock(
        return_value=SimpleNamespace(content="Report", provider="mock", model="mock", tokens_used=10, latency_ms=5.0)
    )

    engine = ResearchEngine()
    engine._data = mock_data
    engine._llm = mock_llm

    report = await engine.generate_report("AAPL", depth="standard", cache=mock_cache, information_cutoff=cutoff)
    assert not report.get("error")
    assert report["generated_at"] == cutoff.isoformat()
    assert report["information_cutoff"] == cutoff.isoformat()
    # Live cache must NOT be polluted by historical PIT research run
    mock_cache.set.assert_not_awaited()
    assert report["indicators"]["sma_20"] < 500.0
    assert report["indicators"]["vwap_20d"] < 500.0


@pytest.mark.asyncio
async def test_deep_research_and_market_data_pit_fail_closed_hardening():
    from types import SimpleNamespace
    from app.engines.rag.retriever import RAGRetriever
    from app.engines.research.engine import ResearchEngine

    cutoff = datetime(2025, 6, 15, 22, 0, tzinfo=timezone.utc)

    # 1. Mixed outer-past + nested-future fundamentals must be withheld cleanly
    mixed_fund, mixed_diag = enforce_fundamentals_cutoff(
        {"as_of": "2025-06-01T00:00:00Z", "metrics": {"filed_at": "2025-07-01T00:00:00Z", "pe_ratio": 99.0}},
        cutoff,
    )
    assert mixed_fund == {}
    assert mixed_diag["excluded_future_fundamentals"] is True

    # 2. Out-of-range Windows epoch numeric timestamp raises PointInTimeError cleanly (not OSError)
    with pytest.raises(PointInTimeError):
        parse_pit_timestamp(100000000000.0, require_tz=True)

    # 3. MarketDataProvider get_history/get_fundamentals/get_news fail closed with PointInTimeError on naive cutoff
    mdp = MarketDataProvider()
    for coro in (
        mdp.get_history("AAPL", information_cutoff="2025-06-15"),
        mdp.get_fundamentals("AAPL", information_cutoff="2025-06-15"),
        mdp.get_news("AAPL", information_cutoff="2025-06-15"),
    ):
        with pytest.raises(PointInTimeError):
            await coro

    # 4. RAGRetriever & ResearchEngine.generate_deep_research filter post-cutoff RAG chunks strictly
    fake_store = MagicMock()
    fake_store.has_documents.return_value = True
    fake_store.search.return_value = [
        {"text": "FUTURE_LEAK_2026: Company bankrupted.", "metadata": {"title": "Future Doc", "source": "Reuters", "date": "2026-12-01"}, "relevance": 0.99},
        {"text": "UNDATED_NO_DATE: Ambiguous rumor.", "metadata": {"title": "Undated Doc", "source": "Blog", "date": "N/A"}, "relevance": 0.95},
        {"text": "VALID_HISTORICAL_2025: Strong Q1 revenue.", "metadata": {"title": "Q1 Filing", "source": "SEC", "date": "2025-05-01"}, "relevance": 0.80},
    ]
    retriever = RAGRetriever()
    retriever._vector_store = fake_store
    ctx = retriever.retrieve_context("AAPL", "outlook", information_cutoff=cutoff)
    assert ctx["chunks_retrieved"] == 1
    assert ctx["pit_filtered_count"] == 2
    assert "FUTURE_LEAK_2026" not in ctx["context_text"]
    assert "VALID_HISTORICAL_2025" in ctx["context_text"]

    df_full = _make_clean_df("2025-03-01", 90, base_price=100.0)
    df_full.attrs["adjustment_mode"] = AdjustmentMode.SPLIT_ADJUSTED.value
    mock_data = MagicMock()
    mock_data.get_source_label = MagicMock(return_value="TwelveData + Finnhub")
    mock_data.get_company_info = AsyncMock(
        return_value=DataResult(
            {"name": "AAPL", "filed_at": "2025-06-01T00:00:00Z", "metrics": {"pe_ratio": 25.0}},
            DataStatus.SUCCESS,
            "finnhub",
        )
    )
    mock_data.get_history = AsyncMock(
        return_value=DataResult(df_full, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED")
    )
    captured_prompts = []

    async def _capture_gen(messages, config):
        captured_prompts.append(messages[-1].content)
        return SimpleNamespace(content="Deep Report", provider="mock", model="mock", tokens_used=12, latency_ms=4.0)

    mock_llm = MagicMock()
    mock_llm.generate = AsyncMock(side_effect=_capture_gen)
    mock_cache = MagicMock()
    mock_cache.set = AsyncMock()

    re_eng = ResearchEngine()
    re_eng._data = mock_data
    re_eng._llm = mock_llm

    with patch("app.engines.rag.vector_store.vector_store", fake_store), \
         patch("app.engines.rag.retriever.vector_store", fake_store):
        deep = await re_eng.generate_deep_research("AAPL", cache=mock_cache, information_cutoff=cutoff)
        assert not deep.get("error")
        assert deep["information_cutoff"] == cutoff.isoformat()
        assert len(deep["sources"]) == 1
        assert deep["sources"][0]["title"] == "Q1 Filing"
        assert "FUTURE_LEAK_2026" not in captured_prompts[0]
        assert "VALID_HISTORICAL_2025" in captured_prompts[0]
        mock_cache.set.assert_not_awaited()

        # When only post-cutoff docs exist, abstain cleanly instead of hallucinating or leaking
        fake_store.search.return_value = [
            {"text": "FUTURE_ONLY", "metadata": {"title": "Future Only", "source": "Reuters", "date": "2026-12-01"}, "relevance": 0.99},
        ]
        abstained = await re_eng.generate_deep_research("AAPL", cache=mock_cache, information_cutoff=cutoff)
        assert abstained.get("error") is True
        assert abstained.get("abstained") is True
        assert abstained.get("reason_code") == "PIT_RAG_CONTEXT_UNAVAILABLE"


@pytest.mark.asyncio
async def test_sentiment_engine_iso_published_at_decay_and_output():
    cutoff = datetime(2025, 6, 15, 12, 0, tzinfo=timezone.utc)
    iso_6h_ago = "2025-06-15T06:00:00Z"
    mock_data = MagicMock()
    mock_data.get_company_info = AsyncMock(return_value=DataResult({"name": "Apple", "filed_at": "2025-06-01T00:00:00Z"}, DataStatus.SUCCESS, "finnhub"))
    mock_data.get_news = AsyncMock(
        return_value=DataResult(
            [{"title": "Strong profit growth beat", "publisher": "Reuters", "published_at": iso_6h_ago}],
            DataStatus.SUCCESS,
            "finnhub",
        )
    )
    engine = SentimentEngine()
    engine._data = mock_data
    out = await engine.analyze("AAPL", information_cutoff=cutoff)
    assert out["news_count"] == 1
    assert out["sources"][0]["published_at"] is not None
    assert out["sources"][0]["time_decay"] >= 0.96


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


def test_normalize_ohlcv_mixed_timestamps_rejects_compact_dates_and_avoids_1970_coercion():
    raw_rows = [
        {"date": "bad-date", "open": 100, "high": 105, "low": 95, "close": 102, "volume": 100},
        {"date": 1736899200, "open": 101, "high": 106, "low": 96, "close": 103, "volume": 200},      # 2025-01-15 UTC (s)
        {"date": "2025-01-16", "open": 102, "high": 107, "low": 97, "close": 104, "volume": 300},    # ISO date
        {"date": 1737072000000, "open": 103, "high": 108, "low": 98, "close": 105, "volume": 400},   # 2025-01-17 UTC (ms)
        {"date": "20260115", "open": 104, "high": 109, "low": 99, "close": 106, "volume": 500},      # 8-digit compact date -> reject
        {"date": 20260115, "open": 105, "high": 110, "low": 100, "close": 107, "volume": 600},       # 8-digit int -> reject
        {"date": "1737158400", "open": 106, "high": 111, "low": 101, "close": 108, "volume": 700},   # 2025-01-18 UTC numeric str
    ]
    df, diag = normalize_ohlcv_with_diagnostics(raw_rows, source="twelvedata", adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED.value)
    assert df is not None
    assert diag.input_rows == 7
    assert diag.invalid_timestamps == 3
    assert diag.valid_rows == 4
    assert diag.dropped_rows == 3
    assert list(df.index.strftime("%Y-%m-%d")) == ["2025-01-15", "2025-01-16", "2025-01-17", "2025-01-18"]
    # Strictly no 1970 nanosecond coercion!
    assert df.index.min().year == 2025


@pytest.mark.asyncio
async def test_market_data_get_history_reconciles_pit_and_ca_diagnostics():
    # Payload with 1 bad timestamp, 1 bad price, pre-quarantine valid bars, 3 demerger quarantine bars, and 2 future PIT bars
    raw_rows = [
        {"date": "bad-date", "open": 100, "high": 105, "low": 95, "close": 101, "volume": 1000},
        {"date": "2025-08-25", "open": -1, "high": 105, "low": 95, "close": 101, "volume": 1000},
        {"date": "2025-08-26", "open": 700, "high": 705, "low": 695, "close": 702, "volume": 1000},
        {"date": "2025-08-27", "open": 701, "high": 706, "low": 696, "close": 703, "volume": 1000},
        # Demerger quarantine window bars for TMPV.NS (2025-09-01 .. 2025-11-30)
        {"date": "2025-10-22", "open": 702, "high": 708, "low": 698, "close": 704, "volume": 1000},
        {"date": "2025-10-23", "open": 703, "high": 709, "low": 699, "close": 705, "volume": 1000},
        {"date": "2025-10-24", "open": 400, "high": 405, "low": 395, "close": 402, "volume": 1000},
        # Post-quarantine + future relative to 2025-12-03 cutoff
        {"date": "2025-12-02", "open": 402, "high": 408, "low": 398, "close": 405, "volume": 1000},
        {"date": "2025-12-04", "open": 406, "high": 410, "low": 401, "close": 408, "volume": 1000},
        {"date": "2025-12-05", "open": 409, "high": 412, "low": 404, "close": 411, "volume": 1000},
    ]
    cutoff = datetime(2025, 12, 3, 22, 0, tzinfo=timezone.utc)

    mdp = MarketDataProvider()
    mdp._nse = MagicMock()
    mdp._nse.get_ohlcv = AsyncMock(return_value=raw_rows)
    mdp._get_upstox = MagicMock(return_value=None)

    with patch.object(mdp, "_get_chain", return_value=["nse"]):
        res = await mdp.get_history("TMPV.NS", period="1y", interval="1d", information_cutoff=cutoff)

    assert res.available is True
    diag = res.diagnostics
    assert diag.input_rows == 10
    assert diag.normalized_dropped_rows == 2
    assert diag.pit_dropped_future_bars == 2
    assert diag.quarantined_bars == 3
    assert diag.valid_rows == len(res.data) == 3
    assert diag.dropped_rows == 7
    assert diag.valid_rows + diag.dropped_rows == diag.input_rows
    assert diag.normalized_dropped_rows + diag.pit_dropped_future_bars + diag.quarantined_bars == diag.dropped_rows
    assert diag.quarantined_windows and diag.quarantined_windows[0]["quarantined_bars"] == 3
    assert res.data.attrs["normalization_diagnostics"]["pit_dropped_future_bars"] == 2
    assert res.data.attrs["normalization_diagnostics"]["quarantined_bars"] == 3

    # When all rows are withheld by PIT/quarantine, EMPTY_DATA returns preserved diagnostics
    with patch.object(mdp, "_get_chain", return_value=["nse"]):
        mdp._nse.get_ohlcv = AsyncMock(
            return_value=[{"date": "2025-12-10", "open": 400, "high": 405, "low": 395, "close": 402, "volume": 1000}]
        )
        empty_res = await mdp.get_history("TMPV.NS", period="1y", interval="1d", information_cutoff=cutoff)
    assert empty_res.status == DataStatus.EMPTY_DATA
    assert empty_res.diagnostics is not None
    assert empty_res.diagnostics.pit_dropped_future_bars == 1
    assert empty_res.diagnostics.valid_rows == 0


@pytest.mark.asyncio
async def test_diagnostics_preserved_across_ohlcv_api_cache_risk_research_and_ml():
    from types import SimpleNamespace
    import app.data.cache as cache_mod
    from app.api.v1.market import get_ohlcv
    from app.engines.prediction.model import PredictionModel
    from app.engines.research.engine import ResearchEngine
    from app.engines.risk.engine import RiskEngine

    raw_rows = [
        {"date": "bad-date", "open": 100, "high": 105, "low": 95, "close": 101, "volume": 1000},
        *[
            {
                "date": d.strftime("%Y-%m-%d"),
                "open": 100.0 + i * 0.2,
                "high": 102.0 + i * 0.2,
                "low": 99.0 + i * 0.2,
                "close": 100.5 + i * 0.2,
                "volume": 5000 + i * 10,
            }
            for i, d in enumerate(pd.date_range("2025-01-02", periods=220, freq="B"))
        ],
    ]
    df_norm, diag = normalize_ohlcv_with_diagnostics(raw_rows, source="twelvedata", adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED.value)
    assert diag.dropped_rows == 1

    cache_mod._memory_cache.clear()
    try:
        # 1. API /ohlcv cold fetch & cache hit preserve diagnostics
        stored_cache = {}
        mock_settings = MagicMock()
        mock_settings.redis_cache_ttl_indicators = 300

        async def _fake_get(k):
            val = stored_cache.get(k)
            return dict(val) if val else None

        async def _fake_set(k, v, ttl=300):
            stored_cache[k] = dict(v)
            return True

        hist_res = DataResult(df_norm, DataStatus.SUCCESS, "twelvedata", adjustment_mode="SPLIT_ADJUSTED", diagnostics=diag)
        with patch("app.api.v1.market.CacheManager.get", side_effect=_fake_get), \
             patch("app.api.v1.market.CacheManager.set", side_effect=_fake_set), \
             patch("app.api.v1.market.market_data.get_history", AsyncMock(return_value=hist_res)), \
             patch("app.api.v1.market.market_data.get_history_cache_identity", return_value=("twelvedata", "SPLIT_ADJUSTED")):
            cold_resp = await get_ohlcv(symbol="DIAG_TEST", period="6mo", interval="1d", redis=None, settings=mock_settings)
            cached_resp = await get_ohlcv(symbol="DIAG_TEST", period="6mo", interval="1d", redis=None, settings=mock_settings)

        assert cold_resp.diagnostics is not None
        assert cold_resp.diagnostics["dropped_rows"] == 1
        assert cold_resp.diagnostics["invalid_timestamps"] == 1
        assert cached_resp.freshness.cache_hit is True
        assert cached_resp.diagnostics is not None
        assert cached_resp.diagnostics["dropped_rows"] == 1

        # 2. RiskEngine propagates diagnostics through Redis cache and surfaces anomaly visibility
        risk_mem_cache = {}

        class _FakeRedis:
            async def get(self, k):
                return risk_mem_cache.get(k)

            async def setex(self, k, ttl, v):
                risk_mem_cache[k] = v
                return True

        mock_data = MagicMock()
        mock_data.get_history_cache_identity = MagicMock(return_value=("twelvedata", "SPLIT_ADJUSTED"))
        mock_data.get_company_info = AsyncMock(return_value=DataResult({"name": "Diag Corp", "metrics": {"pe_ratio": 25.0}}, DataStatus.SUCCESS, "finnhub"))
        mock_data.get_history = AsyncMock(return_value=hist_res)

        re_risk = RiskEngine()
        re_risk._data = mock_data
        with patch("app.dependencies.get_redis", AsyncMock(return_value=_FakeRedis())):
            risk_cold = await re_risk.compute_risk("DIAG_TEST")
            risk_cached = await re_risk.compute_risk("DIAG_TEST")

        for risk_out in (risk_cold, risk_cached):
            assert risk_out["data_quality_diagnostics"]["dropped_rows"] == 1
            vol_dim = next(d for d in risk_out["dimensions"] if d["dimension"] == "volatility")
            assert any("OHLCV anomalies/quarantine detected" in f for f in vol_dim["factors"])

        # 3. ResearchEngine exposes data_quality_diagnostics
        mock_data.get_source_label = MagicMock(return_value="TwelveData + Finnhub")
        mock_llm = MagicMock()
        mock_llm.generate = AsyncMock(return_value=SimpleNamespace(content="Report", provider="mock", model="mock", tokens_used=10, latency_ms=2.0))
        re_res = ResearchEngine()
        re_res._data = mock_data
        re_res._llm = mock_llm
        rep = await re_res.generate_report("DIAG_TEST", depth="standard")
        assert rep["data_quality_diagnostics"]["dropped_rows"] == 1

        # 4. FeatureEngineer, PredictionModel, Backtester preserve bounded diagnostics
        fe = FeatureEngineer()
        with patch("app.engines.prediction.feature_engineering.market_data.get_history", AsyncMock(return_value=hist_res)):
            X, _y = await fe.build_features("DIAG_TEST", period="2y")
            live_frame = await fe.build_live_feature_frame("DIAG_TEST", expected_adjustment_mode="SPLIT_ADJUSTED")
        assert X.attrs["normalization_diagnostics"]["dropped_rows"] == 1
        assert live_frame.attrs["normalization_diagnostics"]["dropped_rows"] == 1

        mock_xgb = MagicMock()
        mock_reg = MagicMock()
        mock_reg.predict.side_effect = lambda arr: np.full(len(arr), 0.01)
        mock_xgb.XGBRegressor.return_value = mock_reg
        pm = PredictionModel()
        with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
             patch("app.engines.prediction.feature_engineering.market_data.get_history", AsyncMock(return_value=hist_res)), \
             patch("app.data.market_data_provider.market_data.get_quote", AsyncMock(return_value=DataResult({"price": 130.0}, DataStatus.SUCCESS, "twelvedata"))):
            fc = await pm.forecast("DIAG_TEST")
        assert not fc.get("error")
        assert fc["model_info"]["data_quality_diagnostics"]["dropped_rows"] == 1

        bt = Backtester()
        with patch.dict("sys.modules", {"xgboost": mock_xgb}), \
             patch("app.engines.prediction.feature_engineering.market_data.get_history", AsyncMock(return_value=hist_res)), \
             patch.object(bt, "_save_result"):
            bt_res = await bt.run_backtest("DIAG_TEST", lookback_days=20)
        assert not bt_res.get("error")
        assert bt_res["data_quality_diagnostics"]["dropped_rows"] == 1

        # 5. All-dropped normalization reconciles normalized_dropped_rows == dropped_rows
        bad_only_df, bad_only_diag = normalize_ohlcv_with_diagnostics(
            [{"date": "2025-01-02", "open": -1, "high": 5, "low": 1, "close": -5, "volume": 10}],
            source="twelvedata",
            adjustment_mode="SPLIT_ADJUSTED",
        )
        assert bad_only_df is None
        assert bad_only_diag.normalized_dropped_rows == bad_only_diag.dropped_rows == 1

        # 6. ResearchEngine & RiskEngine reconcile DataResult.diagnostics non-mutatingly under PIT cutoff
        mock_data.get_company_info = AsyncMock(
            return_value=DataResult({"name": "Diag Corp", "filed_at": "2025-01-01T00:00:00Z", "metrics": {"pe_ratio": 25.0}}, DataStatus.SUCCESS, "finnhub")
        )
        pit_cutoff = datetime(2025, 6, 15, 22, 0, tzinfo=timezone.utc)
        rep_pit = await re_res.generate_report("DIAG_TEST", depth="standard", information_cutoff=pit_cutoff)
        assert rep_pit["data_quality_diagnostics"]["pit_dropped_future_bars"] > 0
        assert rep_pit["data_quality_diagnostics"]["valid_rows"] < diag.valid_rows
        assert diag.pit_dropped_future_bars == 0  # original DataResult.diagnostics never mutated
    finally:
        cache_mod._memory_cache.clear()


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


def test_continuity_no_bypass_above_five_breaks_and_handles_split_adjusted_demerger_and_bonus():
    # 1. >5 discontinuities on unattributed DataFrame (adjustment_mode=None) must NOT bypass segmentation
    df_multi = _make_clean_df("2024-01-02", 140, base_price=1000.0)
    assert "adjustment_mode" not in df_multi.attrs
    for cut in (20, 40, 60, 80, 100, 120):
        for col in ("Open", "High", "Low", "Close"):
            df_multi.iloc[cut:, df_multi.columns.get_loc(col)] *= 0.5
    segs_multi = segment_ohlcv_by_continuity(df_multi, symbol="NOATTR.NS")
    assert len(segs_multi) == 7

    # 2. -60% unadjusted demerger inside SPLIT_ADJUSTED series splits segments (does not leave as review-only)
    df_split_demerger = _make_clean_df("2025-01-01", 120, base_price=1000.0)
    for col in ("Open", "High", "Low", "Close"):
        df_split_demerger.iloc[90:, df_split_demerger.columns.get_loc(col)] *= 0.40
    df_split_demerger.attrs["adjustment_mode"] = AdjustmentMode.SPLIT_ADJUSTED.value
    ev_dem = detect_unexplained_price_discontinuities(df_split_demerger, symbol="DEMERG.NS")
    assert len(ev_dem) == 1
    assert ev_dem[0].classification == "unadjusted_corporate_action_in_adjusted_series"
    assert ev_dem[0].action_required == "quarantine_and_reset_rolling"
    assert len(segment_ohlcv_by_continuity(df_split_demerger, symbol="DEMERG.NS")) == 2

    # 3. 1:4 bonus (-20% persistent structural step) detected & split cleanly
    df_bonus = _make_clean_df("2025-01-01", 120, base_price=500.0)
    for col in ("Open", "High", "Low", "Close"):
        df_bonus.iloc[80:, df_bonus.columns.get_loc(col)] *= 0.80
    df_bonus.attrs["adjustment_mode"] = AdjustmentMode.RAW_EXCHANGE.value
    ev_bonus = detect_unexplained_price_discontinuities(df_bonus, symbol="BONUS.NS")
    assert len(ev_bonus) == 1
    assert ev_bonus[0].classification == "suspected_corporate_action_discontinuity"
    assert ev_bonus[0].action_required == "quarantine_and_reset_rolling"
    segs_bonus = segment_ohlcv_by_continuity(df_bonus, symbol="BONUS.NS")
    assert len(segs_bonus) == 2 and len(segs_bonus[0]) == 80 and len(segs_bonus[1]) == 40

    # 4. Transient/noisy -18% shock that reverts in a volatile regime does NOT falsely fracture continuity
    df_volatile = _make_clean_df("2025-01-01", 60, base_price=100.0)
    rng = np.random.default_rng(7)
    prices = [100.0]
    for idx_i in range(1, 60):
        step = -0.18 if idx_i == 30 else (0.18 if idx_i == 31 else float(rng.normal(0.0, 0.045)))
        prices.append(max(10.0, prices[-1] * (1.0 + step)))
    df_volatile["Close"] = prices
    df_volatile["Open"] = [prices[0]] + prices[:-1]
    df_volatile["High"] = df_volatile[["Open", "Close"]].max(axis=1) * 1.02
    df_volatile["Low"] = df_volatile[["Open", "Close"]].min(axis=1) * 0.98
    df_volatile.attrs["adjustment_mode"] = AdjustmentMode.RAW_EXCHANGE.value
    ev_vol = detect_unexplained_price_discontinuities(df_volatile, symbol="VOL.NS")
    assert ev_vol == []
    assert len(segment_ohlcv_by_continuity(df_volatile, symbol="VOL.NS")) == 1


@pytest.mark.asyncio
async def test_quarantine_subsecond_end_of_window_and_feature_engineer_sync_order():
    # Sub-second timestamp on final quarantine date (2025-11-30T23:59:59.500000Z) must be excluded
    subsec_df = pd.DataFrame(
        {
            "Open": [700.0, 700.0, 400.0],
            "High": [705.0, 705.0, 405.0],
            "Low": [695.0, 695.0, 395.0],
            "Close": [702.0, 702.0, 402.0],
            "Volume": [10000.0, 10000.0, 10000.0],
        },
        index=pd.DatetimeIndex(
            [
                "2025-08-29T10:00:00Z",
                "2025-11-30T23:59:59.500000Z",
                "2025-12-01T10:00:00Z",
            ],
            tz="UTC",
        ),
    )
    filtered, q_recs = quarantine_corporate_action_bars(subsec_df, "TMPV.NS")
    assert q_recs[0]["quarantined_bars"] == 1
    assert len(filtered) == 2

    # FeatureEngineer defends against raw un-quarantined pre+in-window+post DataResult and syncs attr before split
    pre = _make_clean_df("2025-03-03", 130, base_price=700.0)
    pre = pre[pre.index < pd.Timestamp("2025-09-01", tz="UTC")]
    mid = _make_clean_df("2025-09-15", 10, base_price=600.0)
    post = _make_clean_df("2025-12-01", 80, base_price=400.0)
    raw_df = pd.concat([pre, mid, post])
    assert "adjustment_mode" not in raw_df.attrs

    fe = FeatureEngineer()
    with patch(
        "app.engines.prediction.feature_engineering.market_data.get_history",
        AsyncMock(return_value=DataResult(raw_df, DataStatus.SUCCESS, "nse", adjustment_mode="RAW_EXCHANGE")),
    ):
        with pytest.raises(ValueError, match="100\\+ daily bars.*continuous"):
            await fe.build_live_features("TMPV.NS")
