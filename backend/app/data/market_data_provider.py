from __future__ import annotations

import asyncio
import pandas as pd
from datetime import datetime, timezone
from enum import Enum
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Union
from app.core.logging import get_logger
from app.core.symbols import COMMON_INDIAN_SYMBOLS, is_indian_symbol, normalize_symbol

from dataclasses import dataclass

logger = get_logger(__name__)

class DataStatus(Enum):
    SUCCESS = "SUCCESS"
    EMPTY_DATA = "EMPTY_DATA"
    UNAVAILABLE_PROVIDER = "UNAVAILABLE_PROVIDER"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
    SYMBOL_NOT_FOUND = "SYMBOL_NOT_FOUND"
    RATE_LIMITED = "RATE_LIMITED"
    TEMPORARY_ERROR = "TEMPORARY_ERROR"


class AdjustmentMode(str, Enum):
    RAW_EXCHANGE = "RAW_EXCHANGE"
    SPLIT_ADJUSTED = "SPLIT_ADJUSTED"
    DIVIDEND_ADJUSTED = "DIVIDEND_ADJUSTED"
    DIVIDEND_SPLIT_ADJUSTED = "DIVIDEND_SPLIT_ADJUSTED"
    UNVERIFIED = "UNVERIFIED"


class AdjustmentModeConflictError(ValueError):
    """Raised when OHLCV datasets have missing, unverified, or conflicting AdjustmentModes."""


def ensure_consistent_adjustment_mode(
    datasets: Any,
    *,
    allow_unverified: bool = False,
) -> AdjustmentMode:
    """Validate that all non-empty OHLCV DataFrames share a single compatible AdjustmentMode."""
    if isinstance(datasets, dict):
        items = list(datasets.items())
    else:
        items = [(f"dataset_{idx}", df) for idx, df in enumerate(datasets)]

    observed: dict[str, AdjustmentMode] = {}
    for label, df in items:
        if df is None or (isinstance(df, pd.DataFrame) and df.empty):
            continue
        raw_mode = df.attrs.get("adjustment_mode") if hasattr(df, "attrs") and isinstance(df.attrs, dict) else None
        if not raw_mode:
            raise AdjustmentModeConflictError(
                f"Dataset '{label}' is missing attrs['adjustment_mode']; refusing implicit mixing."
            )
        try:
            mode = AdjustmentMode(str(raw_mode))
        except ValueError as exc:
            raise AdjustmentModeConflictError(
                f"Dataset '{label}' has unrecognized adjustment_mode={raw_mode!r}."
            ) from exc
        if mode == AdjustmentMode.UNVERIFIED and not allow_unverified:
            raise AdjustmentModeConflictError(
                f"Dataset '{label}' has adjustment_mode=UNVERIFIED; refusing unverified adjustment policy."
            )
        observed[str(label)] = mode

    if not observed:
        raise AdjustmentModeConflictError("No non-empty OHLCV datasets supplied for adjustment validation.")

    distinct = set(observed.values())
    if len(distinct) > 1:
        detail = ", ".join(f"{k}={v.value}" for k, v in observed.items())
        raise AdjustmentModeConflictError(
            f"Incompatible OHLCV adjustment modes across datasets: {detail}"
        )
    return next(iter(distinct))


@dataclass
class DataResult:
    data: Any | None
    status: DataStatus
    source: str | None = None
    reason: str | None = None
    adjustment_mode: str | None = None
    diagnostics: Any | None = None

    @property
    def available(self) -> bool:
        return self.status == DataStatus.SUCCESS and self.data is not None

CAPABILITIES = {
    "twelvedata": {
        "quote": True,
        "history": True,
        "company_info": True,
        "fundamentals": "partial",
        "news": False,
        "holders": False,
        "financials": False,
    },
    "nse": {
        "quote": True,
        "history": True,
        "company_info": True,
        "fundamentals": True,
        "news": False,
        "holders": False,
        "financials": False,
    },
    "finnhub": {
        "quote": True,
        "history": False,
        "company_info": True,
        "fundamentals": True,
        "news": True,
        "holders": False,
        "financials": False,
    },
    "fmp": {
        "quote": False,
        "history": False,
        "company_info": False,
        "fundamentals": True,
        "news": False,
        "holders": False,
        "financials": True,
    },
    "upstox": {
        "quote": True,
        "history": True,
        "company_info": True,
        "fundamentals": True,
        "news": True,
        "holders": False,
        "financials": True,
    },
}

_COMMON_INDIAN_SYMBOLS = COMMON_INDIAN_SYMBOLS

@dataclass(frozen=True)
class ShareAuditRecord:
    shares: float
    as_of: str
    source: str

    @property
    def source_doc(self) -> str:
        return self.source

# Auditable dataset of outstanding equity shares (source: official quarterly filings / exchange filings)
_INDIAN_SHARES_AUDIT: Dict[str, ShareAuditRecord] = {
    "RELIANCE": ShareAuditRecord(13_532_453_400, "2024-10", "NSE/BSE (Post 1:1 Bonus Issue)"),
    "TCS": ShareAuditRecord(3_618_087_500, "2024-09", "BSE Shareholding Pattern"),
    # Post-bonus allotment (Aug 28 2025, record date): 15,354,079,522 shares.
    # The previous value (15,286,388,000) was too low — it predated the bonus settlement.
    # Source: BSE Shareholding Pattern Q2FY26 (Oct 2025 filing, BSE Code 500180, ISIN INE040A01034).
    "HDFCBANK": ShareAuditRecord(15_354_079_522, "2025-10", "BSE Shareholding Pattern Q2FY26 (Oct 2025; post 1:1 bonus allotment Aug 28 2025)"),
    "INFY": ShareAuditRecord(4_151_000_000, "2024-09", "NSE Shareholding Pattern"),
    "ICICIBANK": ShareAuditRecord(7_068_000_000, "2024-09", "BSE Shareholding Pattern"),
    "BHARTIARTL": ShareAuditRecord(5_984_000_000, "2024-09", "NSE Filing"),
    "SBIN": ShareAuditRecord(8_924_600_000, "2024-09", "NSE Filing"),
    "ITC": ShareAuditRecord(12_498_000_000, "2024-09", "NSE Shareholding Pattern"),
    "LT": ShareAuditRecord(1_375_000_000, "2024-09", "BSE Filing"),
    "TATAMOTORS": ShareAuditRecord(3_704_420_000, "2025-09", "NSE Shareholding Pattern Q2FY26 (post DVR cancellation)"),
    "KOTAKBANK": ShareAuditRecord(1_988_000_000, "2024-09", "BSE Shareholding Pattern"),
    "HINDUNILVR": ShareAuditRecord(2_349_600_000, "2024-09", "BSE Shareholding Pattern"),
    "AXISBANK": ShareAuditRecord(3_090_000_000, "2024-09", "NSE Filing"),
    "BAJFINANCE": ShareAuditRecord(619_000_000, "2024-09", "BSE Filing"),
    "MARUTI": ShareAuditRecord(314_400_000, "2024-09", "NSE Filing"),
    "SUNPHARMA": ShareAuditRecord(2_399_000_000, "2024-09", "NSE Filing"),
    "TITAN": ShareAuditRecord(887_800_000, "2024-09", "BSE Filing"),
    "WIPRO": ShareAuditRecord(5_227_000_000, "2024-09", "BSE Filing"),
    "ADANIENT": ShareAuditRecord(1_140_000_000, "2024-09", "NSE Filing"),
    "NTPC": ShareAuditRecord(9_696_000_000, "2024-09", "NSE Filing"),
    "ONGC": ShareAuditRecord(12_580_000_000, "2024-09", "NSE Filing"),
    "POWERGRID": ShareAuditRecord(9_300_000_000, "2024-09", "NSE Filing"),
    "M&M": ShareAuditRecord(1_243_000_000, "2024-09", "NSE Filing"),
    "TATASTEEL": ShareAuditRecord(12_480_000_000, "2024-09", "NSE Filing"),
    "COALINDIA": ShareAuditRecord(6_162_000_000, "2024-09", "NSE Filing"),
    "HCLTECH": ShareAuditRecord(2_713_000_000, "2024-09", "NSE Filing"),
    "ASIANPAINT": ShareAuditRecord(959_000_000, "2024-09", "BSE Filing"),
    "BAJAJFINSV": ShareAuditRecord(1_595_000_000, "2024-09", "BSE Filing"),
    "JSWSTEEL": ShareAuditRecord(2_445_000_000, "2024-09", "NSE Filing"),
    "ADANIPORTS": ShareAuditRecord(2_160_000_000, "2024-09", "NSE Filing"),
    "ZOMATO": ShareAuditRecord(9_200_000_000, "2026-10", "BSE/NSE Filing (Eternal/Zomato)"),
    "ETERNAL": ShareAuditRecord(9_200_000_000, "2026-10", "BSE/NSE Filing (Eternal/Zomato)"),
    "JIOFIN": ShareAuditRecord(6_353_000_000, "2024-09", "NSE Filing"),
}

# Compatibility dictionary mapping symbol -> raw float share count
_INDIAN_SHARES_OUTSTANDING: Dict[str, float] = {k: v.shares for k, v in _INDIAN_SHARES_AUDIT.items()}

# Common symbol aliases
_SYMBOL_ALIASES = {
    "ETERNAL": "ZOMATO",
}

def _calculate_fallback_market_cap(symbol: str, price: Optional[float]):
    """Calculate market cap from price * shares outstanding for Indian equities with audit record."""
    if not price or float(price) <= 0:
        return None
    clean = symbol.upper().split(".")[0]
    canonical = _SYMBOL_ALIASES.get(clean, clean)
    rec = _INDIAN_SHARES_AUDIT.get(canonical) or _INDIAN_SHARES_AUDIT.get(clean)
    if rec:
        return (round(float(price) * rec.shares, 2), rec)
    return None


def normalize_ohlcv(data: Any, source: str = "unknown", adjustment_mode: str = "UNVERIFIED") -> pd.DataFrame | None:
    """
    Takes raw data from ANY provider (DataFrame, dict, or list) and returns a standardized,
    rigorously validated DataFrame with columns: Open, High, Low, Close, Volume, sorted
    chronologically ascending by UTC DatetimeIndex.

    Enforces:
    - Same validation pipeline for DataFrame, dict with 'bars', and list inputs
    - Required fields: Open, High, Low, Close, Volume
    - Numeric conversion and non-finite / NaN rejection
    - Strictly positive prices (Open, High, Low, Close > 0)
    - Non-negative volume (Volume >= 0)
    - Physical OHLC consistency: High >= Low, High >= Open, High >= Close, Low <= Open, Low <= Close
    - Timestamp validity and deduplication
    - Chronological ascending ordering
    - Source and adjustment_mode metadata tracking in df.attrs
    """
    if data is None:
        return None

    try:
        if isinstance(data, pd.DataFrame):
            if data.empty:
                return None
            df = data.copy()
        elif isinstance(data, dict) and 'bars' in data:
            bars = data['bars']
            if not bars:
                return None
            df = pd.DataFrame(bars)
        elif isinstance(data, list):
            if not data:
                return None
            df = pd.DataFrame(data)
        else:
            return None

        # Reset index if already a DatetimeIndex so column mapper can inspect it
        if isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index()
            # If the reset column is named 'index', rename to 'Datetime'
            if 'index' in df.columns and 'Datetime' not in df.columns:
                df = df.rename(columns={'index': 'Datetime'})

        # Select best datetime column among candidates to avoid duplicate 'Datetime' columns
        dt_candidates = ['datetime', 'timestamp', 'date', 'time', 't', 'index']
        best_dt_col = None
        for cand in dt_candidates:
            for c in df.columns:
                if str(c).lower() == cand:
                    best_dt_col = c
                    break
            if best_dt_col is not None:
                break

        col_map = {}
        for c in df.columns:
            clow = str(c).lower()
            if c == best_dt_col:
                col_map[c] = 'Datetime'
            elif clow in ['open', 'o']:
                col_map[c] = 'Open'
            elif clow in ['high', 'h']:
                col_map[c] = 'High'
            elif clow in ['low', 'l']:
                col_map[c] = 'Low'
            elif clow in ['close', 'c']:
                col_map[c] = 'Close'
            elif clow in ['volume', 'v', 'vol']:
                col_map[c] = 'Volume'

        df = df.rename(columns=col_map)
        df = df.loc[:, ~df.columns.duplicated()]

        required = ['Open', 'High', 'Low', 'Close', 'Volume']
        if not all(col in df.columns for col in required):
            return None

        # Mandatory Datetime requirement: fail closed if no valid timestamp column is present
        if 'Datetime' not in df.columns:
            return None

        dt_series = df['Datetime']
        if isinstance(dt_series, pd.DataFrame):
            dt_series = dt_series.iloc[:, 0]
        import numpy as np
        valid_dt = dt_series.dropna()
        if valid_dt.empty:
            return None
        sample = valid_dt.iloc[0]
        if isinstance(sample, (int, float, np.integer, np.floating)):
            unit = 'ms' if sample > 1e11 else 's'
            df['Datetime'] = pd.to_datetime(dt_series, unit=unit, utc=True, errors='coerce')
        else:
            df['Datetime'] = pd.to_datetime(dt_series, utc=True, errors='coerce')

        # Drop rows where Datetime conversion failed
        df = df.dropna(subset=['Datetime'])
        if df.empty:
            return None
        df = df.set_index('Datetime')

        if not isinstance(df.index, pd.DatetimeIndex):
            return None

        # Select only required columns
        df = df[required]

        # Numeric conversions and non-finite rejection
        for col in required:
            df[col] = pd.to_numeric(df[col], errors='coerce')

        # Drop rows with NaN or infinite values
        df = df.replace([np.inf, -np.inf], np.nan).dropna(subset=required)
        if df.empty:
            return None

        # Price positivity and volume non-negativity filter
        valid_pos = (
            (df['Open'] > 0) &
            (df['High'] > 0) &
            (df['Low'] > 0) &
            (df['Close'] > 0) &
            (df['Volume'] >= 0)
        )
        df = df[valid_pos]
        if df.empty:
            return None

        # Physical OHLC consistency filter: High is greatest, Low is smallest
        # Allow tiny floating tolerance (1e-6) for rounding
        valid_ohlc = (
            (df['High'] >= df['Low'] - 1e-6) &
            (df['High'] >= df['Open'] - 1e-6) &
            (df['High'] >= df['Close'] - 1e-6) &
            (df['Low'] <= df['Open'] + 1e-6) &
            (df['Low'] <= df['Close'] + 1e-6)
        )
        df = df[valid_ohlc]
        if df.empty:
            return None

        # Deduplicate timestamps, keeping last
        df = df[~df.index.duplicated(keep='last')]
        df = df.sort_index(ascending=True)

        # Record audit metadata in DataFrame attributes
        adj_val = adjustment_mode.value if isinstance(adjustment_mode, AdjustmentMode) else str(adjustment_mode)
        df.attrs['source'] = source
        df.attrs['adjustment_mode'] = adj_val

        return df
    except Exception as e:
        logger.error("ohlcv_normalization_failed", source=source, error=str(e))
        return None


class MarketDataProvider:
    """Unified interface for market data."""

    def __init__(self):
        from app.data.adapters.twelvedata import twelvedata_adapter
        from app.data.adapters.nse import nse_adapter
        from app.data.adapters.finnhub import finnhub_adapter
        from app.data.adapters.fmp import fmp_adapter

        self._twelve = twelvedata_adapter  # Use singleton — not a new instance
        self._nse = nse_adapter
        self._finnhub = finnhub_adapter
        self._fmp = fmp_adapter
        
        try:
            from app.config import get_settings
            if get_settings().upstox_enabled:
                from app.data.adapters.upstox import upstox_adapter
                self._upstox = upstox_adapter
            else:
                self._upstox = None
        except Exception:
            self._upstox = None

    async def _get_redis(self):
        try:
            from app.dependencies import get_redis
            return await get_redis()
        except Exception:
            return None

    def _get_upstox(self):
        if self._upstox is None:
            try:
                from app.config import get_settings
                if get_settings().upstox_enabled:
                    from app.data.adapters.upstox import upstox_adapter
                    self._upstox = upstox_adapter
            except Exception:
                self._upstox = None
        return self._upstox

    def _normalize_symbol(self, symbol: str) -> str:
        return normalize_symbol(symbol)

    def _check_capability(self, symbol: str, capability: str) -> DataResult | None:
        symbol = self._normalize_symbol(symbol)
        provider = self._get_provider(symbol)
        cap = CAPABILITIES.get(provider, {}).get(capability, False)
        if not cap:
            return DataResult(
                data=None,
                status=DataStatus.UNSUPPORTED_CAPABILITY,
                source=provider,
                reason=f"{provider} does not support {capability}",
            )
        return None

    def _get_chain(self, symbol: str, capability: str, allow_nse_fallback: bool = True) -> List[str]:
        s = self._normalize_symbol(symbol)
        from app.core.instrument_resolver import resolve_instrument, Market, AssetClass
        res = resolve_instrument(s)

        # Fail closed on unknown or unsupported instruments
        if res.market == Market.UNKNOWN or not res.is_supported:
            return []

        # Indices handling: verify provider support
        if res.asset_class == AssetClass.INDEX:
            if res.market == Market.IN:
                return ["nse"] if allow_nse_fallback and capability in ["quote", "history"] else []
            prov = res.provider_tickers
            if "twelvedata" in prov and capability in ["quote", "history"]:
                return ["twelvedata"]
            return []

        is_indian = is_indian_symbol(s) or res.market == Market.IN
        if is_indian:
            chain = []
            upstox = self._get_upstox()
            # Upstox is primary if enabled and has capability
            if upstox and CAPABILITIES.get("upstox", {}).get(capability):
                chain.append("upstox")
            # NSE as fallback for quote, history, company_info, fundamentals only if allowed
            if allow_nse_fallback and capability in ["quote", "history", "company_info", "fundamentals"]:
                chain.append("nse")
            return chain

        # US Stocks provider chain
        # FMP is intentionally excluded from quote chain — FMPAdapter.get_quote returns None
        # and would consume quota without providing data. FMP is only used for fundamentals/financials.
        quote_chain = ["twelvedata", "finnhub"]

        chains = {
            "quote": quote_chain,
            "history": ["twelvedata"],
            "company_info": ["finnhub", "twelvedata"],
            "fundamentals": ["finnhub", "fmp", "twelvedata"],
            "news": ["finnhub"],
            "financials": ["fmp"],
            "holders": [],
        }
        return chains.get(capability, ["twelvedata"])

    async def get_quote(self, symbol: str, allow_nse_fallback: bool = True) -> DataResult:
        symbol = self._normalize_symbol(symbol)
        is_indian = is_indian_symbol(symbol)
        chain = self._get_chain(symbol, "quote", allow_nse_fallback=allow_nse_fallback)
        for provider in chain:
            try:
                # Quota is governed inside each adapter at the outbound HTTP boundary AFTER cache checks,
                # ensuring that cache hits consume 0 quota tokens across all endpoints.
                if provider == "twelvedata":
                    data = await self._twelve.get_quote(symbol)
                elif provider == "nse":
                    if not allow_nse_fallback:
                        continue
                    data = await self._nse.get_quote(symbol)
                elif provider == "finnhub":
                    clean_sym = symbol.split(".")[0]
                    raw = await self._finnhub._throttled_get("quote", {"symbol": clean_sym})
                    if raw and raw.get("c"):
                        data = {
                            "symbol": symbol,
                            "price": raw.get("c"),
                            "change": raw.get("d"),
                            "percent_change": raw.get("dp"),
                            "change_percent": raw.get("dp"),
                            "open": raw.get("o") if raw.get("o") else None,
                            "high": raw.get("h") if raw.get("h") else None,
                            "low": raw.get("l") if raw.get("l") else None,
                            "previous_close": raw.get("pc") if raw.get("pc") else None,
                            "volume": None,
                            "market_cap": None,
                            "pe_ratio": None,
                            "timestamp": (
                                datetime.fromtimestamp(int(raw["t"]), tz=timezone.utc)
                                if raw.get("t") and str(raw["t"]).isdigit()
                                else None
                            ),
                            "exchange": "US",
                            "market": "us",
                            "currency": "USD",
                        }
                    else:
                        data = None
                elif provider == "upstox":
                    upstox = self._get_upstox()
                    data = await upstox.get_quote(symbol) if upstox else None
                elif provider == "fmp":
                    data = await self._fmp.get_quote(symbol)
                else:
                    data = None

                if data:
                    # Enrich Indian quotes with market_cap and pe_ratio from NSE if missing AND allowed
                    if is_indian and data.get("market_cap") is None:
                        if allow_nse_fallback:
                            try:
                                nse_quote = await self._nse.get_quote(symbol)
                                if nse_quote:
                                    if nse_quote.get("market_cap"):
                                        data["market_cap"] = nse_quote["market_cap"]
                                        logger.debug("nse_enrichment_market_cap", symbol=symbol, market_cap=nse_quote["market_cap"])
                                    if not data.get("pe_ratio") and nse_quote.get("pe_ratio"):
                                        data["pe_ratio"] = nse_quote["pe_ratio"]
                                else:
                                    logger.debug("nse_enrichment_no_data", symbol=symbol)
                            except Exception as enrich_err:
                                logger.warning("nse_enrichment_failed", symbol=symbol, error=str(enrich_err))

                        # Authoritative fallback from shares outstanding if exchange scraping failed or not permitted
                        if data.get("market_cap") is None:
                            calc_res = _calculate_fallback_market_cap(symbol, data.get("price"))
                            if calc_res:
                                computed_mcap, audit_rec = calc_res
                                data["market_cap"] = computed_mcap
                                data["market_cap_source"] = "computed"
                                data["market_cap_as_of"] = audit_rec.as_of
                                data["market_cap_source_doc"] = audit_rec.source
                    return DataResult(data, DataStatus.SUCCESS, provider)
            except Exception as e:
                logger.warning("quote_provider_failed", provider=provider, symbol=symbol, error=str(e))

        return DataResult(None, DataStatus.UNAVAILABLE_PROVIDER, chain[0] if chain else None, "No quote available")

    @staticmethod
    def adjustment_mode_for_provider(
        provider: str | None,
        interval: str = "1d",
        data: Any = None,
    ) -> str:
        """Return explicit AdjustmentMode policy for a provider + interval without silent upgrades."""
        if provider == "twelvedata":
            # TwelveData /time_series sends `adjust=splits` for daily/weekly/monthly
            # bars (1d/1wk/1mo -> SPLIT_ADJUSTED), whereas intraday and unrecognized
            # intervals are NOT split-adjusted per TwelveData docs and remain UNVERIFIED.
            from app.data.adapters.twelvedata import TwelveDataAdapter
            adj_mode = TwelveDataAdapter.adjustment_mode_for_interval(interval)
            if isinstance(data, dict) and data.get("adjustment_mode"):
                raw_adj = str(data["adjustment_mode"])
                if raw_adj in {m.value for m in AdjustmentMode}:
                    adj_mode = raw_adj
            return adj_mode
        if provider == "nse":
            return AdjustmentMode.RAW_EXCHANGE.value
        if provider == "upstox":
            # Upstox /v3/historical-candle sends no adjustment parameter and has not
            # been empirically verified against authenticated split/dividend histories.
            return AdjustmentMode.UNVERIFIED.value
        return AdjustmentMode.UNVERIFIED.value

    def get_history_cache_identity(self, symbol: str, interval: str = "1d") -> tuple[str | None, str]:
        """Return primary history (provider, adjustment_mode) used to segregate OHLCV cache keys."""
        norm = self._normalize_symbol(symbol)
        chain = self._get_chain(norm, "history")
        primary = chain[0] if chain else None
        return primary, self.adjustment_mode_for_provider(primary, interval)

    async def get_history(self, symbol: str, period: str = '1y', interval: str = '1d') -> DataResult:
        symbol = self._normalize_symbol(symbol)
        from app.core.instrument_resolver import resolve_instrument
        res = resolve_instrument(symbol)

        chain = self._get_chain(symbol, "history")
        for provider in chain:
            try:
                if provider == "twelvedata":
                    data = await self._twelve.get_ohlcv(symbol, period=period, interval=interval)
                elif provider == "nse":
                    data = await self._nse.get_ohlcv(symbol, period=period)
                elif provider == "upstox":
                    upstox = self._get_upstox()
                    data = await upstox.get_ohlcv(symbol, period=period, interval=interval) if upstox else None
                else:
                    data = None

                adj_mode = self.adjustment_mode_for_provider(provider, interval, data=data)
                df = normalize_ohlcv(data, source=provider, adjustment_mode=adj_mode)
                if df is not None and not df.empty:
                    # Enforce corporate action discontinuity filtering (e.g. Tata Motors demerger quarantine)
                    if res and res.corporate_action and res.corporate_action.discontinuity_window_start and res.corporate_action.discontinuity_window_end:
                        q_start = pd.Timestamp(res.corporate_action.discontinuity_window_start, tz="UTC")
                        q_end = pd.Timestamp(res.corporate_action.discontinuity_window_end + " 23:59:59", tz="UTC")
                        in_window = (df.index >= q_start) & (df.index <= q_end)
                        if in_window.any():
                            logger.info(
                                "demerger_quarantine_filtered",
                                symbol=symbol,
                                quarantined_bars=int(in_window.sum()),
                                start=str(q_start),
                                end=str(q_end),
                            )
                            df = df[~in_window]
                            if df.empty:
                                continue

                    return DataResult(df, DataStatus.SUCCESS, provider, adjustment_mode=adj_mode)
            except Exception as e:
                logger.warning("history_provider_failed", provider=provider, symbol=symbol, error=str(e))

        return DataResult(None, DataStatus.UNAVAILABLE_PROVIDER, chain[0] if chain else None, "No history available")

    async def get_ohlcv(self, symbol: str, period: str = '1y', interval: str = '1d') -> DataResult:
        """Alias for get_history to match adapter interface conventions."""
        return await self.get_history(symbol, period=period, interval=interval)

    async def get_company_info(self, symbol: str) -> DataResult:
        symbol = self._normalize_symbol(symbol)
        is_indian = symbol.endswith(('.NS', '.BO'))
        chain = self._get_chain(symbol, "company_info")
        for provider in chain:
            try:
                if provider == "finnhub":
                    data = await self._finnhub.get_company_info(symbol)
                elif provider == "twelvedata":
                    data = await self._twelve.get_company_info(symbol)
                elif provider == "upstox":
                    upstox = self._get_upstox()
                    data = await upstox.get_company_info(symbol) if upstox else None
                elif provider == "nse":
                    data = await self._nse.get_company_info(symbol)
                else:
                    data = None

                if data:
                    # Enrich Indian company info with market_cap from NSE if missing
                    if is_indian and (data.get("market_cap") is None or (data.get("metrics") or {}).get("market_cap") is None):
                        try:
                            nse_info = await self._nse.get_company_info(symbol)
                            if nse_info:
                                mcap = nse_info.get("market_cap") or (nse_info.get("metrics") or {}).get("market_cap")
                                if mcap:
                                    data["market_cap"] = mcap
                                    if "metrics" in data and isinstance(data["metrics"], dict):
                                        data["metrics"]["market_cap"] = mcap
                                pe = nse_info.get("pe_ratio") or (nse_info.get("metrics") or {}).get("pe_ratio")
                                if pe and ("metrics" in data and isinstance(data["metrics"], dict) and not data["metrics"].get("pe_ratio")):
                                    data["metrics"]["pe_ratio"] = pe
                        except Exception as enrich_err:
                            logger.warning("nse_company_enrichment_failed", symbol=symbol, error=str(enrich_err))

                        # Authoritative fallback from shares outstanding
                        if data.get("market_cap") is None or (data.get("metrics") or {}).get("market_cap") is None:
                            price = None
                            try:
                                q_res = await self.get_quote(symbol)
                                if q_res.available and q_res.data:
                                    price = q_res.data.get("price")
                            except Exception:
                                pass
                            calc_res = _calculate_fallback_market_cap(symbol, price)
                            if calc_res:
                                computed_mcap, audit_rec = calc_res
                                data["market_cap"] = computed_mcap
                                data["market_cap_source"] = "computed"
                                data["market_cap_as_of"] = audit_rec.as_of
                                data["market_cap_source_doc"] = audit_rec.source
                                if "metrics" in data and isinstance(data["metrics"], dict):
                                    data["metrics"]["market_cap"] = computed_mcap
                                    data["metrics"]["market_cap_source"] = "computed"
                                    data["metrics"]["market_cap_as_of"] = audit_rec.as_of
                                    data["metrics"]["market_cap_source_doc"] = audit_rec.source
                    return DataResult(data, DataStatus.SUCCESS, provider)
            except Exception as e:
                logger.warning("company_info_failed", provider=provider, symbol=symbol, error=str(e))

        return DataResult(None, DataStatus.UNAVAILABLE_PROVIDER, chain[0] if chain else None, "No company info available")

    async def get_fundamentals(self, symbol: str) -> DataResult:
        symbol = self._normalize_symbol(symbol)
        chain = self._get_chain(symbol, "fundamentals")
        for provider in chain:
            try:
                if provider == "finnhub":
                    data = await self._finnhub.get_fundamentals(symbol)
                elif provider == "fmp":
                    data = await self._fmp.get_ratios(symbol)
                elif provider == "twelvedata":
                    raw = await self._twelve.get_company_info(symbol)
                    data = raw.get('metrics', {}) if isinstance(raw, dict) else {}
                elif provider == "upstox":
                    upstox = self._get_upstox()
                    data = await upstox.get_fundamentals(symbol) if upstox else None
                elif provider == "nse":
                    raw = await self._nse.get_company_info(symbol)
                    data = raw.get('metrics', {}) if isinstance(raw, dict) else {}
                else:
                    data = None

                if data:
                    return DataResult(data, DataStatus.SUCCESS, provider)
            except Exception as e:
                logger.warning("fundamentals_failed", provider=provider, symbol=symbol, error=str(e))

        return DataResult(None, DataStatus.UNAVAILABLE_PROVIDER, chain[0] if chain else None, "No fundamentals available")

    async def get_news(self, symbol: str, count: int = 15) -> DataResult:
        symbol = self._normalize_symbol(symbol)
        chain = self._get_chain(symbol, "news")
        for provider in chain:
            try:
                if provider == "finnhub":
                    articles = await self._finnhub.get_news(symbol, count)
                    if articles:
                        return DataResult(articles, DataStatus.SUCCESS, provider)
                elif provider == "upstox":
                    upstox = self._get_upstox()
                    articles = await upstox.get_news(symbol, count) if upstox else None
                    if articles:
                        return DataResult(articles, DataStatus.SUCCESS, provider)
            except Exception as e:
                logger.warning("news_provider_failed", provider=provider, symbol=symbol, error=str(e))

        return DataResult([], DataStatus.UNSUPPORTED_CAPABILITY, chain[0] if chain else None, "News unsupported or empty")

    async def get_financial_statements(self, symbol: str) -> DataResult:
        symbol = self._normalize_symbol(symbol)
        chain = self._get_chain(symbol, "financials")
        for provider in chain:
            try:
                if provider == "fmp":
                    data = await self._fmp.get_financial_statements(symbol)
                    if data:
                        return DataResult(data, DataStatus.SUCCESS, provider)
                elif provider == "upstox":
                    upstox = self._get_upstox()
                    data = await upstox.get_financial_statements(symbol) if upstox else None
                    if data:
                        return DataResult(data, DataStatus.SUCCESS, provider)
            except Exception as e:
                logger.warning("financials_provider_failed", provider=provider, symbol=symbol, error=str(e))

        return DataResult(None, DataStatus.UNSUPPORTED_CAPABILITY, chain[0] if chain else None, "Financial statements unavailable")

    async def get_holders(self, symbol: str) -> DataResult:
        return DataResult(None, DataStatus.UNSUPPORTED_CAPABILITY, None, "Holders data unsupported")

    async def search(self, query: str) -> List[Dict[str, Any]]:
        """Search across providers. Upstox/NSE for Indian names, TwelveData for US."""
        results = []
        upstox = self._get_upstox()
        if upstox:
            try:
                upstox_results = await upstox.search(query)
                if upstox_results:
                    results.extend(upstox_results)
            except Exception as e:
                logger.warning("market_data_upstox_search_failed", error=str(e))
        if not results and self._nse:
            try:
                nse_results = await self._nse.search(query)
                if nse_results:
                    results.extend(nse_results)
            except Exception as e:
                logger.warning("market_data_nse_search_failed", error=str(e))
        if self._twelve:
            try:
                td_results = await self._twelve.search(query)
                if td_results:
                    results.extend(td_results)
            except Exception as e:
                logger.warning("market_data_twelvedata_search_failed", error=str(e))
        return results

    async def get_market_indices(self) -> List[Dict[str, Any]]:
        """Combine US indices (TwelveData) + Indian indices (Upstox/NSE)."""
        results = []
        if self._twelve:
            try:
                td_indices = await self._twelve.get_market_indices()
                if td_indices:
                    results.extend(td_indices)
            except Exception as e:
                logger.warning("market_data_twelve_indices_failed", error=str(e))

        indian_indices = []
        upstox = self._get_upstox()
        if upstox:
            try:
                for idx_sym, idx_name in [("^NSEI", "NIFTY 50"), ("^BSESN", "SENSEX")]:
                    q = await upstox.get_quote(idx_sym)
                    if q and q.get("price"):
                        p = round(float(q.get("price", 0)), 2)
                        indian_indices.append({
                            "symbol": idx_sym,
                            "name": idx_name,
                            "value": p,
                            "price": p,
                            "change": round(float(q.get("change", 0)), 2),
                            "change_percent": round(float(q.get("change_percent", 0)), 2),
                            "timestamp": q.get("timestamp"),
                        })
            except Exception as e:
                logger.warning("market_data_upstox_indices_failed", error=str(e))

        if not indian_indices and self._nse:
            try:
                nse_indices = await self._nse.get_market_indices()
                if nse_indices:
                    indian_indices.extend(nse_indices)
            except Exception as e:
                logger.warning("market_data_nse_indices_failed", error=str(e))

        results.extend(indian_indices)
        return results

    async def get_batch_quotes(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """Batch quotes — route Indian symbols to Upstox/NSE, US to TwelveData."""
        results = []
        normalized_symbols = [self._normalize_symbol(s) for s in symbols]
        indian_symbols = [s for s in normalized_symbols if is_indian_symbol(s)]
        us_symbols = [s for s in normalized_symbols if not is_indian_symbol(s)]

        if us_symbols and self._twelve:
            try:
                td_results = await self._twelve.get_batch_quotes(us_symbols)
                if td_results:
                    results.extend(td_results)
            except Exception as e:
                logger.warning("market_data_batch_us_failed", error=str(e))

        upstox = self._get_upstox()
        async def _fetch_indian(sym: str):
            quote = None
            if upstox:
                try:
                    quote = await upstox.get_quote(sym)
                except Exception:
                    quote = None
            if not quote and self._nse:
                try:
                    quote = await self._nse.get_quote(sym)
                except Exception:
                    quote = None
            # Enrich with NSE market_cap if missing (mirrors get_quote enrichment)
            if quote and quote.get("market_cap") is None and self._nse:
                try:
                    nse_quote = await self._nse.get_quote(sym)
                    if nse_quote and nse_quote.get("market_cap"):
                        quote["market_cap"] = nse_quote["market_cap"]
                    if nse_quote and not quote.get("pe_ratio") and nse_quote.get("pe_ratio"):
                        quote["pe_ratio"] = nse_quote["pe_ratio"]
                except Exception:
                    pass

            # Authoritative fallback from shares outstanding
            if quote and quote.get("market_cap") is None:
                computed = _calculate_fallback_market_cap(sym, quote.get("price"))
                if computed:
                    computed_mcap, audit_rec = computed
                    quote["market_cap"] = computed_mcap
                    quote["market_cap_source"] = "computed"
                    quote["market_cap_as_of"] = audit_rec.as_of
                    quote["market_cap_source_doc"] = audit_rec.source
            return quote

        if indian_symbols:
            indian_quotes = await asyncio.gather(
                *[_fetch_indian(s) for s in indian_symbols],
                return_exceptions=True,
            )
            for q in indian_quotes:
                if q and isinstance(q, dict):
                    results.append(q)

        return results

    def get_health(self) -> Dict[str, Any]:
        """Aggregate health statuses across configured adapters."""
        health = {}
        upstox = self._get_upstox()
        for name, adapter in [
            ("upstox", upstox),
            ("twelvedata", self._twelve),
            ("nse", self._nse),
            ("finnhub", self._finnhub),
            ("fmp", self._fmp),
        ]:
            if adapter and hasattr(adapter, "get_health"):
                try:
                    h = adapter.get_health()
                    health[name] = h.__dict__ if hasattr(h, "__dict__") else h
                except Exception:
                    health[name] = {"is_healthy": False}
        return health

    @property
    def is_healthy(self) -> bool:
        health = self.get_health()
        return any(
            v.get("is_healthy", False) if isinstance(v, dict) else getattr(v, "is_healthy", False)
            for v in health.values()
        ) if health else False

    def get_source_label(self, symbol: str, provider: Optional[str] = None) -> str:
        prov = provider or self._get_provider(symbol)
        labels = {
            'twelvedata': 'Twelve Data',
            'nse': 'NSE India',
            'finnhub': 'Finnhub',
            'fmp': 'Financial Modeling Prep',
            'upstox': 'Upstox',
        }
        return labels.get(prov, prov)

    def _get_provider(self, symbol: str) -> str:
        s = self._normalize_symbol(symbol)
        if is_indian_symbol(s):
            return 'upstox' if self._get_upstox() else 'nse'
        return 'twelvedata'


market_data = MarketDataProvider()
