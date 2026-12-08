"""
Expanding-Window Backtester with Purge Gap for Prediction Accuracy Tracking.

Replays predictions against actual 5-day outcomes to measure model accuracy.
Stores results in a JSON file (no DB needed).

V3.2: Added purge gap of `horizon_days` between training and test sets to prevent
overlapping-target label leakage. Previous accuracy numbers were optimistically biased.

Tracks:
- Directional accuracy by confidence band (high/medium/low)
- Mean absolute error over time
- Accuracy trend (improving/stable/degrading)
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from app.core.logging import get_logger
from app.engines.prediction.feature_engineering import FeatureEngineer

logger = get_logger(__name__)

# Persistent storage for accuracy tracking
_ACCURACY_DIR = Path("/tmp/arth_accuracy")
try:
    _ACCURACY_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass

# Per-symbol locks to serialize expensive backtests
_backtest_locks: dict[str, asyncio.Lock] = {}
_backtest_lock_guard = asyncio.Lock()

async def _get_backtest_lock(symbol: str) -> asyncio.Lock:
    sym = symbol.upper()
    async with _backtest_lock_guard:
        if sym not in _backtest_locks:
            _backtest_locks[sym] = asyncio.Lock()
        return _backtest_locks[sym]


class Backtester:
    """Expanding-window backtester with purge gap for prediction quality measurement."""

    def __init__(self):
        self._feature_engineer = FeatureEngineer()
        self._memory_cache: Dict[str, tuple[Dict[str, Any], float]] = {}

    async def run_backtest(
        self,
        symbol: str,
        lookback_days: int = 90,
        information_cutoff: Any = None,
    ) -> Dict[str, Any]:
        """Run walk-forward backtest over the last N days.

        Simulates what would have happened if we'd made predictions
        every trading day for the last `lookback_days` days.

        Returns accuracy metrics by confidence band.
        Uses per-symbol concurrency lock and 1-hour cache.
        """
        from app.core.pit import parse_pit_timestamp

        sym = symbol.upper()
        cutoff_utc = (
            parse_pit_timestamp(information_cutoff, require_tz=True)
            if information_cutoff is not None
            else None
        )
        cutoff_tag = cutoff_utc.isoformat() if cutoff_utc is not None else "live"
        cache_key = f"{sym}_{lookback_days}_{cutoff_tag}"
        now = time.time()

        if cache_key in self._memory_cache:
            data, exp = self._memory_cache[cache_key]
            if now < exp:
                return dict(data)

        if information_cutoff is None:
            disk_cached = self.get_cached_accuracy(symbol, lookback_days)
            if disk_cached and not disk_cached.get("error"):
                self._memory_cache[cache_key] = (disk_cached, now + 3600)
                return disk_cached

        try:
            lock = await _get_backtest_lock(sym)
            async with lock:
                now = time.time()
                if cache_key in self._memory_cache:
                    data, exp = self._memory_cache[cache_key]
                    if now < exp:
                        return dict(data)

                import xgboost as xgb
                from sklearn.metrics import r2_score

                if cutoff_utc is not None:
                    from app.core.pit import PointInTimeError
                    try:
                        X, y = await self._feature_engineer.build_features(
                            symbol,
                            period="2y",
                            information_cutoff=information_cutoff,
                        )
                    except TypeError as exc:
                        raise PointInTimeError(
                            f"FeatureEngineer.build_features does not enforce information_cutoff: {exc}"
                        ) from exc
                else:
                    X, y = await self._feature_engineer.build_features(symbol, period="2y")

                if len(X) < 100:
                    return {
                        "symbol": symbol.upper(),
                        "error": True,
                        "message": f"Insufficient data: {len(X)} rows, need 100+",
                        "adjustment_mode": X.attrs.get("adjustment_mode"),
                        "information_cutoff": cutoff_utc.isoformat() if cutoff_utc is not None else None,
                        "data_quality_diagnostics": X.attrs.get("normalization_diagnostics"),
                    }

                # Expanding window with purge gap to prevent label leakage
                horizon = 5  # 5-day forward return target
                test_start = max(60 + horizon, len(X) - lookback_days)
                results = []

                model = xgb.XGBRegressor(
                    n_estimators=80,
                    max_depth=4,
                    learning_rate=0.05,
                    subsample=0.8,
                    colsample_bytree=0.8,
                    n_jobs=1,
                    tree_method="hist",
                    random_state=42,
                )

                def _run_fits() -> List[Dict[str, Any]]:
                    res = []
                    for i in range(test_start, len(X)):
                        # Purge gap: skip the last `horizon` rows to prevent
                        # overlapping target leakage (y[i-1] shares future prices with y[i])
                        X_train = X.iloc[:i - horizon]
                        y_train = y.iloc[:i - horizon]

                        model.fit(X_train, y_train, verbose=False)

                        pred = float(model.predict(X.iloc[[i]])[0])
                        actual = float(y.iloc[i])

                        # Directional accuracy
                        correct = (pred > 0 and actual > 0) or (pred < 0 and actual < 0) or (abs(pred) < 0.001 and abs(actual) < 0.001)

                        # Confidence band
                        abs_pred = abs(pred)
                        if abs_pred > 0.02:
                            band = "high"
                        elif abs_pred > 0.005:
                            band = "medium"
                        else:
                            band = "low"

                        res.append({
                            "predicted": round(pred * 100, 4),
                            "actual": round(actual * 100, 4),
                            "correct_direction": correct,
                            "confidence_band": band,
                            "error_pct": round(abs(pred - actual) * 100, 4),
                        })
                    return res

                results = await asyncio.to_thread(_run_fits)

                # Aggregate metrics
                df = pd.DataFrame(results)
                overall_accuracy = df["correct_direction"].mean()
                overall_mae = df["error_pct"].mean()

                # By confidence band
                by_band = {}
                for band in ["high", "medium", "low"]:
                    band_data = df[df["confidence_band"] == band]
                    if len(band_data) > 0:
                        by_band[band] = {
                            "count": len(band_data),
                            "directional_accuracy": round(float(band_data["correct_direction"].mean()) * 100, 1),
                            "avg_error_pct": round(float(band_data["error_pct"].mean()), 2),
                        }

                # Trend: compare first half vs second half accuracy
                mid = len(df) // 2
                first_half_acc = df.iloc[:mid]["correct_direction"].mean() if mid > 0 else 0
                second_half_acc = df.iloc[mid:]["correct_direction"].mean() if mid > 0 else 0
                trend = (
                    "improving" if second_half_acc > first_half_acc + 0.03
                    else "degrading" if second_half_acc < first_half_acc - 0.03
                    else "stable"
                )

                result = {
                    "symbol": symbol.upper(),
                    "backtest_days": lookback_days,
                    "predictions_evaluated": len(results),
                    "adjustment_mode": X.attrs.get("adjustment_mode"),
                    "information_cutoff": cutoff_utc.isoformat() if cutoff_utc is not None else None,
                    "data_quality_diagnostics": X.attrs.get("normalization_diagnostics"),
                    "overall": {
                        "directional_accuracy_pct": round(float(overall_accuracy) * 100, 1),
                        "mean_absolute_error_pct": round(float(overall_mae), 2),
                        "trend": trend,
                    },
                    "by_confidence_band": by_band,
                    "context": (
                        f"Directional accuracy of {overall_accuracy*100:.1f}% means the model "
                        f"correctly predicts whether the stock goes up or down over 5 days. "
                        f"In efficient markets, >55% is considered meaningful. "
                        f"This is NOT the probability of a profitable trade."
                    ),
                    "generated_at": (cutoff_utc or datetime.now(timezone.utc)).isoformat(),
                }

                # Save to disk for historical tracking only on live un-cutoff runs
                if information_cutoff is None:
                    self._save_result(symbol, result, lookback_days)
                self._memory_cache[cache_key] = (result, now + 3600)

                return result

        except Exception as e:
            from app.core.pit import PointInTimeError
            if isinstance(e, PointInTimeError):
                raise
            from app.data.market_data_provider import AdjustmentModeConflictError
            is_adj_conflict = isinstance(e, AdjustmentModeConflictError)
            logger.error("backtest_failed", symbol=symbol, error=str(e), adjustment_conflict=is_adj_conflict)
            err_out: Dict[str, Any] = {
                "symbol": symbol.upper(),
                "error": True,
                "message": f"Backtest failed: {str(e)}",
            }
            if is_adj_conflict:
                err_out["abstained"] = True
                err_out["reason_code"] = "ADJUSTMENT_MODE_CONFLICT"
            return err_out

    def get_cached_accuracy(self, symbol: str, lookback_days: int = 90) -> Optional[Dict[str, Any]]:
        """Get last cached backtest result for a symbol (ignoring unverified/pre-remediation caches)."""
        filepath = _ACCURACY_DIR / f"{symbol.upper().replace('.', '_')}_{lookback_days}d_accuracy.json"
        if filepath.exists():
            try:
                payload = json.loads(filepath.read_text())
                adj_mode = payload.get("adjustment_mode") if isinstance(payload, dict) else None
                if adj_mode not in {"RAW_EXCHANGE", "SPLIT_ADJUSTED", "DIVIDEND_ADJUSTED", "DIVIDEND_SPLIT_ADJUSTED"}:
                    return None
                return payload
            except Exception:
                return None
        return None

    def _save_result(self, symbol: str, result: Dict[str, Any], lookback_days: int) -> None:
        """Persist backtest result to disk."""
        try:
            filepath = _ACCURACY_DIR / f"{symbol.upper().replace('.', '_')}_{lookback_days}d_accuracy.json"
            filepath.write_text(json.dumps(result, indent=2))
        except Exception as e:
            logger.warning("accuracy_save_failed", symbol=symbol, error=str(e))


# Module-level singleton
backtester = Backtester()
