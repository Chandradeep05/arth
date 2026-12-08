"""
Risk Intelligence Engine (Module 05 — Phase 1 Basic).

Computes composite risk scores across dimensions:
- Volatility risk (30-day standard deviation)
- Liquidity risk (average volume analysis)
- Financial health risk (debt-to-equity, current ratio)

Each dimension scored 0-100, composite is weighted average.
All outputs include confidence scores and contributing factors.

D/E Ratio Normalization:
    yfinance ALWAYS returns debtToEquity as a percentage
    (e.g., 36.65 means D/E ratio of 0.3665x).
    We always divide by 100 to get the true ratio.

    Different sectors have fundamentally different capital structures:
    - Banks/NBFCs: D/E of 4-10x is normal (they lend deposits)
    - Utilities/Power: D/E of 2-5x is normal (capital-intensive, regulated)
    - IT/FMCG/Pharma: D/E above 1x is a yellow flag

    We use sector-aware thresholds so HDFCBANK at D/E 7x
    doesn't get flagged as "Critical Risk" when that's standard
    for its business model.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from app.core.logging import get_logger
from app.data.market_data_provider import market_data

logger = get_logger(__name__)

# ── Sector-Aware D/E Thresholds ──
# Each tuple: (low_max, moderate_max, high_max)
# Anything above high_max → "Very high leverage"
_DE_THRESHOLDS: Dict[str, tuple] = {
    # Financial sector: banks make money by leveraging deposits
    "financial_services": (4.0, 8.0, 12.0),
    "financials":         (4.0, 8.0, 12.0),
    "banks":              (5.0, 10.0, 15.0),
    # Utilities: capital-intensive, regulated, stable cash flows
    "utilities":          (2.0, 4.0, 6.0),
    # Real estate: asset-heavy, mortgage-backed
    "real_estate":        (2.0, 4.0, 7.0),
    # Energy / industrials: moderate leverage is normal
    "energy":             (1.0, 2.5, 4.0),
    "industrials":        (1.0, 2.0, 3.5),
    # Default for tech, FMCG, pharma, consumer — low leverage expected
    "_default":           (0.5, 1.5, 3.0),
}


def _get_de_thresholds(sector: Optional[str]) -> tuple:
    """Get sector-appropriate D/E thresholds."""
    if not sector:
        return _DE_THRESHOLDS["_default"]
    key = sector.lower().replace(" ", "_")
    # Check exact match first, then partial matches
    if key in _DE_THRESHOLDS:
        return _DE_THRESHOLDS[key]
    # Partial keyword matching for sector strings
    for keyword, thresholds in _DE_THRESHOLDS.items():
        if keyword != "_default" and keyword in key:
            return thresholds
    return _DE_THRESHOLDS["_default"]


class RiskEngine:
    """Computes multi-dimensional risk scores for stocks."""

    def __init__(self):
        self._data = market_data

    async def compute_risk(
        self,
        symbol: str,
        information_cutoff: Any = None,
    ) -> Dict[str, Any]:
        """Compute composite risk score for a symbol."""
        from app.core.pit import (
            enforce_fundamentals_cutoff,
            enforce_ohlcv_cutoff,
            parse_pit_timestamp,
        )
        from app.data.cache import CacheManager
        from app.dependencies import get_redis

        cutoff_utc = (
            parse_pit_timestamp(information_cutoff, require_tz=True)
            if information_cutoff is not None
            else None
        )

        dimensions = []
        factors_all: List[str] = []

        if hasattr(self._data, "get_history_cache_identity"):
            primary_provider, expected_adj = self._data.get_history_cache_identity(symbol, "1d")
        else:
            primary_provider, expected_adj = None, "UNVERIFIED"

        cache = None
        expected_ohlcv_key = None
        if cutoff_utc is None:
            # Route live un-cutoff calls through Redis cache to avoid redundant API calls.
            redis = await get_redis()
            cache = CacheManager(redis)
            expected_ohlcv_key = cache.ohlcv_key(
                symbol,
                "3mo",
                "1d",
                adjustment_mode=expected_adj,
                provider=primary_provider,
            )

        async def _fetch_company(symbol, **kw):
            if cutoff_utc is not None:
                try:
                    result = await self._data.get_company_info(symbol, information_cutoff=cutoff_utc)
                except TypeError:
                    result = await self._data.get_company_info(symbol)
                data = result.data if result.available else None
                if not data:
                    return None
                filtered, _ = enforce_fundamentals_cutoff(data, cutoff_utc)
                return filtered or None
            result = await self._data.get_company_info(symbol)
            return result.data if result.available else None

        async def _fetch_ohlcv(symbol, period="3mo", interval="1d", **kw):
            from app.data.market_data_provider import (
                AdjustmentMode,
                reconcile_ohlcv_diagnostics_summary,
                summarize_ohlcv_diagnostics,
            )
            if cutoff_utc is not None:
                try:
                    result = await self._data.get_history(
                        symbol, period=period, interval=interval, information_cutoff=cutoff_utc
                    )
                except TypeError:
                    result = await self._data.get_history(symbol, period=period, interval=interval)
            else:
                result = await self._data.get_history(symbol, period=period, interval=interval)
            if not result.available or result.data is None:
                return None
            df = result.data
            raw_diag = getattr(result, "diagnostics", None) or (
                df.attrs.get("normalization_diagnostics") if isinstance(getattr(df, "attrs", None), dict) else None
            )
            pit_dropped = 0
            if cutoff_utc is not None and isinstance(df, pd.DataFrame) and not df.empty:
                pre_pit_len = len(df)
                df = enforce_ohlcv_cutoff(df, symbol, cutoff_utc, interval=interval)
                pit_dropped = max(0, pre_pit_len - len(df))
                if df is None or df.empty:
                    return None
            raw_res_adj = getattr(result, "adjustment_mode", None)
            if not isinstance(raw_res_adj, str):
                raw_res_adj = None
            raw_df_adj = df.attrs.get("adjustment_mode") if isinstance(getattr(df, "attrs", None), dict) else None
            actual_adj = raw_res_adj or raw_df_adj or AdjustmentMode.UNVERIFIED.value
            actual_src = getattr(result, "source", None)
            if not isinstance(actual_src, str) or not actual_src:
                actual_src = primary_provider or "unknown"
            diag_summary = (
                reconcile_ohlcv_diagnostics_summary(
                    raw_diag, len(df), pit_dropped_future_bars=pit_dropped
                )
                if raw_diag is not None and cutoff_utc is not None
                else summarize_ohlcv_diagnostics(raw_diag)
            )
            # Serialize DataFrame to cache-safe canonical dict-of-records matching OHLCVBar
            if isinstance(df, pd.DataFrame) and not df.empty:
                bars = []
                for dt, row in df.iterrows():
                    bars.append({
                        "date": dt.isoformat() if hasattr(dt, "isoformat") else str(dt),
                        "open": float(row["Open"]),
                        "high": float(row["High"]),
                        "low": float(row["Low"]),
                        "close": float(row["Close"]),
                        "volume": int(row["Volume"]),
                    })
                payload: Dict[str, Any] = {
                    "bars": bars,
                    "_source": actual_src,
                    "_adjustment_mode": actual_adj,
                }
                if diag_summary is not None:
                    payload["_diagnostics"] = diag_summary
                if expected_ohlcv_key is not None and cache is not None:
                    actual_key = cache.ohlcv_key(
                        symbol,
                        period,
                        interval,
                        adjustment_mode=actual_adj,
                        provider=actual_src,
                    )
                    if actual_key != expected_ohlcv_key:
                        payload["_cache_write_key"] = actual_key
                return payload
            return None

        if cache is not None and expected_ohlcv_key is not None:
            company = await cache.get_or_fetch(
                key=cache.company_key(symbol),
                fetch_func=_fetch_company,
                ttl=3600,  # 1 hour — fundamentals don't change intraday
                symbol=symbol,
            )

            ohlcv_result = await cache.get_or_fetch(
                key=expected_ohlcv_key,
                fetch_func=_fetch_ohlcv,
                ttl=300,  # 5 min — price data
                symbol=symbol, period="3mo", interval="1d",
            )
        else:
            # Never read from or write to live Redis caches under a historical PIT cutoff
            company = await _fetch_company(symbol)
            ohlcv_result = await _fetch_ohlcv(symbol, period="3mo", interval="1d")

        # Unwrap OHLCV from cache format → reconstruct DataFrame preserving provenance & diagnostics
        from app.data.market_data_provider import (
            AdjustmentMode,
            ensure_consistent_adjustment_mode,
            normalize_ohlcv,
            summarize_ohlcv_diagnostics,
            sync_adjustment_mode_attr,
        )
        ohlcv = None
        prov_adj = AdjustmentMode.UNVERIFIED.value
        ohlcv_diag = None
        if isinstance(ohlcv_result, dict):
            ohlcv_result.pop("_cache_hit", None)
            ohlcv_result.pop("_cached_at", None)
            ohlcv_result.pop("_cache_write_key", None)
            cache_source_meta = ohlcv_result.pop("_cache_source", None)
            prov_source = ohlcv_result.pop("_source", None) or cache_source_meta or primary_provider or "cache"
            prov_adj = ohlcv_result.pop("_adjustment_mode", None) or AdjustmentMode.UNVERIFIED.value
            ohlcv_diag = summarize_ohlcv_diagnostics(ohlcv_result.pop("_diagnostics", None))
            bars = ohlcv_result.get("bars")
            if bars and isinstance(bars, list):
                ohlcv = normalize_ohlcv(bars, source=prov_source, adjustment_mode=prov_adj)
                if ohlcv is not None and not ohlcv.empty:
                    prov_adj = ensure_consistent_adjustment_mode([ohlcv], allow_unverified=True).value
                    if ohlcv_diag is not None:
                        ohlcv.attrs["normalization_diagnostics"] = ohlcv_diag
        elif isinstance(ohlcv_result, pd.DataFrame):
            ohlcv_diag = summarize_ohlcv_diagnostics(
                ohlcv_result.attrs.get("normalization_diagnostics")
                if isinstance(getattr(ohlcv_result, "attrs", None), dict)
                else None
            )
            ohlcv = sync_adjustment_mode_attr(ohlcv_result, AdjustmentMode.UNVERIFIED.value)
            if not ohlcv.empty:
                prov_adj = ensure_consistent_adjustment_mode([ohlcv], allow_unverified=True).value
                if ohlcv_diag is not None:
                    ohlcv.attrs["normalization_diagnostics"] = ohlcv_diag

        # Clean cache metadata from company
        if company:
            company.pop("_cache_hit", None)
            company.pop("_cached_at", None)
            company.pop("_cache_source", None)

        metrics = company.get("metrics", {}) if company else {}
        sector = company.get("sector") if company else None

        # ── Volatility Risk ──
        vol_score, vol_factors, vol_avail = self._compute_volatility_risk(ohlcv)
        dimensions.append({
            "dimension": "volatility",
            "available": vol_avail,
            "score": vol_score,
            "label": self._risk_label(vol_score),
            "factors": vol_factors,
        })
        factors_all.extend(vol_factors)

        # ── Liquidity Risk ──
        liq_score, liq_factors, liq_avail = self._compute_liquidity_risk(ohlcv)
        dimensions.append({
            "dimension": "liquidity",
            "available": liq_avail,
            "score": liq_score,
            "label": self._risk_label(liq_score),
            "factors": liq_factors,
        })
        factors_all.extend(liq_factors)

        # ── Financial Health Risk (sector-aware) ──
        fin_score, fin_factors, fin_avail = self._compute_financial_risk(metrics, sector)
        dimensions.append({
            "dimension": "financial_health",
            "available": fin_avail,
            "score": fin_score,
            "label": self._risk_label(fin_score),
            "factors": fin_factors,
        })
        factors_all.extend(fin_factors)

        all_unavail = not (vol_avail or liq_avail or fin_avail)

        # ── Composite Score (weighted average of AVAILABLE dimensions only) ──
        weights = {"volatility": 0.35, "liquidity": 0.25, "financial_health": 0.40}
        scored = [d for d in dimensions if d.get("available", True)]
        if scored:
            wsum = sum(weights.get(d["dimension"], 0.33) for d in scored)
            composite = sum(
                d["score"] * weights.get(d["dimension"], 0.33) / wsum
                for d in scored
            )
        else:
            composite = None

        # Confidence scales with data availability
        available_count = sum(1 for d in dimensions if d.get("available", True))
        confidence = round(available_count / len(dimensions) * 100, 1) if dimensions else 0.0

        if ohlcv is not None and prov_adj == "UNVERIFIED":
            vol_factors.append("Price adjustment semantics unverified (short-window assessment only)")
        if ohlcv_diag and (
            ohlcv_diag.get("dropped_rows", 0) > 0
            or ohlcv_diag.get("quarantined_bars", 0) > 0
            or ohlcv_diag.get("discontinuity_count", 0) > 0
        ):
            vol_factors.append(
                f"OHLCV anomalies/quarantine detected (dropped={ohlcv_diag.get('dropped_rows', 0)}, "
                f"quarantined={ohlcv_diag.get('quarantined_bars', 0)}, "
                f"discontinuities={ohlcv_diag.get('discontinuity_count', 0)})"
            )

        return {
            "available": not all_unavail,
            "symbol": symbol.upper(),
            "ohlcv_adjustment_mode": prov_adj if (ohlcv is not None and not getattr(ohlcv, "empty", False)) else None,
            "data_quality_diagnostics": ohlcv_diag,
            "information_cutoff": cutoff_utc.isoformat() if cutoff_utc is not None else None,
            "composite_score": round(composite, 1) if composite is not None else None,
            "composite_label": self._risk_label(composite) if composite is not None else "Insufficient data",
            "dimensions": dimensions,
            "sector": sector,
            "confidence": confidence,
            "computed_at": (cutoff_utc or datetime.now(timezone.utc)).isoformat(),
            "disclaimer": (
                "⚠ Risk scores are probabilistic assessments, not guarantees. "
                "Past risk patterns may not predict future outcomes."
            ),
        }

    def _compute_volatility_risk(
        self, ohlcv: Optional[List[Dict[str, Any]]]
    ) -> tuple[float, List[str], bool]:
        """Volatility risk from 30-day price standard deviation."""
        factors = []

        if ohlcv is None or (hasattr(ohlcv, "empty") and ohlcv.empty) or len(ohlcv) < 5:
            return 50.0, ["Insufficient data for volatility calculation"], False

        if isinstance(ohlcv, pd.DataFrame):
            closes = ohlcv["Close"].tail(30).values
        else:
            closes = [bar.get("Close", bar.get("close")) for bar in ohlcv[-30:]]

        closes = pd.to_numeric(pd.Series(closes), errors='coerce').dropna().values
        closes = closes[closes > 0]
        if len(closes) < 5:
            return 50.0, ["Insufficient data for volatility calculation"], False

        returns = np.diff(np.log(closes))
        if len(returns) == 0:
            return 50.0, ["Insufficient data for volatility calculation"], False

        daily_vol = float(np.std(returns))
        annualized_vol = daily_vol * np.sqrt(252) * 100

        # Score: 0-10% vol = low risk, >40% = high risk
        if annualized_vol < 15:
            score = 20.0
            factors.append(f"Low volatility ({annualized_vol:.1f}% annualized)")
        elif annualized_vol < 25:
            score = 40.0
            factors.append(f"Moderate volatility ({annualized_vol:.1f}% annualized)")
        elif annualized_vol < 35:
            score = 65.0
            factors.append(f"High volatility ({annualized_vol:.1f}% annualized)")
        else:
            score = 85.0
            factors.append(f"Very high volatility ({annualized_vol:.1f}% annualized)")

        # Check for large recent moves
        max_daily = float(np.max(np.abs(returns))) * 100
        if max_daily > 5:
            score = min(score + 10, 100)
            factors.append(f"Large single-day move: {max_daily:.1f}%")

        return round(score, 1), factors, True

    def _compute_liquidity_risk(
        self, ohlcv: Optional[List[Dict[str, Any]]]
    ) -> tuple[float, List[str], bool]:
        """Liquidity risk from average trading volume."""
        factors = []

        if ohlcv is None or (hasattr(ohlcv, "empty") and ohlcv.empty) or len(ohlcv) < 5:
            return 50.0, ["Insufficient data for liquidity analysis"], False

        if isinstance(ohlcv, pd.DataFrame):
            volumes = ohlcv["Volume"].tail(20).values
        else:
            volumes = [bar.get("Volume", bar.get("volume")) for bar in ohlcv[-20:]]

        volumes = pd.to_numeric(pd.Series(volumes), errors='coerce').dropna().values
        volumes = volumes[volumes >= 0]
        if len(volumes) == 0:
            return 50.0, ["Insufficient data for liquidity analysis"], False

        avg_vol = float(np.mean(volumes))

        # Higher volume = lower liquidity risk
        if avg_vol > 10_000_000:
            score = 10.0
            factors.append(f"Very high liquidity (avg vol: {avg_vol/1e6:.1f}M)")
        elif avg_vol > 1_000_000:
            score = 25.0
            factors.append(f"Good liquidity (avg vol: {avg_vol/1e6:.1f}M)")
        elif avg_vol > 100_000:
            score = 50.0
            factors.append(f"Moderate liquidity (avg vol: {avg_vol/1e3:.0f}K)")
        else:
            score = 80.0
            factors.append(f"Low liquidity (avg vol: {avg_vol/1e3:.0f}K)")

        # Volume trend
        recent_vol = float(np.mean(volumes[-5:]))
        if avg_vol > 0 and recent_vol / avg_vol < 0.5:
            score = min(score + 15, 100)
            factors.append("Volume declining — potential liquidity concern")

        return round(score, 1), factors, True

    def _compute_financial_risk(
        self, metrics: Dict[str, Any], sector: Optional[str] = None
    ) -> tuple[float, List[str], bool]:
        """
        Financial health risk from fundamentals.

        Uses sector-aware D/E thresholds because capital structure
        norms differ wildly by industry:
        - HDFCBANK (Financial Services): D/E ~7x is business-as-usual
        - POWERGRID (Utilities): D/E ~3x is expected for regulated utility
        - INFY (Technology): D/E ~0.1x is normal for asset-light IT
        """
        factors = []
        score = 50.0  # Default medium risk

        # Debt-to-Equity — sector-aware scoring
        # Strict architectural contract: de is consumed strictly as a normalized decimal ratio
        # (e.g. 0.37 for 0.37x, 0.08 for 0.08x). Provider adapters normalize upstream percentages to ratios.
        de = metrics.get("debt_to_equity")
        de_ratio = None
        if de is not None:
            try:
                de_ratio = float(de)
            except (ValueError, TypeError):
                de_ratio = None

        if de_ratio is not None:
            # Get sector-appropriate thresholds
            low_max, mod_max, high_max = _get_de_thresholds(sector)
            sector_label = f" [sector: {sector}]" if sector else ""

            if de_ratio < low_max:
                score -= 15
                factors.append(
                    f"Low leverage (D/E: {de_ratio:.2f}, threshold <{low_max}){sector_label}"
                )
            elif de_ratio < mod_max:
                factors.append(
                    f"Moderate leverage (D/E: {de_ratio:.2f}, normal for sector){sector_label}"
                )
            elif de_ratio < high_max:
                score += 15
                factors.append(
                    f"High leverage (D/E: {de_ratio:.2f}, above sector norm){sector_label}"
                )
            else:
                score += 25
                factors.append(
                    f"Very high leverage (D/E: {de_ratio:.2f}, "
                    f"sector threshold: {high_max}x) — debt concern{sector_label}"
                )

        # Current Ratio
        cr = metrics.get("current_ratio")
        if cr is not None:
            if cr > 2.0:
                score -= 10
                factors.append(f"Strong short-term liquidity (CR: {cr:.2f})")
            elif cr > 1.0:
                factors.append(f"Adequate short-term liquidity (CR: {cr:.2f})")
            else:
                score += 20
                factors.append(f"Weak short-term liquidity (CR: {cr:.2f}) — risk flag")

        # Profit Margin
        pm = metrics.get("profit_margin")
        if pm is not None:
            if pm > 0.15:
                score -= 10
                factors.append(f"Strong profitability (margin: {pm*100:.1f}%)")
            elif pm > 0:
                factors.append(f"Positive but thin margin ({pm*100:.1f}%)")
            else:
                score += 20
                factors.append(f"Negative margin ({pm*100:.1f}%) — profitability concern")

        # PE Ratio
        pe = metrics.get("pe_ratio")
        if pe is not None:
            if pe < 0:
                score += 15
                factors.append(f"Negative P/E ({pe:.1f}) — company not profitable")
            elif pe > 50:
                score += 10
                factors.append(f"Very high P/E ({pe:.1f}) — may be overvalued")
            else:
                score -= 5
                factors.append(f"Moderate valuation multiple (P/E: {pe:.1f})")

        # ROE
        roe = metrics.get("roe")
        if roe is not None:
            roe_pct = roe * 100.0 if abs(roe) < 2.0 else roe
            if roe_pct > 15.0:
                score -= 10
                factors.append(f"Strong return on equity (ROE: {roe_pct:.1f}%)")
            elif roe_pct < 0:
                score += 15
                factors.append(f"Negative return on equity (ROE: {roe_pct:.1f}%)")

        if not factors:
            factors.append("Limited fundamental data available")
            return round(max(0, min(100, score)), 1), factors, False

        return round(max(0, min(100, score)), 1), factors, True

    @staticmethod
    def _risk_label(score: float) -> str:
        if score < 25:
            return "Low Risk"
        elif score < 50:
            return "Medium Risk"
        elif score < 75:
            return "High Risk"
        return "Critical Risk"
