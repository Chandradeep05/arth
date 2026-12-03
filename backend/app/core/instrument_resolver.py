"""
ARTH Canonical Instrument Resolution & Identity Engine (Milestone M2.5).

Single authoritative source of truth for:
- Canonical instrument identification across exchanges (NSE, BSE, NYSE, NASDAQ)
- Asset class classification (EQUITY, INDEX, CRYPTO, UNKNOWN)
- Currency derivation (INR / USD)
- Ambiguous ticker handling (e.g. HAL.NS vs HAL NYSE)
- Historical ticker rename and corporate-action transition history (e.g. TATAMOTORS -> TMPV / TMCV)
- Index alias unification (NIFTY -> ^NSEI, BANKNIFTY -> ^NSEBANK, SENSEX -> ^BSESN)
- Provider-specific identifier mappings and capability filtering
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple


class AssetClass(str, Enum):
    EQUITY = "EQUITY"
    INDEX = "INDEX"
    CRYPTO = "CRYPTO"
    ETF = "ETF"
    UNKNOWN = "UNKNOWN"


class Exchange(str, Enum):
    NSE = "NSE"
    BSE = "BSE"
    NYSE = "NYSE"
    NASDAQ = "NASDAQ"
    UNKNOWN = "UNKNOWN"


class Market(str, Enum):
    IN = "IN"
    US = "US"
    CRYPTO = "CRYPTO"
    UNKNOWN = "UNKNOWN"


class ListingStatus(str, Enum):
    ACTIVE = "ACTIVE"
    DELISTED = "DELISTED"
    SUSPENDED = "SUSPENDED"
    HISTORICAL_ALIAS = "HISTORICAL_ALIAS"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class CorporateActionMetadata:
    """Historical corporate action record for price continuity auditing."""
    transition_type: str
    effective_date: str
    prior_symbol: str
    canonical_symbol: str
    notes: str
    demerged_peer: Optional[str] = None
    discontinuity_window_start: Optional[str] = None
    discontinuity_window_end: Optional[str] = None


@dataclass(frozen=True)
class ResolvedInstrument:
    """Standardized representation of a financial instrument."""
    canonical_symbol: str
    raw_symbol: str
    exchange: Exchange
    market: Market
    asset_class: AssetClass
    currency: str          # "INR" or "USD"
    currency_symbol: str   # "₹" or "$"
    is_supported: bool
    is_index: bool
    is_ambiguous: bool
    ambiguity_note: Optional[str] = None
    listing_status: ListingStatus = ListingStatus.ACTIVE
    provider_tickers: Dict[str, str] = field(default_factory=dict)
    corporate_action: Optional[CorporateActionMetadata] = None


# ─────────────────────────────────────────────────────────────────────────────
# 1. Historical Corporate Action & Symbol Transition Registry
# ─────────────────────────────────────────────────────────────────────────────

# Historical ticker transition: Tata Motors Passenger Vehicles demerger (Oct 2025)
# Prior symbol: TATAMOTORS.NS -> Canonical: TMPV.NS, Demerged CV peer: TMCV.NS
TATA_MOTORS_TRANSITION = CorporateActionMetadata(
    transition_type="DEMERGER_RENAME",
    effective_date="2025-10-24",
    prior_symbol="TATAMOTORS.NS",
    canonical_symbol="TMPV.NS",
    demerged_peer="TMCV.NS",
    discontinuity_window_start="2025-09-01",
    discontinuity_window_end="2025-11-30",
    notes=(
        "Tata Motors demerged into Passenger Vehicles (TMPV.NS) and Commercial Vehicles (TMCV.NS) "
        "effective 24 Oct 2025. Historical prices prior to 2025-10-24 represent the combined entity "
        "and must NOT be stitched to TMPV without corporate-action adjustment factors."
    ),
)

SYMBOL_TRANSITIONS: Dict[str, CorporateActionMetadata] = {
    "TATAMOTORS": TATA_MOTORS_TRANSITION,
    "TATAMOTORS.NS": TATA_MOTORS_TRANSITION,
    "TMPV": TATA_MOTORS_TRANSITION,
    "TMPV.NS": TATA_MOTORS_TRANSITION,
}


# ─────────────────────────────────────────────────────────────────────────────
# 2. Canonical Index Aliases & Catalog
# ─────────────────────────────────────────────────────────────────────────────

# Canonical index definitions: alias -> canonical index symbol
INDEX_ALIASES: Dict[str, str] = {
    # Indian Indices
    "NIFTY": "^NSEI",
    "NIFTY50": "^NSEI",
    "NIFTY 50": "^NSEI",
    "^NSEI": "^NSEI",
    "BANKNIFTY": "^NSEBANK",
    "NIFTYBANK": "^NSEBANK",
    "^NSEBANK": "^NSEBANK",
    "SENSEX": "^BSESN",
    "BSE SENSEX": "^BSESN",
    "^BSESN": "^BSESN",
    "CNXIT": "^CNXIT",
    "NIFTYIT": "^CNXIT",
    "^CNXIT": "^CNXIT",
    "CNXAUTO": "^CNXAUTO",
    "^CNXAUTO": "^CNXAUTO",
    "CNXFMCG": "^CNXFMCG",
    "^CNXFMCG": "^CNXFMCG",
    # US Indices
    "SPX": "^GSPC",
    "S&P500": "^GSPC",
    "SP500": "^GSPC",
    "^GSPC": "^GSPC",
    "COMP": "^IXIC",
    "NASDAQ": "^IXIC",
    "^IXIC": "^IXIC",
    "DJIA": "^DJI",
    "DOW": "^DJI",
    "^DJI": "^DJI",
    "RUT": "^RUT",
    "RUSSELL2000": "^RUT",
    "^RUT": "^RUT",
    "VIX": "^VIX",
    "^VIX": "^VIX",
}

# Recognized Indian Indices
INDIAN_INDEX_SET: Set[str] = {
    "^NSEI", "^BSESN", "^NSEBANK", "^CNXIT", "^CNXAUTO", "^CNXFMCG",
}

# Recognized US Indices
US_INDEX_SET: Set[str] = {
    "^GSPC", "^IXIC", "^DJI", "^RUT", "^VIX",
}

# Provider capabilities for indices (Upstox supports Indian index keys; TwelveData free tier has restrictions)
INDEX_PROVIDER_SUPPORT: Dict[str, Dict[str, Any]] = {
    "^NSEI": {"supported": True, "provider": "upstox", "provider_key": "NSE_INDEX|Nifty 50", "proxy": None},
    "^NSEBANK": {"supported": True, "provider": "upstox", "provider_key": "NSE_INDEX|Nifty Bank", "proxy": None},
    "^BSESN": {"supported": True, "provider": "upstox", "provider_key": "BSE_INDEX|SENSEX", "proxy": None},
    "^CNXIT": {"supported": True, "provider": "upstox", "provider_key": "NSE_INDEX|Nifty IT", "proxy": None},
    "^CNXAUTO": {"supported": True, "provider": "upstox", "provider_key": "NSE_INDEX|Nifty Auto", "proxy": None},
    "^CNXFMCG": {"supported": True, "provider": "upstox", "provider_key": "NSE_INDEX|Nifty FMCG", "proxy": None},
    "^GSPC": {"supported": False, "provider": "twelvedata", "provider_key": None, "proxy": "SPY",
              "reason": "Direct index feeds for ^GSPC require TwelveData paid plan. Use proxy ETF SPY."},
    "^IXIC": {"supported": False, "provider": "twelvedata", "provider_key": None, "proxy": "QQQ",
              "reason": "Direct index feeds for ^IXIC require TwelveData paid plan. Use proxy ETF QQQ."},
    "^DJI": {"supported": False, "provider": "twelvedata", "provider_key": None, "proxy": "DIA",
             "reason": "Direct index feeds for ^DJI require TwelveData paid plan. Use proxy ETF DIA."},
    "^RUT": {"supported": False, "provider": "twelvedata", "provider_key": None, "proxy": "IWM",
             "reason": "Direct index feeds for ^RUT require TwelveData paid plan. Use proxy ETF IWM."},
    "^VIX": {"supported": False, "provider": "twelvedata", "provider_key": None, "proxy": "VXX",
             "reason": "Direct index feeds for ^VIX require TwelveData paid plan. Use proxy ETF VXX."},
}


# ─────────────────────────────────────────────────────────────────────────────
# 3. Known Ambiguous Tickers & Common Equities
# ─────────────────────────────────────────────────────────────────────────────

# Cross-market ticker collisions where bare symbol is ambiguous without exchange qualifier
AMBIGUOUS_TICKERS: Dict[str, str] = {
    "HAL": "Ambiguous ticker: symbol is ambiguous across exchanges: Hindustan Aeronautics (NSE: HAL.NS) vs Halliburton (NYSE: HAL). Please specify exchange suffix.",
}

# Major NSE Equities
COMMON_INDIAN_EQUITIES: Set[str] = {
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJAJFINSV", "BAJFINANCE", "BEL", "BHARTIARTL",
    "BPCL", "BRITANNIA", "CIPLA", "COALINDIA", "DIVISLAB",
    "DRREDDY", "EICHERMOT", "ETERNAL", "GRASIM", "HCLTECH",
    "HDFCBANK", "HDFCLIFE", "HEROMOTOCO", "HINDALCO", "HINDUNILVR",
    "ICICIBANK", "INDUSINDBK", "INFY", "ITC", "JIOFIN",
    "JSWSTEEL", "KOTAKBANK", "LT", "M&M", "MARUTI",
    "NESTLEIND", "NTPC", "ONGC", "PAYTM", "POWERGRID",
    "RELIANCE", "SBILIFE", "SBIN", "SHREECEM", "SHRIRAMFIN",
    "SUNPHARMA", "TATACONSUM", "TATAMOTORS", "TATASTEEL", "TCS",
    "TECHM", "TITAN", "TMPV", "TMCV", "TRENT",
    "ULTRACEMCO", "VBL", "VEDL", "WIPRO", "ZOMATO",
}

# Major US Equities
COMMON_US_EQUITIES: Set[str] = {
    "AAPL", "ABBV", "AMZN", "AVGO", "BAC", "BRK.A", "BRK.B",
    "COST", "CSCO", "CVX", "DIS", "GOOG", "GOOGL", "HD",
    "INTC", "JNJ", "JPM", "KO", "MA", "META", "MRK",
    "MSFT", "NFLX", "NVDA", "ORCL", "PEP", "PG", "QCOM",
    "TSLA", "UNH", "V", "WMT", "XOM",
}

# Major US ETFs
COMMON_US_ETFS: Set[str] = {
    "SPY", "QQQ", "DIA", "IWM", "VXX", "VOO", "IVV", "VTI",
}

# Crypto Assets
CRYPTO_SYMBOLS: Set[str] = {
    "BTC-USD", "ETH-USD", "SOL-USD", "BTC", "ETH", "SOL",
}


# ─────────────────────────────────────────────────────────────────────────────
# 4. Canonical Instrument Resolver Function
# ─────────────────────────────────────────────────────────────────────────────

def resolve_instrument(symbol: str) -> ResolvedInstrument:
    """
    Resolve an arbitrary user or provider symbol into its canonical instrument identity.

    Guarantees:
    - Never defaults unknown tickers to US.
    - Never assumes every leading '^' is a valid index.
    - Resolves historical ticker renames (e.g. TATAMOTORS -> TMPV.NS with metadata).
    - Unifies index aliases (e.g. NIFTY and ^NSEI resolve to ^NSEI).
    - Distinguishes provider-supported vs unsupported indices.
    - Flags ambiguous cross-market tickers (e.g. bare HAL).
    """
    if not symbol or not isinstance(symbol, str):
        return ResolvedInstrument(
            canonical_symbol="",
            raw_symbol=str(symbol or ""),
            exchange=Exchange.UNKNOWN,
            market=Market.UNKNOWN,
            asset_class=AssetClass.UNKNOWN,
            currency="USD",
            currency_symbol="$",
            is_supported=False,
            is_index=False,
            is_ambiguous=False,
        )

    clean = symbol.strip().upper()

    # ── Check Ambiguity ──
    if clean in AMBIGUOUS_TICKERS:
        note = AMBIGUOUS_TICKERS[clean]
        return ResolvedInstrument(
            canonical_symbol=clean,
            raw_symbol=symbol,
            exchange=Exchange.UNKNOWN,
            market=Market.UNKNOWN,
            asset_class=AssetClass.EQUITY,
            currency="USD",
            currency_symbol="$",
            is_supported=False,
            is_index=False,
            is_ambiguous=True,
            ambiguity_note=note,
        )

    # ── Check Indices (Carets and Aliases) ──
    if clean in INDEX_ALIASES:
        canonical_idx = INDEX_ALIASES[clean]
        is_in = canonical_idx in INDIAN_INDEX_SET
        market = Market.IN if is_in else Market.US
        exchange = Exchange.NSE if is_in else (Exchange.NYSE if canonical_idx in ("^GSPC", "^DJI") else Exchange.NASDAQ)
        currency = "INR" if is_in else "USD"
        curr_sym = "\u20b9" if is_in else "$"

        support_meta = INDEX_PROVIDER_SUPPORT.get(canonical_idx, {"supported": False, "provider": "unknown"})
        is_supp = support_meta.get("supported", False)
        provider_key = support_meta.get("provider_key")
        prov_dict = {support_meta.get("provider", "unknown"): provider_key} if provider_key else {}

        return ResolvedInstrument(
            canonical_symbol=canonical_idx,
            raw_symbol=symbol,
            exchange=exchange,
            market=market,
            asset_class=AssetClass.INDEX,
            currency=currency,
            currency_symbol=curr_sym,
            is_supported=is_supp,
            is_index=True,
            is_ambiguous=False,
            provider_tickers=prov_dict,
        )

    # ── Unknown caret ticker (not a recognized index) ──
    if clean.startswith("^"):
        return ResolvedInstrument(
            canonical_symbol=clean,
            raw_symbol=symbol,
            exchange=Exchange.UNKNOWN,
            market=Market.UNKNOWN,
            asset_class=AssetClass.UNKNOWN,
            currency="USD",
            currency_symbol="$",
            is_supported=False,
            is_index=True,
            is_ambiguous=False,
            ambiguity_note=f"Unrecognized or unsupported index ticker '{clean}'.",
        )

    # ── Check Crypto ──
    if clean in CRYPTO_SYMBOLS:
        canon_crypto = clean if "-" in clean else f"{clean}-USD"
        return ResolvedInstrument(
            canonical_symbol=canon_crypto,
            raw_symbol=symbol,
            exchange=Exchange.UNKNOWN,
            market=Market.CRYPTO,
            asset_class=AssetClass.CRYPTO,
            currency="USD",
            currency_symbol="$",
            is_supported=True,
            is_index=False,
            is_ambiguous=False,
        )

    # ── Check Corporate Action / Transition Aliases ──
    corp_action = None
    if clean in SYMBOL_TRANSITIONS:
        corp_action = SYMBOL_TRANSITIONS[clean]
        # Map to canonical target
        target_sym = corp_action.canonical_symbol
        return ResolvedInstrument(
            canonical_symbol=target_sym,
            raw_symbol=symbol,
            exchange=Exchange.NSE,
            market=Market.IN,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            currency_symbol="\u20b9",
            is_supported=True,
            is_index=False,
            is_ambiguous=False,
            listing_status=ListingStatus.HISTORICAL_ALIAS if clean != target_sym else ListingStatus.ACTIVE,
            corporate_action=corp_action,
        )

    # ── Explicit Indian Exchange Suffix (.NS, .BO) ──
    if clean.endswith(".NS"):
        return ResolvedInstrument(
            canonical_symbol=clean,
            raw_symbol=symbol,
            exchange=Exchange.NSE,
            market=Market.IN,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            currency_symbol="\u20b9",
            is_supported=True,
            is_index=False,
            is_ambiguous=False,
        )

    if clean.endswith(".BO"):
        return ResolvedInstrument(
            canonical_symbol=clean,
            raw_symbol=symbol,
            exchange=Exchange.BSE,
            market=Market.IN,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            currency_symbol="\u20b9",
            is_supported=True,
            is_index=False,
            is_ambiguous=False,
        )

    # ── Bare Indian Equities from Known Universe ──
    if clean in COMMON_INDIAN_EQUITIES:
        return ResolvedInstrument(
            canonical_symbol=f"{clean}.NS",
            raw_symbol=symbol,
            exchange=Exchange.NSE,
            market=Market.IN,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            currency_symbol="\u20b9",
            is_supported=True,
            is_index=False,
            is_ambiguous=False,
        )

    # ── Known US Equities ──
    if clean in COMMON_US_EQUITIES:
        # Determine likely exchange
        nasdaq_known = {"AAPL", "MSFT", "GOOG", "GOOGL", "AMZN", "META", "NVDA", "TSLA", "PEP", "COST", "CSCO", "AVGO", "INTC", "QCOM", "NFLX"}
        ex = Exchange.NASDAQ if clean in nasdaq_known else Exchange.NYSE
        return ResolvedInstrument(
            canonical_symbol=clean,
            raw_symbol=symbol,
            exchange=ex,
            market=Market.US,
            asset_class=AssetClass.EQUITY,
            currency="USD",
            currency_symbol="$",
            is_supported=True,
            is_index=False,
            is_ambiguous=False,
            listing_status=ListingStatus.ACTIVE,
        )

    # ── Known US ETFs ──
    if clean in COMMON_US_ETFS:
        nasdaq_etfs = {"QQQ"}
        ex = Exchange.NASDAQ if clean in nasdaq_etfs else Exchange.NYSE
        return ResolvedInstrument(
            canonical_symbol=clean,
            raw_symbol=symbol,
            exchange=ex,
            market=Market.US,
            asset_class=AssetClass.ETF,
            currency="USD",
            currency_symbol="$",
            is_supported=True,
            is_index=False,
            is_ambiguous=False,
            listing_status=ListingStatus.ACTIVE,
        )

    # ── Syntactically Valid but Unverified Ticker Pattern ──
    # Single-token alphanumeric with dot/hyphen (e.g. BRK.B, BF.B)
    # Distinct from verified instruments: exchange and support are UNKNOWN until verified.
    import re
    if re.match(r"^[A-Z]{1,5}(\.[A-Z]{1,2})?$", clean):
        return ResolvedInstrument(
            canonical_symbol=clean,
            raw_symbol=symbol,
            exchange=Exchange.UNKNOWN,
            market=Market.UNKNOWN,
            asset_class=AssetClass.EQUITY,
            currency="USD",
            currency_symbol="$",
            is_supported=False,
            is_index=False,
            is_ambiguous=False,
            listing_status=ListingStatus.UNKNOWN,
            ambiguity_note=f"Unverified ticker symbol '{clean}'. Not found in verified instrument master.",
        )

    # ── Unsupported / Unknown Instrument ──
    return ResolvedInstrument(
        canonical_symbol=clean,
        raw_symbol=symbol,
        exchange=Exchange.UNKNOWN,
        market=Market.UNKNOWN,
        asset_class=AssetClass.UNKNOWN,
        currency="USD",
        currency_symbol="$",
        is_supported=False,
        is_index=False,
        is_ambiguous=False,
        listing_status=ListingStatus.UNKNOWN,
        ambiguity_note=f"Unknown or unsupported instrument identifier '{clean}'.",
    )


# ─────────────────────────────────────────────────────────────────────────────
# Corporate-Action Continuity, Discontinuity Detection & Quarantine
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DiscontinuityEvent:
    """Detected step discontinuity or corporate-action boundary inside an OHLCV series."""

    timestamp: str
    prev_timestamp: str
    prev_close: float
    close: float
    pct_change: float
    log_return: float
    classification: str
    corporate_action_type: Optional[str] = None
    action_required: str = "quarantine_and_reset_rolling"
    notes: str = ""


def get_corporate_actions(symbol: str) -> List[CorporateActionMetadata]:
    """Return known historical corporate actions affecting ``symbol`` or its aliases."""
    if not symbol or not isinstance(symbol, str):
        return []
    clean = symbol.strip().upper()
    seen: Dict[tuple[str, str, str], CorporateActionMetadata] = {}

    def _add(meta: Optional[CorporateActionMetadata]) -> None:
        if meta is None:
            return
        key = (meta.transition_type, meta.effective_date, meta.canonical_symbol)
        seen[key] = meta

    _add(SYMBOL_TRANSITIONS.get(clean))
    if not clean.endswith((".NS", ".BO")):
        _add(SYMBOL_TRANSITIONS.get(f"{clean}.NS"))

    for meta in SYMBOL_TRANSITIONS.values():
        if clean in {
            meta.prior_symbol.upper(),
            meta.canonical_symbol.upper(),
            (meta.demerged_peer or "").upper(),
            meta.prior_symbol.split(".")[0].upper(),
            meta.canonical_symbol.split(".")[0].upper(),
            ((meta.demerged_peer or "").split(".")[0]).upper(),
        }:
            _add(meta)

    resolved = resolve_instrument(symbol)
    if resolved.corporate_action is not None:
        _add(resolved.corporate_action)

    return list(seen.values())


def _action_window_bounds(
    ca: CorporateActionMetadata,
    *,
    default_pad_days: int = 1,
) -> tuple[Any, Any, Any]:
    """Return UTC (effective_ts, window_start_inclusive, window_end_exclusive) for a corporate action."""
    import pandas as pd

    eff = pd.Timestamp(ca.effective_date, tz="UTC")
    w_start = (
        pd.Timestamp(ca.discontinuity_window_start, tz="UTC")
        if ca.discontinuity_window_start
        else eff - pd.Timedelta(days=default_pad_days)
    )
    w_end_date = (
        pd.Timestamp(ca.discontinuity_window_end, tz="UTC")
        if ca.discontinuity_window_end
        else eff + pd.Timedelta(days=default_pad_days)
    )
    return eff, w_start, w_end_date + pd.Timedelta(days=1)


def detect_unexplained_price_discontinuities(
    df: Any,
    symbol: Optional[str] = None,
    *,
    adjustment_mode: Optional[str] = None,
    log_return_threshold: float = 0.35,
) -> List[DiscontinuityEvent]:
    """Detect step discontinuities without silently labeling unadjusted jumps as splits.

    Handles:
    - Large discontinuities (>= ``log_return_threshold``, default 0.35), including
      persistent unadjusted demergers/spinoffs inside ``SPLIT_ADJUSTED`` series.
    - Moderate corporate-action-sized jumps (``0.15 <= |log_ret| < log_return_threshold``,
      e.g. 1:4 or 1:5 bonus issues) ONLY when multi-bar pre/post median regime persistence,
      overnight gap dominance, and local stability distinguish them from ordinary
      volatile market fluctuations.
    """
    import math
    import pandas as pd

    if df is None or not isinstance(df, pd.DataFrame) or len(df) < 2 or "Close" not in df.columns:
        return []

    adj = adjustment_mode
    if adj is None and isinstance(getattr(df, "attrs", None), dict):
        adj = df.attrs.get("adjustment_mode")
    adj_str = str(adj.value if hasattr(adj, "value") else (adj or "UNVERIFIED")).upper()

    actions = get_corporate_actions(symbol) if symbol else []
    events: List[DiscontinuityEvent] = []
    closes = pd.to_numeric(df["Close"], errors="coerce")
    opens = pd.to_numeric(df["Open"], errors="coerce") if "Open" in df.columns else None
    idx = df.index
    n_rows = len(df)
    moderate_min_log = min(0.15, log_return_threshold)
    series_abs_moves = [
        abs(math.log(float(closes.iloc[k]) / float(closes.iloc[k - 1])))
        for k in range(1, n_rows)
        if float(closes.iloc[k]) > 0
        and float(closes.iloc[k - 1]) > 0
        and not math.isnan(float(closes.iloc[k]))
        and not math.isnan(float(closes.iloc[k - 1]))
    ]
    series_median_move = float(pd.Series(series_abs_moves).median()) if series_abs_moves else 0.0

    for i in range(1, n_rows):
        c_prev = float(closes.iloc[i - 1])
        c_curr = float(closes.iloc[i])
        if c_prev <= 0 or c_curr <= 0 or math.isnan(c_prev) or math.isnan(c_curr):
            continue
        log_ret = math.log(c_curr / c_prev)
        abs_lr = abs(log_ret)
        if abs_lr < moderate_min_log:
            continue

        ts_prev = pd.Timestamp(idx[i - 1])
        ts_curr = pd.Timestamp(idx[i])
        pct_chg = (c_curr / c_prev) - 1.0

        matched_ca: Optional[CorporateActionMetadata] = None
        for ca in actions:
            eff, win_start, win_end_excl = _action_window_bounds(ca, default_pad_days=35)
            t_p = ts_prev.tz_localize("UTC") if ts_prev.tzinfo is None else ts_prev.tz_convert("UTC")
            t_c = ts_curr.tz_localize("UTC") if ts_curr.tzinfo is None else ts_curr.tz_convert("UTC")
            if (t_p <= eff <= t_c) or (win_start <= t_c < win_end_excl) or (win_start <= t_p < win_end_excl):
                matched_ca = ca
                break

        # Evaluate neighborhood persistence & local baseline volatility
        pre_slice = closes.iloc[max(0, i - 5) : i].dropna()
        post_slice = closes.iloc[i : min(n_rows, i + 5)].dropna()
        pre_med = float(pre_slice.median()) if not pre_slice.empty else c_prev
        post_med = float(post_slice.median()) if not post_slice.empty else c_curr
        regime_log_shift = math.log(post_med / pre_med) if (pre_med > 0 and post_med > 0) else 0.0
        same_dir = (log_ret * regime_log_shift) > 0
        persistent_regime_shift = (
            len(pre_slice) >= 3
            and len(post_slice) >= 3
            and same_dir
            and abs(regime_log_shift) >= max(0.14, 0.70 * abs_lr)
        )
        # Short-tail persistence when near the end of a series (2+ post bars holding step)
        tail_persistent_shift = (
            len(pre_slice) >= 3
            and len(post_slice) == 2
            and same_dir
            and abs(regime_log_shift) >= max(0.14, 0.75 * abs_lr)
        )

        # Baseline step noise around bar i to separate structural steps from volatile churn
        base_window = closes.iloc[max(0, i - 15) : i].dropna()
        base_moves = [
            abs(math.log(float(base_window.iloc[k]) / float(base_window.iloc[k - 1])))
            for k in range(1, len(base_window))
            if float(base_window.iloc[k]) > 0 and float(base_window.iloc[k - 1]) > 0
        ]
        pre_median_move = float(pd.Series(base_moves).median()) if base_moves else 0.0
        post_window = closes.iloc[i : min(n_rows, i + 6)].dropna()
        post_moves = [
            abs(math.log(float(post_window.iloc[k]) / float(post_window.iloc[k - 1])))
            for k in range(1, len(post_window))
            if float(post_window.iloc[k]) > 0 and float(post_window.iloc[k - 1]) > 0
        ]
        post_median_move = float(pd.Series(post_moves).median()) if post_moves else 0.0

        overnight_gap_ok = True
        if opens is not None:
            o_curr = float(opens.iloc[i])
            if o_curr > 0 and not math.isnan(o_curr):
                gap_log = math.log(o_curr / c_prev)
                overnight_gap_ok = (gap_log * log_ret > 0) and (abs(gap_log) >= 0.50 * abs_lr)

        if matched_ca is not None:
            events.append(
                DiscontinuityEvent(
                    timestamp=str(ts_curr),
                    prev_timestamp=str(ts_prev),
                    prev_close=c_prev,
                    close=c_curr,
                    pct_change=round(pct_chg, 6),
                    log_return=round(log_ret, 6),
                    classification="known_corporate_action_discontinuity",
                    corporate_action_type=matched_ca.transition_type,
                    action_required="quarantine_and_reset_rolling",
                    notes=matched_ca.notes,
                )
            )
        elif abs_lr >= log_return_threshold:
            if adj_str in ("SPLIT_ADJUSTED", "DIVIDEND_SPLIT_ADJUSTED"):
                # Require structural isolation (non-chaotic baseline volatility <= 15% median move
                # and isolated step relative to surrounding bars) before splitting an adjusted feed.
                structurally_isolated = (
                    series_median_move <= 0.15
                    and pre_median_move <= 0.15
                    and (pre_median_move <= 0.0 or abs_lr >= 2.5 * pre_median_move)
                    and (len(post_slice) < 2 or post_median_move <= 0.45 * abs_lr)
                )
                is_structural_demerger = structurally_isolated and (
                    persistent_regime_shift
                    or tail_persistent_shift
                    or (len(post_slice) == 1 and abs_lr >= 0.50)
                )
                if is_structural_demerger:
                    events.append(
                        DiscontinuityEvent(
                            timestamp=str(ts_curr),
                            prev_timestamp=str(ts_prev),
                            prev_close=c_prev,
                            close=c_curr,
                            pct_change=round(pct_chg, 6),
                            log_return=round(log_ret, 6),
                            classification="unadjusted_corporate_action_in_adjusted_series",
                            corporate_action_type=None,
                            action_required="quarantine_and_reset_rolling",
                            notes=(
                                f"Persistent structural step discontinuity ({pct_chg * 100:.1f}%) in {adj_str} series "
                                "(likely unadjusted demerger/spinoff/capital event); splitting rolling segments."
                            ),
                        )
                    )
                else:
                    events.append(
                        DiscontinuityEvent(
                            timestamp=str(ts_curr),
                            prev_timestamp=str(ts_prev),
                            prev_close=c_prev,
                            close=c_curr,
                            pct_change=round(pct_chg, 6),
                            log_return=round(log_ret, 6),
                            classification="large_move_in_adjusted_series",
                            corporate_action_type=None,
                            action_required="review_anomaly",
                            notes=(
                                f"Large single-bar price move ({pct_chg * 100:.1f}%) in {adj_str} series; "
                                "not presumed to be an exchange split."
                            ),
                        )
                    )
            else:
                events.append(
                    DiscontinuityEvent(
                        timestamp=str(ts_curr),
                        prev_timestamp=str(ts_prev),
                        prev_close=c_prev,
                        close=c_curr,
                        pct_change=round(pct_chg, 6),
                        log_return=round(log_ret, 6),
                        classification="unverified_price_discontinuity",
                        corporate_action_type=None,
                        action_required="quarantine_and_reset_rolling",
                        notes=(
                            f"Unexplained step discontinuity ({pct_chg * 100:.1f}%) with adjustment_mode={adj_str}; "
                            "refusing to assume split ratio or stitch rolling windows across break."
                        ),
                    )
                )
        else:
            # Moderate discontinuity zone (15%..30%): catch bonus/rights step discontinuities
            # without tripping normal volatile swings or mean-reverting shocks.
            isolated_step = (
                series_median_move <= 0.12
                and pre_median_move <= 0.12
                and overnight_gap_ok
                and abs_lr >= max(moderate_min_log, 3.5 * pre_median_move)
                and post_median_move <= 0.45 * abs_lr
            )
            if (persistent_regime_shift or tail_persistent_shift) and isolated_step:
                events.append(
                    DiscontinuityEvent(
                        timestamp=str(ts_curr),
                        prev_timestamp=str(ts_prev),
                        prev_close=c_prev,
                        close=c_curr,
                        pct_change=round(pct_chg, 6),
                        log_return=round(log_ret, 6),
                        classification="suspected_corporate_action_discontinuity",
                        corporate_action_type=None,
                        action_required="quarantine_and_reset_rolling",
                        notes=(
                            f"Sustained isolated overnight step discontinuity ({pct_chg * 100:.1f}%, "
                            f"regime_shift={(math.exp(regime_log_shift) - 1.0) * 100:.1f}%) consistent with "
                            f"unadjusted bonus/rights/capital adjustment (adjustment_mode={adj_str})."
                        ),
                    )
                )

    return events


def quarantine_corporate_action_bars(
    df: Any,
    symbol: str,
) -> tuple[Any, List[Dict[str, Any]]]:
    """Filter OHLCV bars falling inside known corporate-action discontinuity windows."""
    import pandas as pd

    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return df, []

    actions = get_corporate_actions(symbol)
    if not actions:
        return df, []

    out = df.copy()
    records: List[Dict[str, Any]] = []
    idx = pd.DatetimeIndex(out.index)
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    else:
        idx = idx.tz_convert("UTC")

    for ca in actions:
        eff, q_start, q_end_excl = _action_window_bounds(ca, default_pad_days=1)
        in_window = (idx >= q_start) & (idx < q_end_excl)
        dropped = int(in_window.sum())
        has_pre = bool((idx < q_start).any())
        has_post = bool((idx >= q_end_excl).any())
        boundary_crossed = bool((idx < eff).any() and (idx >= eff).any()) or (has_pre and has_post)
        if dropped > 0 or boundary_crossed:
            records.append(
                {
                    "transition_type": ca.transition_type,
                    "effective_date": ca.effective_date,
                    "window_start": str(q_start),
                    "window_end": str(q_end_excl - pd.Timedelta(microseconds=1)),
                    "quarantined_bars": dropped,
                    "boundary_crossed": boundary_crossed,
                }
            )
        if dropped > 0:
            out = out.loc[~in_window].copy()
            idx = pd.DatetimeIndex(out.index)
            if idx.tz is None:
                idx = idx.tz_localize("UTC")
            else:
                idx = idx.tz_convert("UTC")

    attrs = dict(df.attrs) if isinstance(getattr(df, "attrs", None), dict) else {}
    if records:
        attrs["quarantined_windows"] = records
    out.attrs = attrs
    return out, records


def segment_ohlcv_by_continuity(
    df: Any,
    symbol: Optional[str] = None,
    *,
    adjustment_mode: Optional[str] = None,
    log_return_threshold: float = 0.35,
) -> List[Any]:
    """Split OHLCV DataFrame into contiguous price regimes across action/discontinuity breaks.

    Prevents rolling indicators (RSI, MACD, Bollinger Bands), single-day gaps, and
    forward return targets from bridging across demerger quarantines, boundary
    effective dates, or unexplained step discontinuities.
    """
    import pandas as pd

    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return []
    if len(df) == 1:
        return [df.copy()]

    actions = get_corporate_actions(symbol) if symbol else []
    adj_attr = adjustment_mode
    if adj_attr is None and isinstance(getattr(df, "attrs", None), dict):
        adj_attr = df.attrs.get("adjustment_mode")
    events = detect_unexplained_price_discontinuities(
        df,
        symbol=symbol,
        adjustment_mode=adj_attr,
        log_return_threshold=log_return_threshold,
    )
    break_timestamps = {
        ev.timestamp
        for ev in events
        if ev.action_required == "quarantine_and_reset_rolling"
    }

    idx = pd.DatetimeIndex(df.index)
    utc_idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")

    split_positions: List[int] = [0]
    for i in range(1, len(df)):
        t_prev = utc_idx[i - 1]
        t_curr = utc_idx[i]
        should_split = str(pd.Timestamp(df.index[i])) in break_timestamps

        if not should_split and actions:
            for ca in actions:
                eff, w_s, w_e_excl = _action_window_bounds(ca, default_pad_days=1)
                if t_prev < eff <= t_curr:
                    should_split = True
                    break
                if t_prev < w_s and t_curr >= w_e_excl:
                    should_split = True
                    break
                # Split immediately when transitioning into or out of a raw unquarantined action window
                prev_in = w_s <= t_prev < w_e_excl
                curr_in = w_s <= t_curr < w_e_excl
                if prev_in != curr_in:
                    should_split = True
                    break

        if should_split:
            split_positions.append(i)

    split_positions.append(len(df))
    attrs = dict(df.attrs) if isinstance(getattr(df, "attrs", None), dict) else {}
    segments: List[pd.DataFrame] = []
    for start, end in zip(split_positions[:-1], split_positions[1:]):
        if end > start:
            seg = df.iloc[start:end].copy()
            seg_attrs = dict(attrs)
            seg_attrs["continuity_segment_index"] = len(segments)
            seg.attrs = seg_attrs
            segments.append(seg)
    return segments
