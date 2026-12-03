export type FreshnessBadgeState =
  | 'fresh'
  | 'delayed'
  | 'stale'
  | 'unknown'
  | 'closed'
  | 'pre-market'
  | 'post-market';

export interface DataFreshnessStyle {
  dot: string;
  text: string;
}

export interface DataFreshnessResolveInput {
  timestamp: Date | string | null;
  thresholdMs?: number;
  marketState?: string;
  delayLabel?: string;
  isStale?: boolean;
  nowMs?: number;
}

export interface DataFreshnessBadgeResolution {
  state: FreshnessBadgeState;
  label: string;
  normalizedMarketState: string | null;
  style: DataFreshnessStyle;
}

export const stateStyles: Record<FreshnessBadgeState, DataFreshnessStyle> = {
  fresh: {
    dot: 'bg-[var(--green)]',
    text: 'text-[var(--green)]',
  },
  delayed: {
    dot: 'bg-[var(--gold)]',
    text: 'text-[var(--gold)]',
  },
  stale: {
    dot: 'bg-[var(--red)]',
    text: 'text-[var(--red)]',
  },
  unknown: {
    dot: 'bg-[var(--text-dim)]',
    text: 'text-[var(--text-dim)]',
  },
  closed: {
    dot: 'bg-[var(--text-dim)]',
    text: 'text-[var(--text-muted)]',
  },
  'pre-market': {
    dot: 'bg-[var(--gold)]',
    text: 'text-[var(--gold)]',
  },
  'post-market': {
    dot: 'bg-[var(--gold)]',
    text: 'text-[var(--gold)]',
  },
};

export function normalizeMarketState(marketState?: string): string | null {
  if (!marketState) return null;
  const norm = marketState.trim().toLowerCase().replace(/_/g, '-');
  return norm || null;
}

export function getAgeMs(timestamp: Date | string | null, nowMs: number = Date.now()): number | null {
  if (!timestamp) return null;
  const ts = typeof timestamp === 'string' ? new Date(timestamp) : timestamp;
  const timeMs = ts.getTime();
  if (Number.isNaN(timeMs)) return null;
  return nowMs - timeMs;
}

export function getFreshnessState(ageMs: number | null, thresholdMs: number): FreshnessBadgeState {
  if (ageMs === null) return 'unknown';
  if (ageMs < thresholdMs) return 'fresh';
  if (ageMs < thresholdMs * 4) return 'delayed';
  return 'stale';
}

export function formatAge(ageMs: number | null): string {
  if (ageMs === null) return 'No data';
  if (ageMs < 5_000) return 'Just now';
  if (ageMs < 60_000) return `~${Math.round(ageMs / 1000)}s delayed`;
  if (ageMs < 3_600_000) return `${Math.round(ageMs / 60_000)}m ago`;
  return 'Stale';
}

export function resolveDataFreshnessBadge({
  timestamp,
  thresholdMs = 15_000,
  marketState,
  delayLabel,
  isStale,
  nowMs = Date.now(),
}: DataFreshnessResolveInput): DataFreshnessBadgeResolution {
  const normMarket = normalizeMarketState(marketState);
  const normDelay = delayLabel?.trim().toLowerCase() ?? '';

  // 1. Explicit stale data must always render visibly stale regardless of market session.
  if (isStale === true) {
    return {
      state: 'stale',
      label: delayLabel || 'Stale',
      normalizedMarketState: normMarket,
      style: stateStyles.stale,
    };
  }

  // 2. Unknown calendar state must never render positive/green "open/fresh" styling.
  if (normMarket === 'unknown' || normDelay === 'calendar unknown') {
    return {
      state: 'unknown',
      label: normDelay === 'calendar unknown' ? 'Calendar unknown' : (delayLabel || 'Calendar unknown'),
      normalizedMarketState: normMarket,
      style: stateStyles.unknown,
    };
  }

  // 3. Extended hours (pre-market / post-market) must render distinct non-open styling.
  if (normMarket === 'pre-market' || normMarket === 'pre-open' || normDelay === 'pre-market') {
    return {
      state: 'pre-market',
      label: normDelay === 'pre-market' ? 'Pre-market' : (delayLabel || 'Pre-market'),
      normalizedMarketState: normMarket,
      style: stateStyles['pre-market'],
    };
  }

  if (normMarket === 'post-market' || normDelay === 'post-market') {
    return {
      state: 'post-market',
      label: normDelay === 'post-market' ? 'Post-market' : (delayLabel || 'Post-market'),
      normalizedMarketState: normMarket,
      style: stateStyles['post-market'],
    };
  }

  // 4. Closed / market holiday session state.
  if (
    normMarket === 'closed' ||
    normMarket === 'holiday' ||
    normDelay === 'last close' ||
    normDelay === 'market holiday'
  ) {
    const label =
      normDelay === 'last close'
        ? 'Last close'
        : normDelay === 'market holiday'
          ? 'Market holiday'
          : (delayLabel || 'Market closed');
    return {
      state: 'closed',
      label,
      normalizedMarketState: normMarket,
      style: stateStyles.closed,
    };
  }

  // 5. Explicit delayLabel during active open market hours.
  if (isStale === false && delayLabel) {
    const state: FreshnessBadgeState = normDelay.includes('delayed') ? 'delayed' : 'fresh';
    return {
      state,
      label: delayLabel,
      normalizedMarketState: normMarket,
      style: stateStyles[state],
    };
  }

  // 6. Timestamp age fallback.
  const ageMs = getAgeMs(timestamp, nowMs);
  const state = getFreshnessState(ageMs, thresholdMs);
  return {
    state,
    label: formatAge(ageMs),
    normalizedMarketState: normMarket,
    style: stateStyles[state],
  };
}
