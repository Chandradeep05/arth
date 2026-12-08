'use client';

import { useState, useEffect } from 'react';
import { resolveDataFreshnessBadge } from './dataFreshnessUtils';

interface DataFreshnessProps {
  timestamp: Date | string | null;
  thresholdMs?: number;
  className?: string;
  marketState?: 'open' | 'closed' | 'unknown' | 'pre-market' | 'post-market' | 'pre_open' | string;
  delayLabel?: string;
  isStale?: boolean;
}

export default function DataFreshness({
  timestamp,
  thresholdMs = 15_000,
  className = '',
  marketState,
  delayLabel,
  isStale,
}: DataFreshnessProps) {
  const [now, setNow] = useState<number | null>(null);

  useEffect(() => {
    const initId = setTimeout(() => setNow(Date.now()), 0);
    const intervalId = setInterval(() => setNow(Date.now()), 1_000);
    return () => {
      clearTimeout(initId);
      clearInterval(intervalId);
    };
  }, []);

  if (now === null) {
    return (
      <span
        className={`inline-flex items-center gap-1.5 font-mono text-xs text-[var(--text-dim)] ${className}`}
      >
        <span className="inline-block h-1.5 w-1.5 rounded-full bg-[var(--text-dim)]" />
        —
      </span>
    );
  }

  const badge = resolveDataFreshnessBadge({
    timestamp,
    thresholdMs,
    marketState,
    delayLabel,
    isStale,
    nowMs: now,
  });

  return (
    <span
      data-freshness-state={badge.state}
      data-market-state={badge.normalizedMarketState ?? undefined}
      className={`inline-flex items-center gap-1.5 font-mono text-xs ${badge.style.text} ${className}`}
    >
      <span className={`inline-block h-1.5 w-1.5 rounded-full ${badge.style.dot}`} />
      {badge.label}
    </span>
  );
}
