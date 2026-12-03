"""
AI Research Engine (Module 02 — Phase 1 Basic).

Generates company research reports using:
1. Market data fundamentals (via MarketDataProvider)
2. Technical indicators (computed)
3. Groq LLM (for analysis generation)

All numerical data is fetched from market data providers FIRST, then injected
into the LLM prompt. The LLM never generates numbers from memory.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, Optional

from app.config import Settings, get_settings
from app.core.logging import get_logger
from app.data.market_data_provider import market_data
from app.data.cache import CacheManager
from app.engines.market.indicators import compute_indicators
from app.engines.research.prompts import (
    RESEARCH_SYSTEM_PROMPT,
    DEEP_RESEARCH_SYSTEM_PROMPT,
    build_quick_summary_prompt,
    build_research_prompt,
    build_deep_research_prompt,
)
from app.llm.base import LLMConfig, LLMMessage
from app.llm.groq_client import GroqClient

logger = get_logger(__name__)


class ResearchEngine:
    """AI-powered company research engine."""

    def __init__(self, settings: Settings | None = None):
        self._settings = settings or get_settings()
        self._data = market_data
        self._llm: GroqClient | None = None

        # Initialize LLM client
        api_key = self._settings.groq_api_key or ""
        if api_key and not api_key.startswith("your_"):
            try:
                fallbacks = [m.strip() for m in self._settings.groq_fallback_models.split(",") if m.strip()]
                self._llm = GroqClient(
                    api_key=api_key,
                    default_model=self._settings.groq_model_research,
                    fallback_models=fallbacks,
                )
            except Exception as e:
                logger.warning("groq_client_init_failed", error=str(e))

    @staticmethod
    def _extract_indicators_with_metadata(history_result: Any) -> tuple[Any, Optional[str]]:
        """Validate single-mode OHLCV adjustment provenance and compute technical indicators."""
        if not history_result or not history_result.available or history_result.data is None:
            return None, None
        from app.data.market_data_provider import (
            AdjustmentMode,
            ensure_consistent_adjustment_mode,
            sync_adjustment_mode_attr,
        )

        ohlcv_data = history_result.data
        raw_adj = getattr(history_result, "adjustment_mode", None)
        adj_mode: Optional[str] = raw_adj if isinstance(raw_adj, str) else None

        if hasattr(ohlcv_data, "to_dict"):
            ohlcv_data = sync_adjustment_mode_attr(ohlcv_data, adj_mode or AdjustmentMode.UNVERIFIED.value)
            if not ohlcv_data.empty:
                adj_mode = ensure_consistent_adjustment_mode([ohlcv_data], allow_unverified=True).value
            else:
                adj_mode = adj_mode or AdjustmentMode.UNVERIFIED.value
            ohlcv_df = ohlcv_data.rename(columns=str.lower).reset_index()
            bars = ohlcv_df.rename(columns={"datetime": "date"}).to_dict("records")
        elif isinstance(ohlcv_data, dict):
            bars = ohlcv_data.get("bars", ohlcv_data)
        else:
            bars = ohlcv_data

        indicators = compute_indicators(bars) if (bars and isinstance(bars, list)) else None
        return indicators, adj_mode

    async def generate_report(
        self,
        symbol: str,
        depth: str = "standard",
        cache: CacheManager | None = None,
    ) -> Dict[str, Any]:
        """Generate a complete research report (non-streaming)."""
        if not self._llm:
            return {
                "error": True,
                "message": "LLM not configured. Set GROQ_API_KEY in environment.",
            }

        # Step 1: Fetch real market data
        info_result = await self._data.get_company_info(symbol)
        company_info = info_result.data if info_result.available else None
        if not company_info:
            return {
                "error": True,
                "message": f"Could not fetch data for {symbol}",
            }

        metrics = company_info.get("metrics", {})

        # Step 2: Compute technical indicators
        history_result = await self._data.get_history(symbol, period="3mo", interval="1d")
        indicators, ohlcv_adj_mode = self._extract_indicators_with_metadata(history_result)

        # Step 3: Build prompt with real data
        if depth == "quick":
            user_prompt = build_quick_summary_prompt(symbol, company_info, metrics)
        else:
            user_prompt = build_research_prompt(symbol, company_info, metrics, indicators)

        # Step 4: Generate analysis via LLM
        messages = [
            LLMMessage(role="system", content=RESEARCH_SYSTEM_PROMPT),
            LLMMessage(role="user", content=user_prompt),
        ]

        max_tokens = min(self._settings.groq_max_tokens, 1024 if depth == "quick" else self._settings.groq_max_tokens)
        config = LLMConfig(
            max_tokens=max_tokens,
            temperature=0.3,
        )

        response = await self._llm.generate(messages, config)

        # Step 5: Build structured report
        report = {
            "symbol": symbol.upper(),
            "company_name": company_info.get("name", symbol),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "report_content": response.content,
            "evidence_strength": 65,  # Data coverage score (0-100). Not a statistical confidence interval.
            "data_sources": [self._data.get_source_label(symbol)],
            "llm_provider": response.provider,
            "llm_model": response.model,
            "tokens_used": response.tokens_used,
            "latency_ms": round(response.latency_ms, 2),
            "metrics": metrics,
            "indicators": indicators,
            "ohlcv_adjustment_mode": ohlcv_adj_mode,
            "disclaimer": (
                "⚠ This is AI-generated analysis for informational purposes only. "
                "This is NOT financial advice. Always consult a qualified financial advisor."
            ),
        }

        # Cache the report
        if cache:
            await cache.set(
                cache.research_key(symbol, depth),
                report,
                ttl=3600,  # 1 hour
            )

        logger.info(
            "research_report_generated",
            symbol=symbol,
            depth=depth,
            tokens=response.tokens_used,
            latency_ms=round(response.latency_ms, 2),
        )

        return report

    async def stream_report(
        self,
        symbol: str,
        depth: str = "standard",
    ) -> AsyncGenerator[str, None]:
        """Stream a research report token-by-token for SSE."""
        if not self._llm:
            yield "Error: LLM not configured. Set GROQ_API_KEY in environment."
            return

        # Fetch real data
        info_result = await self._data.get_company_info(symbol)
        company_info = info_result.data if info_result.available else None
        if not company_info:
            yield f"Error: Could not fetch data for {symbol}"
            return

        metrics = company_info.get("metrics", {})

        # Compute indicators
        history_result = await self._data.get_history(symbol, period="3mo", interval="1d")
        indicators, _ = self._extract_indicators_with_metadata(history_result)

        # Build prompt
        if depth == "quick":
            user_prompt = build_quick_summary_prompt(symbol, company_info, metrics)
        else:
            user_prompt = build_research_prompt(symbol, company_info, metrics, indicators)

        messages = [
            LLMMessage(role="system", content=RESEARCH_SYSTEM_PROMPT),
            LLMMessage(role="user", content=user_prompt),
        ]

        max_tokens = min(self._settings.groq_max_tokens, 1024 if depth == "quick" else self._settings.groq_max_tokens)
        config = LLMConfig(
            max_tokens=max_tokens,
            temperature=0.3,
        )

        # Stream tokens
        async for token in self._llm.stream(messages, config):
            yield token

    # ── Deep Research (RAG-powered, Phase 2) ────────────────────

    async def generate_deep_research(
        self,
        symbol: str,
        cache: CacheManager | None = None,
    ) -> Dict[str, Any]:
        """Generate a RAG-powered research report with citations.

        Requires documents to be indexed first via DocumentProcessor.
        """
        if not self._llm:
            return {
                "error": True,
                "message": "LLM not configured. Set GROQ_API_KEY in environment.",
            }

        # Check vector store
        from app.engines.rag.retriever import RAGRetriever
        retriever = RAGRetriever()
        from app.engines.rag.vector_store import vector_store

        if not vector_store.has_documents(symbol):
            return {
                "error": True,
                "message": (
                    f"No documents indexed for {symbol}. "
                    f"Call POST /research/index/{symbol} first."
                ),
            }

        # Step 1: Fetch real data (same as standard)
        info_result = await self._data.get_company_info(symbol)
        company_info = info_result.data if info_result.available else None
        if not company_info:
            return {"error": True, "message": f"Could not fetch data for {symbol}"}

        metrics = company_info.get("metrics", {})

        # Step 2: Compute indicators
        history_result = await self._data.get_history(symbol, period="3mo", interval="1d")
        indicators, ohlcv_adj_mode = self._extract_indicators_with_metadata(history_result)

        # Step 3: Retrieve RAG context
        rag_result = retriever.retrieve_context(
            symbol=symbol,
            query=f"financial analysis research report for {symbol}",
            max_chunks=8,
        )

        # Step 4: Build RAG-aware prompt
        user_prompt = build_deep_research_prompt(
            symbol, company_info, metrics, indicators, rag_result["context_text"]
        )

        messages = [
            LLMMessage(role="system", content=DEEP_RESEARCH_SYSTEM_PROMPT),
            LLMMessage(role="user", content=user_prompt),
        ]

        config = LLMConfig(max_tokens=self._settings.groq_max_tokens, temperature=0.3)
        response = await self._llm.generate(messages, config)

        # Step 5: Build report with sources
        report = {
            "symbol": symbol.upper(),
            "company_name": company_info.get("name", symbol),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "report_content": response.content,
            "report_type": "deep",
            "evidence_strength": 75,  # Higher with RAG. Data coverage score (0-100), not a CI.
            "data_sources": [self._data.get_source_label(symbol)] + [
                s["source"] for s in rag_result["sources"]
            ],
            "sources": rag_result["sources"],
            "chunks_retrieved": rag_result["chunks_retrieved"],
            "llm_provider": response.provider,
            "llm_model": response.model,
            "tokens_used": response.tokens_used,
            "latency_ms": round(response.latency_ms, 2),
            "metrics": metrics,
            "indicators": indicators,
            "ohlcv_adjustment_mode": ohlcv_adj_mode,
            "disclaimer": (
                "⚠ This is AI-generated analysis for informational purposes only. "
                "This is NOT financial advice. Always consult a qualified financial advisor."
            ),
        }

        if cache:
            await cache.set(cache.research_key(symbol, "deep"), report, ttl=3600)

        logger.info(
            "deep_research_generated",
            symbol=symbol,
            sources=rag_result["chunks_retrieved"],
            tokens=response.tokens_used,
        )

        return report

    async def stream_deep_research(
        self,
        symbol: str,
    ) -> AsyncGenerator[str, None]:
        """Stream a RAG-powered research report token-by-token."""
        if not self._llm:
            yield "Error: LLM not configured. Set GROQ_API_KEY in environment."
            return

        from app.engines.rag.retriever import RAGRetriever
        retriever = RAGRetriever()
        from app.engines.rag.vector_store import vector_store

        if not vector_store.has_documents(symbol):
            yield f"Error: No documents indexed for {symbol}. Index documents first."
            return

        # Fetch data
        info_result = await self._data.get_company_info(symbol)
        company_info = info_result.data if info_result.available else None
        if not company_info:
            yield f"Error: Could not fetch data for {symbol}"
            return

        metrics = company_info.get("metrics", {})

        history_result = await self._data.get_history(symbol, period="3mo", interval="1d")
        indicators, _ = self._extract_indicators_with_metadata(history_result)

        # RAG context
        rag_result = retriever.retrieve_context(
            symbol=symbol,
            query=f"financial analysis research report for {symbol}",
        )

        user_prompt = build_deep_research_prompt(
            symbol, company_info, metrics, indicators, rag_result["context_text"]
        )

        messages = [
            LLMMessage(role="system", content=DEEP_RESEARCH_SYSTEM_PROMPT),
            LLMMessage(role="user", content=user_prompt),
        ]

        config = LLMConfig(max_tokens=self._settings.groq_max_tokens, temperature=0.3)

        async for token in self._llm.stream(messages, config):
            yield token

