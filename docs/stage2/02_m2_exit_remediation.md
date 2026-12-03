# ARTH — M2 Exit Criteria Remediation & Verification Report

**Date:** 03 December 2026  
**Branch:** `fix/m2-exit-remediation`  
**Base Commit (`stage-2` / `origin/stage-2`):** `eb63cf4644e75938b680226215f65111cda4a835`  
**`main` Reference (Untouched):** `3c9aed665bef399c18a0117ecacbfa8846f021d7`  
**M3 Boundary:** `backend/app/data/feature_pipeline.py` NOT created (`Test-Path` = `False`)

---

## 1. Executive Summary & Verdicts

All seven M2 Exit Criteria findings were remediated in structured commits on `fix/m2-exit-remediation`. Code paths are covered by deterministic unit/integration suites and fail-closed safety invariants.

| # | Finding | Code Remediation | Live Verification Status | Verdict |
|---|---|---|---|---|
| 1 | Exchange Calendar, Coverage & MarketStatus | `NSE`/`BSE` (2024–2026) and `NYSE`/`NASDAQ` (2024–2027) specs, special sessions (Budget Day, Muhurat, early closes, EST/EDT DST), `MarketStatus` enum, fail-closed coverage, Upstox India public calendar parser/reconciler (`upstox_calendar.py`) | Public Upstox Indian holiday/timing endpoints verified HTTP 200 for 2023–2026; US Upstox endpoints rejected as defective (+1h EDT shift & missing holidays) | **GO** |
| 2 | Upstox Historical Candle Adjustment Semantics | Upstox history tagged `AdjustmentMode.UNVERIFIED` in `MarketDataProvider.adjustment_mode_for_provider()` and `get_history()`, refusing silent `RAW_EXCHANGE`/`SPLIT_ADJUSTED` claims | `upstox_enabled=False` and `upstox_analytics_token=""` prevent authenticated `/v3/historical-candle` probe across historical splits | **GO (Fail-Closed Remediation)** / **BLOCKED (Live Split Empirical Proof)** |
| 3 | Cross-Provider Adjustment Policy & Cache Segregation | Added `DIVIDEND_ADJUSTED` enum, `AdjustmentModeConflictError` + `ensure_consistent_adjustment_mode()`, `provider` + `adjustment_mode` segregated `CacheManager.ohlcv_key()`, fallback write isolation in `/api/v1/market/ohlcv` and `RiskEngine` | Verified via `test_m2_adjustment_policy.py` & `test_m25_data_foundation.py` | **GO** |
| 4 | Point-in-Time Timestamps & Cutoffs | Created `backend/app/core/pit.py` (`resolve_bar_pit_timestamps`, `enforce_ohlcv_cutoff`, `enforce_news_cutoff`, `enforce_fundamentals_cutoff`); wired `information_cutoff` through `MarketDataProvider`, `SentimentEngine`, `FeatureEngineer`, and `Backtester` | Verified daily nominal midnight -> exchange session close (IST/EST/EDT/early close), intraday bar end, undated/future news & unversioned fundamentals rejection | **GO** |
| 5 | OHLCV Normalization Diagnostics | Added `OHLCVNormalizationDiagnostics` & `normalize_ohlcv_with_diagnostics()`, tracking invalid timestamps, nulls, non-finite, negative price/volume, OHLC bounds, duplicates, pre-dedup ordering, and structured anomalies on `df.attrs` & `DataResult.diagnostics` | Verified via `test_m2_pit_diagnostics_and_ca.py` & `test_m25_data_foundation.py` | **GO** |
| 6 | Corporate-Action Quarantine & Discontinuity Continuity | Added `get_corporate_actions()`, `detect_unexplained_price_discontinuities()`, `quarantine_corporate_action_bars()`, and `segment_ohlcv_by_continuity()` in `instrument_resolver.py`; rolling indicators and `target_5d` reset across segments in `FeatureEngineer` | Verified boundary/overlapping demerger windows and unverified jumps reset rolling features and abstain live on `< 100` continuous post-break bars | **GO** |
| 7 | Historical/Live Feature Warm-Up Parity | Unified `MIN_WARMUP_BARS = 100` across `build_features()` and `build_live_features()`, dropped 99 burn-in bars per continuity segment, validated post-cleaning observations, enforced `float64` & `FEATURE_NAMES` / `feature_version` parity (`build_live_feature_frame()` + `PredictionModel.forecast()`) | Verified exact row-by-row parity (`rel=1e-12`) and abstention on 99 bars / corrupted observations / purged small splits | **GO** |

**Overall M2 Exit Decision:** **GO (Conditional on maintaining `AdjustmentMode.UNVERIFIED` for Upstox until authenticated historical candle split verification is performed).**

---

## 2. Commit History on `fix/m2-exit-remediation`

1. `8bdf78a` — `fix(calendar): add 2024-2026 verified calendars, strict coverage & MarketStatus`
2. `6ecbc2f` — `fix(data): mark Upstox candles unverified and enforce adjustment policy`
3. `083d865` — `fix(pit): add point-in-time cutoffs, OHLCV diagnostics, and discontinuity continuity`
4. `b6d51f6` — `fix(ml): enforce historical-live 100-bar warmup, schema, and dtype parity`
5. `d741841` — `fix(ml): preserve explicit pb_ratio NaN assertion in build_features`

---

## 3. Changed Files

- **Calendar & Status:** `backend/app/core/market_calendar.py`, `backend/app/core/exchange_calendar.py`, `backend/app/core/upstox_calendar.py` (new)
- **Adjustment, Cache & Diagnostics:** `backend/app/data/market_data_provider.py`, `backend/app/data/cache.py`, `backend/app/api/v1/market.py`, `backend/app/engines/risk/engine.py`
- **PIT, Corporate Actions & ML Parity:** `backend/app/core/pit.py` (new), `backend/app/core/instrument_resolver.py`, `backend/app/engines/sentiment/engine.py`, `backend/app/engines/prediction/feature_engineering.py`, `backend/app/engines/prediction/backtester.py`, `backend/app/engines/prediction/model.py`
- **Test Suites:** `backend/tests/test_exchange_calendar_and_symbols.py`, `backend/tests/test_m2_calendar_and_status.py` (new), `backend/tests/test_m2_adjustment_policy.py` (new), `backend/tests/test_m2_pit_diagnostics_and_ca.py` (new), `backend/tests/test_m2_warmup_parity.py` (new)
