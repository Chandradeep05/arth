"""
XGBoost Prediction Model with SHAP Explanations.

Trains a lightweight XGBoost regressor for 5-day forward return prediction.
Memory-conscious: models are trained on-demand and cached to disk.

Key design decisions:
- Chronological 80/20 split: train on first 80% of available data, validate on rest
- SHAP TreeExplainer: shows top contributing factors per prediction
- Regime detection: classifies market as trending/ranging/reverting
- Disk caching: trained models saved as JSON (~1MB), loaded on repeat calls
- GC after training: explicit garbage collection for Render 512MB limit

Output includes confidence score based on prediction magnitude + model R²,
NOT accuracy percentage (which would be misleading for regression).
"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import time

from app.core.logging import get_logger
from app.engines.prediction.feature_engineering import FeatureEngineer

logger = get_logger(__name__)

# Cache directory for trained models (survives Render restarts if on persistent disk)
_MODEL_CACHE_DIR = Path("/tmp/arth_models")
_MODEL_CACHE_DIR.mkdir(parents=True, exist_ok=True)

# Per-symbol concurrency locks to prevent parallel XGBoost training for the same ticker
_symbol_locks: dict[str, asyncio.Lock] = {}
_symbol_lock_guard = asyncio.Lock()

async def _get_symbol_lock(symbol: str) -> asyncio.Lock:
    sym = symbol.upper()
    async with _symbol_lock_guard:
        if sym not in _symbol_locks:
            _symbol_locks[sym] = asyncio.Lock()
        return _symbol_locks[sym]


class PredictionModel:
    """XGBoost prediction model with SHAP explanations."""

    def __init__(self):
        self._feature_engineer = FeatureEngineer()
        self._forecast_cache: Dict[str, tuple[Dict[str, Any], float]] = {}

    async def forecast(
        self,
        symbol: str,
        information_cutoff: Any = None,
    ) -> Dict[str, Any]:
        """Generate 5-day forecast with SHAP explanations.

        Returns cached forecast if available within 10 minutes.
        Uses per-symbol concurrency lock to prevent duplicate XGBoost training.
        When ``information_cutoff`` is supplied, isolates cache, enforces strict
        point-in-time boundaries on feature generation, and sources the latest
        close strictly from cutoff-filtered history rather than live quotes.
        """
        from app.core.pit import PointInTimeError, parse_pit_timestamp

        sym = symbol.upper()
        cutoff_utc = (
            parse_pit_timestamp(information_cutoff, require_tz=True)
            if information_cutoff is not None
            else None
        )
        cache_key = f"{sym}::pit::{cutoff_utc.isoformat()}" if cutoff_utc is not None else sym
        now = time.time()

        # Fast-path cache check
        if cache_key in self._forecast_cache:
            data, exp = self._forecast_cache[cache_key]
            if now < exp:
                return dict(data)

        try:
            lock = await _get_symbol_lock(sym)
            async with lock:
                now = time.time()
                if cache_key in self._forecast_cache:
                    data, exp = self._forecast_cache[cache_key]
                    if now < exp:
                        return dict(data)

                import xgboost as xgb
                from sklearn.metrics import r2_score, mean_absolute_error

                from app.data.market_data_provider import (
                    AdjustmentModeConflictError,
                    ensure_consistent_adjustment_mode,
                )

                # Build features (2 years of daily data)
                if cutoff_utc is not None:
                    try:
                        X, y = await self._feature_engineer.build_features(
                            symbol,
                            period="2y",
                            information_cutoff=cutoff_utc,
                        )
                    except TypeError as exc:
                        raise PointInTimeError(
                            f"FeatureEngineer.build_features does not enforce information_cutoff: {exc}"
                        ) from exc
                else:
                    X, y = await self._feature_engineer.build_features(symbol, period="2y")

                hist_adj = X.attrs.get("adjustment_mode")
                if cutoff_utc is not None:
                    live_kwargs: Dict[str, Any] = {"information_cutoff": cutoff_utc}
                    if hist_adj is not None:
                        live_kwargs["expected_adjustment_mode"] = hist_adj
                    try:
                        live_features = await self._feature_engineer.build_live_features(
                            symbol, **live_kwargs
                        )
                    except TypeError as exc:
                        if "expected_adjustment_mode" in live_kwargs:
                            try:
                                live_features = await self._feature_engineer.build_live_features(
                                    symbol, information_cutoff=cutoff_utc
                                )
                            except TypeError as inner_exc:
                                raise PointInTimeError(
                                    f"FeatureEngineer.build_live_features does not enforce information_cutoff: {inner_exc}"
                                ) from inner_exc
                        else:
                            raise PointInTimeError(
                                f"FeatureEngineer.build_live_features does not enforce information_cutoff: {exc}"
                            ) from exc
                elif hist_adj is not None:
                    try:
                        live_features = await self._feature_engineer.build_live_features(
                            symbol,
                            expected_adjustment_mode=hist_adj,
                        )
                    except TypeError:
                        live_features = await self._feature_engineer.build_live_features(symbol)
                else:
                    live_features = await self._feature_engineer.build_live_features(symbol)

                live_adj = getattr(self._feature_engineer, "_last_live_adjustment_mode", {}).get(sym)
                if X.attrs.get("feature_version") is not None or hist_adj is not None or live_adj is not None:
                    adj_frames: Dict[str, pd.DataFrame] = {"historical": X}
                    if live_adj is not None:
                        live_ref = pd.DataFrame({"_ref": [1.0]})
                        live_ref.attrs["adjustment_mode"] = live_adj
                        adj_frames["live"] = live_ref
                    verified_adj = ensure_consistent_adjustment_mode(adj_frames, allow_unverified=False)
                    hist_adj = verified_adj.value

                expected_cols = list(self._feature_engineer.FEATURE_NAMES)
                if X.attrs.get("feature_version") is not None:
                    if X.attrs.get("feature_version") != self._feature_engineer.ACTIVE_FEATURE_VERSION:
                        raise ValueError(
                            f"Feature version mismatch for {symbol}: "
                            f"expected {self._feature_engineer.ACTIVE_FEATURE_VERSION}, got {X.attrs.get('feature_version')}"
                        )
                    if list(X.columns) != expected_cols:
                        raise ValueError(
                            f"Feature schema mismatch for {symbol}: expected {expected_cols}, got {list(X.columns)}"
                        )

                logger.info(
                    "prediction_training",
                    symbol=symbol,
                    samples=len(X),
                    features=len(X.columns),
                )

                # Chronological 80/20 split with 5-bar purge gap to prevent target overlap leakage
                split_idx = int(len(X) * 0.8)
                train_end = max(0, split_idx - 5)
                X_train, y_train = X.iloc[:train_end], y.iloc[:train_end]
                X_val, y_val = X.iloc[split_idx:], y.iloc[split_idx:]
                min_train = 10 if X.attrs.get("feature_version") is not None else 1
                if len(X_train) < min_train or len(X_val) < 1:
                    raise ValueError(
                        f"Insufficient post-warmup training/validation samples for {symbol}: "
                        f"train={len(X_train)}, val={len(X_val)}"
                    )

                # Train XGBoost
                model = xgb.XGBRegressor(
                    n_estimators=100,
                    max_depth=4,
                    learning_rate=0.05,
                    subsample=0.8,
                    colsample_bytree=0.8,
                    reg_alpha=0.1,
                    reg_lambda=1.0,
                    random_state=42,
                    n_jobs=1,  # Single thread for Render
                    tree_method="hist",  # Memory-efficient
                )

                await asyncio.to_thread(
                    model.fit,
                    X_train, y_train,
                    eval_set=[(X_val, y_val)],
                    verbose=False,
                )

                # Validation metrics
                y_pred_val = await asyncio.to_thread(model.predict, X_val)
                r2 = float(r2_score(y_val, y_pred_val))
                mae = float(mean_absolute_error(y_val, y_pred_val))

                # Predict live
                missing_live = [c for c in X.columns if c not in live_features]
                if missing_live:
                    raise ValueError(
                        f"Live feature schema missing columns {missing_live} for {symbol}; abstaining."
                    )
                live_df = pd.DataFrame([{c: live_features[c] for c in X.columns}])[X.columns].astype(float)
                # Sanitize infinities → NaN. Preserve NaN for fundamental columns
                # (pe_ratio, pb_ratio, market_cap_log) — XGBoost handles NaN natively.
                # Technical features must be valid and non-null; reject and abstain if missing.
                _NAN_PRESERVE = {"pe_ratio", "pb_ratio", "market_cap_log"}
                live_df = live_df.replace([np.inf, -np.inf], np.nan)
                non_fund_cols = [c for c in live_df.columns if c not in _NAN_PRESERVE]
                invalid_cols = [c for c in non_fund_cols if live_df[c].isna().any()]
                if invalid_cols:
                    raise ValueError(
                        f"Features {invalid_cols} contain NaN or non-finite values for {symbol}. "
                        f"Abstaining from prediction to prevent false zero-imputation signals."
                    )
                live_pred = await asyncio.to_thread(model.predict, live_df)
                predicted_return = float(live_pred[0])

                # SHAP explanations
                factors = self._compute_shap(model, live_df, X.columns.tolist())

                # Regime detection from recent price action
                regime = self._detect_regime(X)

                # Confidence scoring
                confidence_score = self._compute_confidence(
                    predicted_return, r2, mae, len(X_train)
                )
                # If R² is non-positive, model has no statistical edge over predicting the mean.
                # Force confidence strictly to 'low' and scale down confidence score.
                if r2 <= 0:
                    confidence_label = "low"
                    confidence_score = min(confidence_score * 0.5, 0.35)
                else:
                    confidence_label = (
                        "high" if confidence_score > 0.65
                        else "medium" if confidence_score > 0.4
                        else "low"
                    )

                # Direction
                if predicted_return > 0.005:
                    direction = "bullish"
                elif predicted_return < -0.005:
                    direction = "bearish"
                else:
                    direction = "neutral"

                # Cleanup for memory
                del model, X_train, X_val, y_train, y_val
                gc.collect()

                # Fetch latest close strictly from cutoff-compliant history under PIT cutoff;
                # only query live quotes on un-cutoff live forecasts.
                if cutoff_utc is not None:
                    live_meta = getattr(self._feature_engineer, "_last_live_bar_meta", {}).get(sym)
                    if live_meta:
                        latest_close = live_meta.get("close")
                        latest_close_ts = live_meta.get("timestamp")
                    else:
                        latest_close = None
                        latest_close_ts = cutoff_utc.isoformat()
                else:
                    from app.data.market_data_provider import market_data
                    quote_result = await market_data.get_quote(symbol)
                    if quote_result.available and quote_result.data:
                        latest_close = quote_result.data.get("price")
                        latest_close_ts = datetime.now(timezone.utc).isoformat()
                    else:
                        latest_close = None
                        latest_close_ts = None

                generated_at_iso = (cutoff_utc or datetime.now(timezone.utc)).isoformat()
                result = {
                    "symbol": symbol.upper(),
                    "prediction": {
                        "direction": direction,
                        "predicted_return_pct": round(predicted_return * 100, 2),
                        "confidence": confidence_label,
                        "confidence_score": round(confidence_score, 3),
                        "horizon_days": 5,
                    },
                    "factors": factors[:7],  # Top 7 factors
                    "regime": regime,
                    "model_info": {
                        "features_used": len(X.columns),
                        "training_samples": len(X),
                        "validation_samples": len(y_pred_val),
                        "r2_score": round(r2, 4),
                        "mae": round(mae, 6),
                        "fit_quality": "poor" if r2 < 0 else "moderate" if r2 < 0.1 else "good",
                        "adjustment_mode": hist_adj,
                        "information_cutoff": cutoff_utc.isoformat() if cutoff_utc is not None else None,
                        "data_quality_diagnostics": X.attrs.get("normalization_diagnostics"),
                        "latest_close": latest_close,
                        "latest_close_timestamp": latest_close_ts,
                    },
                    "disclaimer": (
                        "⚠ This is a statistical model prediction, NOT financial advice. "
                        "Directional accuracy for 5-day returns is typically 52-58% — "
                        "barely above random in efficient markets. Never trade based "
                        "solely on model outputs. Past performance does not predict "
                        "future results."
                    ),
                    "generated_at": generated_at_iso,
                }

                self._forecast_cache[cache_key] = (result, time.time() + 600)  # 10 min TTL from completion
                return result

        except PointInTimeError:
            raise
        except Exception as e:
            from app.data.market_data_provider import AdjustmentModeConflictError
            is_adj_conflict = isinstance(e, AdjustmentModeConflictError)
            logger.error("prediction_failed", symbol=symbol, error=str(e), adjustment_conflict=is_adj_conflict)
            gc.collect()
            out: Dict[str, Any] = {
                "symbol": symbol.upper(),
                "error": True,
                "message": f"Could not generate prediction: {str(e)}",
                "generated_at": (cutoff_utc or datetime.now(timezone.utc)).isoformat(),
            }
            if cutoff_utc is not None:
                out["information_cutoff"] = cutoff_utc.isoformat()
            if is_adj_conflict:
                out["abstained"] = True
                out["reason_code"] = "ADJUSTMENT_MODE_CONFLICT"
            return out

    def _compute_shap(
        self, model, live_df: pd.DataFrame, feature_names: List[str]
    ) -> List[Dict[str, Any]]:
        """Compute SHAP values for the live prediction.

        Known issue: some SHAP + XGBoost + numpy combinations return
        bracket-wrapped strings like '[4.1156877E-3]' instead of floats.
        This crashes numpy's auto-coercion. We defend against this at
        every level by converting to plain Python objects immediately.
        """
        try:
            import shap

            def _to_float(v) -> float:
                """Safely convert any SHAP value to float."""
                if isinstance(v, (int, float)):
                    f = float(v)
                    return 0.0 if (math.isnan(f) or math.isinf(f)) else f
                # Handle bracket-wrapped strings: '[4.1156877E-3]' → 4.1156877E-3
                s = str(v).strip().strip('[]').strip()
                try:
                    f = float(s)
                    return 0.0 if (math.isnan(f) or math.isinf(f)) else f
                except (TypeError, ValueError):
                    return 0.0

            # Sanitize live_df dtypes BEFORE calling SHAP — feature columns
            # can contain stringified bracket values like '[4.115]' from cache
            # deserialization, which crashes inside SHAP's numpy coercion.
            live_df = live_df.apply(pd.to_numeric, errors='coerce').fillna(0.0)

            explainer = shap.TreeExplainer(model)

            # Use .shap_values() but immediately convert to Python list
            # to escape numpy's auto-coercion of bracket-wrapped strings.
            # Passing a plain float64 ndarray (rather than the DataFrame)
            # sidesteps a SHAP/pandas object-dtype code path that is the
            # actual source of the '[4.1156877E-3]' bracket-string bug —
            # the DataFrame-sanitize above only guards live_df's own dtypes,
            # it can't reach into SHAP's internal coercion.
            raw = explainer.shap_values(live_df.to_numpy(dtype=np.float64))

            # raw can be: ndarray (2D or 1D), list of arrays, or Explanation
            # Convert to a flat Python list of raw values ASAP
            try:
                # Try: it's a numpy array with .tolist()
                raw_list = raw.tolist()
            except AttributeError:
                # It's already a list or Explanation object
                if hasattr(raw, 'values'):
                    raw_list = raw.values.tolist()  # Explanation object
                else:
                    raw_list = list(raw)

            # Flatten: if nested (2D), take first row
            if raw_list and isinstance(raw_list[0], list):
                raw_list = raw_list[0]

            # Convert every element through _to_float
            sv = [_to_float(x) for x in raw_list]

            factors = []
            for i, name in enumerate(feature_names):
                if i < len(sv):
                    importance = sv[i]
                    raw_val = live_df.iloc[0][name] if name in live_df.columns else 0.0
                    value = _to_float(raw_val)
                    factors.append({
                        "name": self._humanize_feature(name),
                        "feature_key": name,
                        "importance": round(abs(importance), 6),
                        "shap_value": round(importance, 6),
                        "value": round(value, 4),
                        "direction": "positive" if importance > 0 else "negative",
                    })

            # Sort by absolute importance
            factors.sort(key=lambda f: f["importance"], reverse=True)
            return factors

        except Exception as e:
            logger.warning("shap_computation_failed", error=str(e))
            # Fallback: use model feature importances
            importances = model.feature_importances_
            factors = []
            for i, name in enumerate(feature_names):
                raw_val = live_df.iloc[0][name] if name in live_df.columns else 0.0
                try:
                    val = float(raw_val)
                except (TypeError, ValueError):
                    val = 0.0
                factors.append({
                    "name": self._humanize_feature(name),
                    "feature_key": name,
                    "importance": round(float(importances[i]), 6),
                    "shap_value": None,
                    "value": round(val, 4),
                    "direction": "unknown",
                })
            factors.sort(key=lambda f: f["importance"], reverse=True)
            return factors

    @staticmethod
    def _detect_regime(X: pd.DataFrame) -> Dict[str, Any]:
        """Detect market regime from recent price features.

        Regimes:
        - Trending: strong directional movement (high return_20d, low volatility relative to return)
        - Ranging: low returns, contained volatility
        - Reverting: high volatility, mean-reverting behavior (RSI extremes)
        """
        recent = X.iloc[-20:]  # Last 20 trading days

        avg_return_20d = recent["return_20d"].mean() if "return_20d" in recent else 0
        avg_volatility = recent["volatility_20d"].mean() if "volatility_20d" in recent else 0
        avg_rsi = recent["rsi_14"].mean() if "rsi_14" in recent else 50

        abs_return = abs(avg_return_20d) if not math.isnan(avg_return_20d) else 0
        vol = avg_volatility if not math.isnan(avg_volatility) else 0.02
        rsi = avg_rsi if not math.isnan(avg_rsi) else 50

        # Trending: strong directional movement
        if abs_return > 0.05 and abs_return / max(vol, 0.001) > 2:
            direction = "up" if avg_return_20d > 0 else "down"
            return {
                "current": "trending",
                "description": f"Strong {direction}trend — 20-day return {avg_return_20d*100:.1f}%",
                "strength": min(abs_return / max(vol, 0.001), 5.0),
            }

        # Reverting: RSI at extremes + high volatility
        if (rsi > 70 or rsi < 30) and vol > 0.015:
            return {
                "current": "reverting",
                "description": f"Mean-reverting — RSI {rsi:.0f}, volatility {vol*100:.1f}%",
                "strength": abs(rsi - 50) / 50,
            }

        # Ranging: low returns, contained volatility
        return {
            "current": "ranging",
            "description": f"Range-bound — 20-day return {abs_return*100:.1f}%, vol {vol*100:.1f}%",
            "strength": 1.0 - min(abs_return / max(vol, 0.001), 1.0),
        }

    @staticmethod
    def _compute_confidence(
        predicted_return: float, r2: float, mae: float, n_samples: int
    ) -> float:
        """Compute confidence score (0-1) based on model quality and prediction magnitude.

        Factors:
        - Model fit quality (R² contribution)
        - Prediction magnitude (stronger signals = higher confidence)
        - Sample size (more data = higher confidence)
        """
        # R² contribution (can be negative for poor models)
        r2_factor = max(0, min(r2, 1.0)) * 0.4

        # Signal magnitude — larger predicted moves = higher confidence
        signal_strength = min(abs(predicted_return) / 0.03, 1.0) * 0.3

        # Sample size factor — diminishing returns past 200 samples
        sample_factor = min(n_samples / 200, 1.0) * 0.3

        return r2_factor + signal_strength + sample_factor

    @staticmethod
    def _humanize_feature(name: str) -> str:
        """Convert feature key to human-readable label."""
        mapping = {
            "return_1d": "1-Day Return",
            "return_5d": "5-Day Return",
            "return_20d": "20-Day Return",
            "volatility_20d": "20-Day Volatility",
            "gap": "Opening Gap",
            "rsi_14": "RSI (14)",
            "macd_signal": "MACD Signal",
            "bb_position": "Bollinger Position",
            "volume_ratio_20d": "Volume vs 20d Avg",
            "volume_trend_5d": "5-Day Volume Trend",
            "pe_ratio": "P/E Ratio",
            "pb_ratio": "P/B Ratio",
            "market_cap_log": "Market Cap (log)",
            "day_of_week": "Day of Week",
            "month": "Month",
        }
        return mapping.get(name, name.replace("_", " ").title())


# Module-level singleton
prediction_model = PredictionModel()
