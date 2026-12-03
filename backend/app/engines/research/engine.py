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

import pandas as pd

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

    @staticmethod
    def _extract_ohlcv_diagnostics(history_result: Any) -> Optional[Dict[str, Any]]:
        """Extract bounded OHLCV normalization/quarantine/PIT diagnostics from history result."""
        if not history_result or not history_result.available or history_result.data is None:
            return None
        from app.data.market_data_provider import summarize_ohlcv_diagnostics

        data = history_result.data
        raw_diag = getattr(history_result, "diagnostics", None)
        if raw_diag is None and hasattr(data, "attrs") and isinstance(data.attrs, dict):
            raw_diag = data.attrs.get("normalization_diagnostics")
        return summarize_ohlcv_diagnostics(raw_diag)

    async def _fetch_pit_market_context(
        self,
        symbol: str,
        information_cutoff: Any = None,
    ) -> tuple[Optional[Dict[str, Any]], Any, Optional[str]]:
        """Fetch company info and history with strict point-in-time cutoff enforcement."""
        from app.core.pit import (
            enforce_fundamentals_cutoff,
            enforce_ohlcv_cutoff,
            parse_pit_timestamp,
        )
        from app.data.market_data_provider import DataResult, reconcile_ohlcv_diagnostics_summary

        cutoff_utc = (
            parse_pit_timestamp(information_cutoff, require_tz=True)
            if information_cutoff is not None
            else None
        )

        if cutoff_utc is not None:
            try:
                info_result = await self._data.get_company_info(symbol, information_cutoff=cutoff_utc)
            except TypeError:
                info_result = await self._data.get_company_info(symbol)
            raw_company = info_result.data if info_result.available else None
            if raw_company:
                filtered_company, _ = enforce_fundamentals_cutoff(raw_company, cutoff_utc)
                company_info = filtered_company or None
            else:
                company_info = None
        else:
            info_result = await self._data.get_company_info(symbol)
            company_info = info_result.data if info_result.available else None

        if cutoff_utc is not None:
            try:
                history_result = await self._data.get_history(
                    symbol, period="3mo", interval="1d", information_cutoff=cutoff_utc
                )
            except TypeError:
                history_result = await self._data.get_history(symbol, period="3mo", interval="1d")
            if history_result.available and isinstance(history_result.data, pd.DataFrame) and not history_result.data.empty:
                raw_diag = getattr(history_result, "diagnostics", None) or (
                    history_result.data.attrs.get("normalization_diagnostics")
                    if isinstance(getattr(history_result.data, "attrs", None), dict)
                    else None
                )
                pre_pit_len = len(history_result.data)
                cutoff_df = enforce_ohlcv_cutoff(history_result.data, symbol, cutoff_utc, interval="1d")
                pit_dropped = max(0, pre_pit_len - len(cutoff_df))
                diag_summary = (
                    reconcile_ohlcv_diagnostics_summary(
                        raw_diag, len(cutoff_df), pit_dropped_future_bars=pit_dropped
                    )
                    if raw_diag is not None
                    else None
                )
                if diag_summary is not None:
                    cutoff_df.attrs["normalization_diagnostics"] = diag_summary
                history_result = DataResult(
                    cutoff_df,
                    history_result.status,
                    history_result.source,
                    history_result.reason,
                    adjustment_mode=getattr(history_result, "adjustment_mode", None),
                    diagnostics=diag_summary,
                )
        else:
            history_result = await self._data.get_history(symbol, period="3mo", interval="1d")

        return company_info, history_result, cutoff_utc.isoformat() if cutoff_utc is not None else None

    async def generate_report(
        self,
        symbol: str,
        depth: str = "standard",
        cache: CacheManager | None = None,
        information_cutoff: Any = None,
    ) -> Dict[str, Any]:
        """Generate a complete research report (non-streaming)."""
        if not self._llm:
            return {
                "error": True,
                "message": "LLM not configured. Set GROQ_API_KEY in environment.",
            }

        # Step 1 & 2: Fetch real market data under PIT boundaries if requested
        company_info, history_result, cutoff_iso = await self._fetch_pit_market_context(
            symbol, information_cutoff=information_cutoff
        )
        if not company_info:
            return {
                "error": True,
                "message": f"Could not fetch data for {symbol}",
            }

        metrics = company_info.get("metrics", {})
        indicators, ohlcv_adj_mode = self._extract_indicators_with_metadata(history_result)
        ohlcv_diag = self._extract_ohlcv_diagnostics(history_result)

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
            "generated_at": cutoff_iso or datetime.now(timezone.utc).isoformat(),
            "information_cutoff": cutoff_iso,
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
            "data_quality_diagnostics": ohlcv_diag,
            "disclaimer": (
                "⚠ This is AI-generated analysis for informational purposes only. "
                "This is NOT financial advice. Always consult a qualified financial advisor."
            ),
        }

        # Cache only live un-cutoff reports
        if cache and cutoff_iso is None:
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
        information_cutoff: Any = None,
    ) -> AsyncGenerator[str, None]:
        """Stream a research report token-by-token for SSE."""
        if not self._llm:
            yield "Error: LLM not configured. Set GROQ_API_KEY in environment."
            return

        # Fetch real data under PIT boundaries if requested
        company_info, history_result, _cutoff_iso = await self._fetch_pit_market_context(
            symbol, information_cutoff=information_cutoff
        )
        if not company_info:
            yield f"Error: Could not fetch data for {symbol}"
            return

        metrics = company_info.get("metrics", {})

        # Compute indicators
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
        information_cutoff: Any = None,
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

        # Step 1 & 2: Fetch real data under PIT boundaries if requested
        company_info, history_result, cutoff_iso = await self._fetch_pit_market_context(
            symbol, information_cutoff=information_cutoff
        )
        if not company_info:
            return {"error": True, "message": f"Could not fetch data for {symbol}"}

        metrics = company_info.get("metrics", {})
        indicators, ohlcv_adj_mode = self._extract_indicators_with_metadata(history_result)
        ohlcv_diag = self._extract_ohlcv_diagnostics(history_result)

        # Step 3: Retrieve RAG context (enforcing PIT cutoff on chunk timestamps)
        if cutoff_iso is not None:
            rag_result = retriever.retrieve_context(
                symbol=symbol,
                query=f"financial analysis research report for {symbol}",
                max_chunks=8,
                information_cutoff=cutoff_iso,
            )
            if not rag_result.get("has_context"):
                return {
                    "error": True,
                    "abstained": True,
                    "reason_code": "PIT_RAG_CONTEXT_UNAVAILABLE",
                    "information_cutoff": cutoff_iso,
                    "message": (
                        f"No point-in-time verified RAG documents available for {symbol} "
                        f"as of {cutoff_iso}."
                    ),
                }
        else:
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
            "generated_at": cutoff_iso or datetime.now(timezone.utc).isoformat(),
            "information_cutoff": cutoff_iso,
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
            "data_quality_diagnostics": ohlcv_diag,
            "disclaimer": (
                "⚠ This is AI-generated analysis for informational purposes only. "
                "This is NOT financial advice. Always consult a qualified financial advisor."
            ),
        }

        if cache and cutoff_iso is None:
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
        information_cutoff: Any = None,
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

        # Fetch data under PIT boundaries if requested
        company_info, history_result, cutoff_iso = await self._fetch_pit_market_context(
            symbol, information_cutoff=information_cutoff
        )
        if not company_info:
            yield f"Error: Could not fetch data for {symbol}"
            return

        metrics = company_info.get("metrics", {})
        indicators, _ = self._extract_indicators_with_metadata(history_result)

        # RAG context
        if cutoff_iso is not None:
            rag_result = retriever.retrieve_context(
                symbol=symbol,
                query=f"financial analysis research report for {symbol}",
                information_cutoff=cutoff_iso,
            )
            if not rag_result.get("has_context"):
                yield f"Error: No point-in-time verified RAG documents for {symbol} as of {cutoff_iso}."
                return
        else:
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

