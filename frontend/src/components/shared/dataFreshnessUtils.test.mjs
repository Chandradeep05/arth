import test from 'node:test';
import assert from 'node:assert/strict';
import { resolveDataFreshnessBadge, stateStyles } from './dataFreshnessUtils.ts';

test('OPEN + fresh renders positive green styling', () => {
  const res = resolveDataFreshnessBadge({
    timestamp: '2026-01-15T10:00:00Z',
    marketState: 'open',
    delayLabel: 'real-time',
    isStale: false,
  });
  assert.equal(res.state, 'fresh');
  assert.equal(res.label, 'real-time');
  assert.equal(res.style.text, stateStyles.fresh.text);
  assert.equal(res.style.dot, stateStyles.fresh.dot);
});

test('OPEN + delayed label renders delayed gold styling', () => {
  const res = resolveDataFreshnessBadge({
    timestamp: '2026-01-15T10:00:00Z',
    marketState: 'OPEN',
    delayLabel: '~15s delayed',
    isStale: false,
  });
  assert.equal(res.state, 'delayed');
  assert.equal(res.style.text, stateStyles.delayed.text);
});

test('UNKNOWN market state renders neutral non-green styling even when isStale=false', () => {
  for (const marketState of ['unknown', 'UNKNOWN']) {
    const res = resolveDataFreshnessBadge({
      timestamp: null,
      marketState,
      delayLabel: 'calendar unknown',
      isStale: false,
    });
    assert.equal(res.state, 'unknown');
    assert.equal(res.label, 'Calendar unknown');
    assert.notEqual(res.style.text, stateStyles.fresh.text);
    assert.notEqual(res.style.dot, stateStyles.fresh.dot);
    assert.equal(res.style.text, stateStyles.unknown.text);
  }
});

test('PRE_MARKET and POST_MARKET render distinct cautionary non-open styling (never green)', () => {
  const preStates = [
    ['pre-market', 'pre-market', 'Pre-market'],
    ['PRE_MARKET', 'pre-market', 'Pre-market'],
    ['pre_open', undefined, 'Pre-market'],
  ];
  for (const [marketState, delayLabel, expectedLabel] of preStates) {
    const res = resolveDataFreshnessBadge({
      timestamp: null,
      marketState,
      delayLabel,
      isStale: false,
    });
    assert.equal(res.state, 'pre-market');
    assert.equal(res.label, expectedLabel);
    assert.notEqual(res.style.text, stateStyles.fresh.text);
    assert.notEqual(res.style.text, stateStyles.closed.text);
    assert.equal(res.style.text, stateStyles.delayed.text);
  }

  for (const marketState of ['post-market', 'POST_MARKET']) {
    const res = resolveDataFreshnessBadge({
      timestamp: null,
      marketState,
      delayLabel: 'post-market',
      isStale: false,
    });
    assert.equal(res.state, 'post-market');
    assert.equal(res.label, 'Post-market');
    assert.notEqual(res.style.text, stateStyles.fresh.text);
    assert.notEqual(res.style.text, stateStyles.closed.text);
    assert.equal(res.style.text, stateStyles.delayed.text);
  }
});

test('CLOSED and market holiday render muted closed styling', () => {
  const resClosed = resolveDataFreshnessBadge({
    timestamp: null,
    marketState: 'closed',
    delayLabel: 'last close',
    isStale: false,
  });
  assert.equal(resClosed.state, 'closed');
  assert.equal(resClosed.label, 'Last close');
  assert.equal(resClosed.style.text, stateStyles.closed.text);

  const resHoliday = resolveDataFreshnessBadge({
    timestamp: null,
    marketState: 'closed',
    delayLabel: 'market holiday',
    isStale: false,
  });
  assert.equal(resHoliday.state, 'closed');
  assert.equal(resHoliday.label, 'Market holiday');
});

test('Explicit isStale=true overrides market state and remains visibly stale (red)', () => {
  for (const marketState of ['open', 'closed', 'unknown', 'pre-market', 'post-market']) {
    const res = resolveDataFreshnessBadge({
      timestamp: null,
      marketState,
      delayLabel: 'timestamp unavailable',
      isStale: true,
    });
    assert.equal(res.state, 'stale');
    assert.equal(res.style.text, stateStyles.stale.text);
    assert.equal(res.style.dot, stateStyles.stale.dot);
  }
});

test('Timestamp age fallback and invalid date handling', () => {
  const now = 1_750_000_000_000;
  assert.equal(
    resolveDataFreshnessBadge({ timestamp: new Date(now - 2_000), nowMs: now }).state,
    'fresh'
  );
  assert.equal(
    resolveDataFreshnessBadge({ timestamp: new Date(now - 20_000), thresholdMs: 15_000, nowMs: now }).state,
    'delayed'
  );
  assert.equal(
    resolveDataFreshnessBadge({ timestamp: new Date(now - 120_000), thresholdMs: 15_000, nowMs: now }).state,
    'stale'
  );
  assert.equal(
    resolveDataFreshnessBadge({ timestamp: 'invalid-date', nowMs: now }).state,
    'unknown'
  );
});
