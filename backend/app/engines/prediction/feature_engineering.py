"""
Feature Engineering for XGBoost Prediction Model.

Builds a feature matrix from market data for 5-day forward return prediction.
All features are derived from existing data sources — no additional APIs needed.

Feature groups:
  Price:     returns (1d, 5d, 20d), volatility (20d), gap
  Technical: RSI, MACD signal, BB position, VWAP deviation
  Volume:    volume ratio to 20d avg, volume trend
  Fundamental: PE, PB, market cap (log)
  Sentiment: sentiment score (from engine), news count
  Market:    NIFTY/S&P return (1d)
"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from app.core.indicators import compute_bollinger_bands, compute_macd, compute_rsi
from app.core.logging import get_logger
from app.data.market_data_provider import market_data, DataStatus


logger = get_logger(__name__)


def _safe(val, default=0.0) -> float:
    """Convert to float, replacing NaN/Inf/None with default."""
    if val is None:
        return default
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return default


class FeatureEngineer:
    """Builds feature vectors from historical + fundamental data."""

    def __init__(self) -> None:
        self._last_build_adjustment_mode: Dict[str, str] = {}
        self._last_live_adjustment_mode: Dict[str, str] = {}
        self._last_live_bar_meta: Dict[str, Dict[str, Any]] = {}
        self._last_build_diagnostics: Dict[str, Dict[str, Any]] = {}
        self._last_live_diagnostics: Dict[str, Dict[str, Any]] = {}

    FEATURE_NAMES_V1 = [
        "return_1d", "return_5d", "return_20d",
        "volatility_20d", "gap",
        "rsi_14", "macd_signal", "bb_position",
        "volume_ratio_20d", "volume_trend_5d",
        "pe_ratio", "pb_ratio", "market_cap_log",
        "day_of_week", "month",
    ]
    FEATURE_NAMES = FEATURE_NAMES_V1

    # V2 features with scale-invariant normalized technical signals (M1.5)
    FEATURE_NAMES_V2 = FEATURE_NAMES_V1 + ["macd_signal_norm"]
    ACTIVE_FEATURE_VERSION = "v1"
    MIN_WARMUP_BARS = 100
    MIN_COMPLETE_HISTORICAL_ROWS = 20
    _NAN_PRESERVE_COLS = {"pb_ratio", "pe_ratio", "market_cap_log"}
    _REQUIRED_PRICE_TECH_FEATURES = {
        "return_1d", "return_5d", "return_20d", "volatility_20d", "gap",
        "rsi_14", "macd_signal", "bb_position", "volume_ratio_20d", "volume_trend_5d",
    }

    @classmethod
    def _compute_segment_features(
        cls,
        df_seg: pd.DataFrame,
        *,
        include_target: bool = False,
    ) -> pd.DataFrame:
        """Compute canonical price, technical, volume, fundamental-NaN, and calendar features on one contiguous segment."""
        df = df_seg.copy()

        # ── Price features ──
        df["return_1d"] = df["Close"].pct_change(1)
        df["return_5d"] = df["Close"].pct_change(5)
        df["return_20d"] = df["Close"].pct_change(20)
        df["volatility_20d"] = df["return_1d"].rolling(20).std()
        df["gap"] = (df["Open"] - df["Close"].shift(1)) / df["Close"].shift(1).replace(0, np.nan)

        # ── Technical features ──
        df["rsi_14"] = cls._compute_rsi(df["Close"], 14)
        df["macd_signal"] = cls._compute_macd_signal(df["Close"])
        df["bb_position"] = cls._compute_bb_position(df["Close"], 20)
        df["macd_signal_norm"] = df["macd_signal"] / df["Close"].replace(0, np.nan)

        # ── Volume features ──
        vol_sma20 = df["Volume"].rolling(20).mean()
        df["volume_ratio_20d"] = df["Volume"] / vol_sma20.replace(0, np.nan)
        df["volume_trend_5d"] = df["Volume"].pct_change(5)

        # ── Fundamental features (no look-ahead broadcasting) ──
        df["pe_ratio"] = np.nan
        df["pb_ratio"] = np.nan
        df["market_cap_log"] = np.nan

        # ── Calendar features ──
        df["day_of_week"] = df.index.dayofweek
        df["month"] = df.index.month

        if include_target:
            df["target_5d"] = df["Close"].pct_change(5).shift(-5)

        return df

    async def build_features(
        self,
        symbol: str,
        period: str = "2y",
        information_cutoff: Any = None,
    ) -> Tuple[pd.DataFrame, pd.Series]:
        """Build feature matrix and 5-day forward return target.

        Returns:
            (X, y) — feature DataFrame and target Series, both aligned by date.
            Rows with NaN in target (last 5 days) or across continuity breaks are excluded.
        """
        from app.core.instrument_resolver import (
            quarantine_corporate_action_bars,
            segment_ohlcv_by_continuity,
        )
        from app.core.pit import enforce_ohlcv_cutoff
        from app.data.market_data_provider import (
            AdjustmentMode,
            ensure_consistent_adjustment_mode,
            summarize_ohlcv_diagnostics,
            sync_adjustment_mode_attr,
        )

        use_verified_flag = getattr(market_data, "_get_upstox", lambda: None)() is not None
        hist_kwargs: Dict[str, Any] = {"period": period, "interval": "1d"}
        if information_cutoff is not None:
            hist_kwargs["information_cutoff"] = information_cutoff
        if use_verified_flag:
            hist_kwargs["require_verified_adjustment"] = True

        try:
            history_result = await market_data.get_history(symbol, **hist_kwargs)
        except TypeError:
            if "require_verified_adjustment" in hist_kwargs:
                fallback_kwargs = {k: v for k, v in hist_kwargs.items() if k != "require_verified_adjustment"}
                try:
                    history_result = await market_data.get_history(symbol, **fallback_kwargs)
                except TypeError:
                    history_result = await market_data.get_history(symbol, period=period, interval='1d')
            else:
                history_result = await market_data.get_history(symbol, period=period, interval='1d')

        if not history_result.available:
            reason = history_result.reason or 'Data unavailable'
            raise ValueError(f'Historical data unavailable for {symbol}: {reason}')
        hist = history_result.data  # This is already a normalized DataFrame

        if information_cutoff is not None and hist is not None and not hist.empty:
            hist = enforce_ohlcv_cutoff(hist, symbol, information_cutoff, interval="1d")

        if hist is not None and not hist.empty:
            hist = sync_adjustment_mode_attr(hist, getattr(history_result, "adjustment_mode", None))
            hist, _ = quarantine_corporate_action_bars(hist, symbol)

        if hist is None or hist.empty or len(hist) < self.MIN_WARMUP_BARS:
            raise ValueError(
                f"Insufficient data for {symbol}: need {self.MIN_WARMUP_BARS}+ daily bars "
                f"for indicator warm-up (found {len(hist) if hist is not None else 0})"
            )

        verified_adj = ensure_consistent_adjustment_mode(
            {"historical": hist},
            allow_unverified=False,
        )

        # Compute rolling indicators and forward target per continuous segment so no
        # calculation bridges across corporate actions, quarantined gaps, or unverified breaks,
        # and drop the initial (MIN_WARMUP_BARS - 1) burn-in bars per segment for live warm-up parity.
        burn_in = self.MIN_WARMUP_BARS - 1
        segments = segment_ohlcv_by_continuity(hist, symbol=symbol)
        computed_segments = [
            self._compute_segment_features(seg, include_target=True).iloc[burn_in:]
            for seg in segments
            if len(seg) >= self.MIN_WARMUP_BARS
        ]
        if not computed_segments:
            raise ValueError(
                f"Insufficient continuous history for {symbol}: need {self.MIN_WARMUP_BARS}+ "
                f"daily bars within a single continuous segment for indicator warm-up"
            )
        df = pd.concat(computed_segments, axis=0).sort_index()
        df["pb_ratio"] = np.nan  # No historical look-ahead leakage into price-only history

        # Select feature columns and drop NaN rows
        # Replace inf with NaN, THEN drop NaN rows.
        # CRITICAL: dropna() does NOT remove inf — XGBoost crashes on inf values.
        # CRITICAL: Exclude pb_ratio/pe_ratio/market_cap_log from dropna subset, as they are NaN
        # when provider fundamentals are unavailable. XGBoost handles NaN natively.
        feature_cols = list(self.FEATURE_NAMES)
        dropna_cols = [c for c in feature_cols if c not in self._NAN_PRESERVE_COLS] + ["target_5d"]
        df_features = df[feature_cols + ["target_5d"]]
        df_features = df_features.replace([np.inf, -np.inf], np.nan).dropna(subset=dropna_cols)

        if len(df_features) < self.MIN_COMPLETE_HISTORICAL_ROWS:
            raise ValueError(
                f"Too few complete post-warmup rows for {symbol}: {len(df_features)} "
                f"(need {self.MIN_COMPLETE_HISTORICAL_ROWS}+)"
            )

        X = df_features[feature_cols].astype(float)
        y = df_features["target_5d"].astype(float)
        X.attrs["feature_version"] = self.ACTIVE_FEATURE_VERSION
        X.attrs["min_warmup_bars"] = self.MIN_WARMUP_BARS
        X.attrs["adjustment_mode"] = verified_adj.value
        raw_diag = getattr(history_result, "diagnostics", None) or (
            hist.attrs.get("normalization_diagnostics") if isinstance(getattr(hist, "attrs", None), dict) else None
        )
        diag_summary = summarize_ohlcv_diagnostics(raw_diag)
        if diag_summary is not None:
            X.attrs["normalization_diagnostics"] = diag_summary
            self._last_build_diagnostics[symbol.upper()] = diag_summary
        self._last_build_adjustment_mode[symbol.upper()] = verified_adj.value

        return X, y

    async def build_live_features(
        self,
        symbol: str,
        information_cutoff: Any = None,
        expected_adjustment_mode: Optional[str] = None,
    ) -> Dict[str, float]:
        """Build feature vector for the most recent trading day (for prediction).

        Returns a dict of feature_name -> value for model input.
        Enforces:
        - 1-year lookback (250+ bars) for train/serve indicator warm-up parity (M1.1)
        - Explicit abstention on missing/unwarmed technical indicators (M1.2)
        - Scale-invariant feature compatibility (M1.5)
        - Verified comparable AdjustmentMode enforcement (rejects UNVERIFIED / mismatches)
        - Continuity segmentation so rolling windows never cross corporate actions
        """
        from app.core.instrument_resolver import (
            quarantine_corporate_action_bars,
            segment_ohlcv_by_continuity,
        )
        from app.core.pit import enforce_ohlcv_cutoff
        from app.data.market_data_provider import (
            ensure_consistent_adjustment_mode,
            summarize_ohlcv_diagnostics,
            sync_adjustment_mode_attr,
        )

        # M1.1: 1y lookback (~252 trading days) ensures parity with training indicator convergence
        use_verified_flag = getattr(market_data, "_get_upstox", lambda: None)() is not None
        hist_kwargs: Dict[str, Any] = {"period": "1y", "interval": "1d"}
        if information_cutoff is not None:
            hist_kwargs["information_cutoff"] = information_cutoff
        if use_verified_flag:
            hist_kwargs["require_verified_adjustment"] = True

        try:
            history_result = await market_data.get_history(symbol, **hist_kwargs)
        except TypeError:
            if "require_verified_adjustment" in hist_kwargs:
                fallback_kwargs = {k: v for k, v in hist_kwargs.items() if k != "require_verified_adjustment"}
                try:
                    history_result = await market_data.get_history(symbol, **fallback_kwargs)
                except TypeError:
                    history_result = await market_data.get_history(symbol, period='1y', interval='1d')
            else:
                history_result = await market_data.get_history(symbol, period='1y', interval='1d')

        if not history_result.available:
            reason = history_result.reason or 'Data unavailable'
            raise ValueError(f'Historical data unavailable for {symbol}: {reason}')
        hist = history_result.data

        if information_cutoff is not None and hist is not None and not hist.empty:
            hist = enforce_ohlcv_cutoff(hist, symbol, information_cutoff, interval="1d")

        if hist is None or hist.empty:
            raise ValueError(f"Insufficient recent data for {symbol}: need 100+ daily bars for indicator warm-up (found 0)")

        hist = sync_adjustment_mode_attr(hist, getattr(history_result, "adjustment_mode", None))
        hist, _ = quarantine_corporate_action_bars(hist, symbol)
        if hist is None or hist.empty:
            raise ValueError(f"Insufficient recent data for {symbol}: need 100+ daily bars for indicator warm-up (found 0)")

        segments = segment_ohlcv_by_continuity(hist, symbol=symbol)
        if not segments:
            raise ValueError(f"Insufficient recent data for {symbol}: need 100+ daily bars for indicator warm-up (no continuous segment)")
        latest_seg = segments[-1]

        if len(latest_seg) < self.MIN_WARMUP_BARS:
            raise ValueError(
                f"Insufficient recent data for {symbol}: need {self.MIN_WARMUP_BARS}+ daily bars "
                f"for indicator warm-up (found {len(latest_seg)} continuous)"
            )

        datasets_to_check: Dict[str, pd.DataFrame] = {"live": hist}
        if expected_adjustment_mode is not None:
            ref_df = pd.DataFrame({"_ref": [1.0]})
            ref_df.attrs["adjustment_mode"] = expected_adjustment_mode
            datasets_to_check["historical"] = ref_df
        verified_adj = ensure_consistent_adjustment_mode(datasets_to_check, allow_unverified=False)
        self._last_live_adjustment_mode[symbol.upper()] = verified_adj.value

        valid_close_bars = int(pd.to_numeric(latest_seg["Close"], errors="coerce").dropna().shape[0])
        if valid_close_bars < self.MIN_WARMUP_BARS:
            raise ValueError(
                f"Insufficient valid price observations for {symbol}: need {self.MIN_WARMUP_BARS}+ "
                f"daily bars for indicator warm-up (found {valid_close_bars})"
            )

        # Compute all features identically to historical segments, validate post-burn-in tail
        df = self._compute_segment_features(latest_seg, include_target=False)
        warmed = df.iloc[self.MIN_WARMUP_BARS - 1 :]
        if warmed.empty:
            raise ValueError(
                f"Insufficient warmed observations for {symbol}: need {self.MIN_WARMUP_BARS}+ daily bars for indicator warm-up"
            )

        last = warmed.iloc[-1]
        features: Dict[str, float] = {}

        for col in self.FEATURE_NAMES:
            val = last.get(col)
            if col in self._NAN_PRESERVE_COLS:
                features[col] = np.nan  # Always NaN — match training
            elif col in self._REQUIRED_PRICE_TECH_FEATURES:
                if val is None or pd.isna(val) or np.isinf(val):
                    raise ValueError(
                        f"Feature '{col}' could not be computed for {symbol} (insufficient history or incomplete warm-up). "
                        f"Abstaining from prediction."
                    )
                features[col] = float(val)
            else:
                if val is None or pd.isna(val) or np.isinf(val):
                    raise ValueError(
                        f"Feature '{col}' is invalid/missing for {symbol}; abstaining from prediction."
                    )
                features[col] = float(val)

        # Also store normalized MACD feature for V2 consumers
        macd_norm = last.get("macd_signal_norm", np.nan)
        features["macd_signal_norm"] = float(macd_norm) if macd_norm is not None else np.nan

        last_idx = latest_seg.index[-1]
        self._last_live_bar_meta[symbol.upper()] = {
            "close": float(latest_seg["Close"].iloc[-1]),
            "timestamp": last_idx.isoformat() if hasattr(last_idx, "isoformat") else str(last_idx),
        }
        raw_live_diag = getattr(history_result, "diagnostics", None) or (
            hist.attrs.get("normalization_diagnostics") if isinstance(getattr(hist, "attrs", None), dict) else None
        )
        live_diag_summary = summarize_ohlcv_diagnostics(raw_live_diag)
        if live_diag_summary is not None:
            self._last_live_diagnostics[symbol.upper()] = live_diag_summary

        return features

    async def build_live_feature_frame(
        self,
        symbol: str,
        information_cutoff: Any = None,
        expected_adjustment_mode: Optional[str] = None,
    ) -> pd.DataFrame:
        """Return single-row DataFrame matching ``build_features()[0]`` schema, column order, and dtypes."""
        features = await self.build_live_features(
            symbol,
            information_cutoff=information_cutoff,
            expected_adjustment_mode=expected_adjustment_mode,
        )
        cols = list(self.FEATURE_NAMES)
        frame = pd.DataFrame([{c: features[c] for c in cols}])[cols].astype(float)
        frame.attrs["feature_version"] = self.ACTIVE_FEATURE_VERSION
        frame.attrs["min_warmup_bars"] = self.MIN_WARMUP_BARS
        if symbol.upper() in self._last_live_adjustment_mode:
            frame.attrs["adjustment_mode"] = self._last_live_adjustment_mode[symbol.upper()]
        if symbol.upper() in self._last_live_diagnostics:
            frame.attrs["normalization_diagnostics"] = self._last_live_diagnostics[symbol.upper()]
        return frame

    # ── Technical indicator helpers ──

    @staticmethod
    def _compute_rsi(close: pd.Series, period: int = 14) -> pd.Series:
        """Compute RSI (0-100) using canonical Wilder RMA."""
        return compute_rsi(close, period=period)

    @staticmethod
    def _compute_macd_signal(close: pd.Series) -> pd.Series:
        """MACD signal line crossover value (MACD - Signal) using canonical SMA-seeded EMA."""
        _, _, hist = compute_macd(close, fast=12, slow=26, signal=9)
        return hist

    @staticmethod
    def _compute_bb_position(close: pd.Series, period: int = 20) -> pd.Series:
        """Position within Bollinger Bands (0 = lower, 1 = upper) using population std (ddof=0)."""
        _, _, _, percent_b, _ = compute_bollinger_bands(close, period=period, num_std=2.0, ddof=0)
        return percent_b


# Module-level aliases for direct import
FEATURE_NAMES_V1 = FeatureEngineer.FEATURE_NAMES_V1
FEATURE_NAMES_V2 = FeatureEngineer.FEATURE_NAMES_V2
FEATURE_NAMES = FeatureEngineer.FEATURE_NAMES
ACTIVE_FEATURE_VERSION = FeatureEngineer.ACTIVE_FEATURE_VERSION
MIN_WARMUP_BARS = FeatureEngineer.MIN_WARMUP_BARS
