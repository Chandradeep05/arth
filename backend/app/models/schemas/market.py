"""
Pydantic schemas for market data API requests and responses.

These define the exact shape of data sent to and from the API.
All responses include freshness metadata for the frontend to display
staleness indicators.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, model_validator


# ── Response Metadata ──

class FreshnessMetadata(BaseModel):
    """Attached to every data response — drives the DataFreshness UI component."""
    source: str = Field(description="Data source name")
    timestamp: Optional[datetime] = Field(default=None, description="When this quote occurred")
    is_stale: bool = Field(default=False, description="True if data exceeds freshness threshold")
    delay_label: str = Field(default="~15s delayed", description="Human-readable delay description")
    cache_hit: bool = Field(default=False, description="Whether this was served from cache")
    market_state: Optional[str] = Field(default=None, description="Market session state ('open', 'closed')")


class APIResponse(BaseModel):
    """Standard API response wrapper."""
    success: bool = True
    data: dict | list | None = None
    freshness: FreshnessMetadata | None = None
    trace_id: str | None = None


# ── Stock Quote ──

class StockQuote(BaseModel):
    """Current stock price and basic info."""
    symbol: str
    name: str
    price: float
    change: float
    change_percent: float
    volume: int
    high: Optional[float] = None
    low: Optional[float] = None
    open: Optional[float] = None
    previous_close: Optional[float] = None
    market_cap: Optional[float] = None
    market_cap_source: Optional[str] = None
    market_cap_as_of: Optional[str] = None
    market_cap_source_doc: Optional[str] = None
    pe_ratio: Optional[float] = None
    timestamp: Optional[datetime] = None
    exchange: str
    market: str  # "india" or "us"
    currency: str = "INR"


class StockQuoteResponse(BaseModel):
    """Stock quote API response."""
    success: bool = True
    data: StockQuote
    freshness: FreshnessMetadata
    trace_id: str | None = None


# ── OHLCV Data ──

class OHLCVBar(BaseModel):
    """Single OHLCV candlestick bar."""
    date: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    adj_close: Optional[float] = None


class OHLCVResponse(BaseModel):
    """Historical OHLCV data response."""
    success: bool = True
    symbol: str
    timeframe: str = "1d"
    adjustment_mode: Optional[str] = None
    data: List[OHLCVBar]
    diagnostics: Optional[Dict[str, Any]] = None
    freshness: FreshnessMetadata
    trace_id: str | None = None


# ── Technical Indicators ──

class MACDData(BaseModel):
    value: float
    signal: float
    histogram: float


class BollingerBands(BaseModel):
    upper: float
    middle: float
    lower: float


class TechnicalIndicators(BaseModel):
    """Computed technical indicators for a symbol."""
    symbol: str
    timestamp: datetime
    rsi_14: Optional[float] = None
    macd: Optional[MACDData] = None
    bollinger_bands: Optional[BollingerBands] = None
    vwap: Optional[float] = None
    sma_20: Optional[float] = None
    sma_50: Optional[float] = None

    # Interpretive signals
    rsi_signal: Optional[str] = None  # "oversold", "neutral", "overbought"
    macd_signal_type: Optional[str] = None  # "bullish_crossover", "bearish_crossover", "neutral"
    bb_position: Optional[str] = None  # "above_upper", "middle", "below_lower"


class TechnicalIndicatorsResponse(BaseModel):
    success: bool = True
    data: TechnicalIndicators
    freshness: FreshnessMetadata
    trace_id: str | None = None


# ── Market Index ──

class MarketIndex(BaseModel):
    """Major market index data."""
    symbol: str
    name: str
    value: float
    change: float = 0.0
    change_percent: float = 0.0
    timestamp: datetime
    price: Optional[float] = None

    @model_validator(mode="before")
    @classmethod
    def populate_value(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "value" not in data or data["value"] is None:
                data["value"] = data.get("price", 0.0)
            if "change" not in data or data["change"] is None:
                data["change"] = 0.0
            if "change_percent" not in data or data["change_percent"] is None:
                data["change_percent"] = 0.0
        return data


class MarketOverviewResponse(BaseModel):
    """Market overview with major indices."""
    success: bool = True
    indices: List[MarketIndex]
    freshness: FreshnessMetadata
    trace_id: str | None = None


# ── Sector Performance ──

class SectorPerformance(BaseModel):
    """Sector-level performance data."""
    sector: str
    change_percent: float
    top_gainer: Optional[str] = None
    top_loser: Optional[str] = None
    volume: Optional[int] = None


# ── Search ──

class SearchResult(BaseModel):
    """Stock search result."""
    symbol: str
    name: str
    exchange: str
    market: str
    sector: Optional[str] = None


class SearchResponse(BaseModel):
    success: bool = True
    query: str
    results: List[SearchResult]
    trace_id: str | None = None


# ── Top Movers ──

class StockMover(BaseModel):
    """Stock in top gainers/losers list."""
    symbol: str
    name: str
    price: float
    change: float
    change_percent: float
    volume: int


class TopMoversResponse(BaseModel):
    success: bool = True
    gainers: List[StockMover]
    losers: List[StockMover]
    freshness: FreshnessMetadata
    trace_id: str | None = None
