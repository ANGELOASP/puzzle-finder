const fs = require('node:fs');
const path = require('node:path');

const file = process.argv[2];
if (!file) {
  console.error('Usage: node scripts/analyze-search-events.cjs <learning-export.json>');
  process.exit(2);
}

let exported;
try {
  exported = JSON.parse(fs.readFileSync(path.resolve(file), 'utf8'));
} catch (error) {
  console.error(`Could not read learning export: ${error.message}`);
  process.exit(1);
}

if (!Array.isArray(exported)) {
  console.error('Learning export must contain a JSON array.');
  process.exit(1);
}

const searches = new Map();
let eventsWithoutId = 0;
for (const raw of exported) {
  const event = raw && typeof raw === 'object' ? raw : {};
  const payload = event.payload && typeof event.payload === 'object' ? event.payload : event;
  const metrics = payload.search_metrics || event.search_metrics;
  const searchId = metrics && metrics.search_id;
  if (!searchId) {
    eventsWithoutId++;
    continue;
  }

  let search = searches.get(searchId);
  if (!search) {
    search = { events: [], metrics: null };
    searches.set(searchId, search);
  }
  search.events.push({
    outcome: event.outcome,
    rank: Number(payload.rank),
    conf: payload.conf,
    batchCount: Number(metrics && metrics.batch_count) || 0,
  });
  if (metrics && typeof metrics === 'object') {
    const currentBatches = Number(search.metrics && search.metrics.batch_count) || 0;
    const nextBatches = Number(metrics.batch_count) || 0;
    if (!search.metrics || nextBatches >= currentBatches) search.metrics = metrics;
  }
}

const labeled = [];
const sureFirstSearches = [];
for (const search of searches.values()) {
  const firstBatchCount = Math.min(...search.events.map((event) => event.batchCount));
  const firstRound = search.events.filter((event) => event.batchCount === firstBatchCount);
  const sureFirstMiss = firstRound.some((event) => event.rank === 1
    && event.outcome === 'miss' && event.conf === 'sure');
  const sureFirstSeen = firstRound.some((event) => event.rank === 1 && event.conf === 'sure');
  if (sureFirstSeen) sureFirstSearches.push({ sureFirstMiss });

  const hits = search.events.filter((event) => event.outcome === 'hit' && Number.isFinite(event.rank));
  if (hits.length) {
    const firstRoundHits = firstRound.filter((event) => event.outcome === 'hit' && Number.isFinite(event.rank));
    const firstHitRank = firstRoundHits.length
      ? Math.min(...firstRoundHits.map((event) => event.rank))
      : null;
    labeled.push({ firstHitRank, metrics: search.metrics, partial: search.metrics && search.metrics.partial === true });
  }
}

function percentile(values, p) {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const index = (sorted.length - 1) * p;
  const lower = Math.floor(index);
  const upper = Math.ceil(index);
  return Math.round(sorted[lower] + (sorted[upper] - sorted[lower]) * (index - lower));
}

const measuredSearches = [...searches.values()];
const durations = measuredSearches
  .map((search) => Number(search.metrics && search.metrics.request_ms))
  .filter((value) => Number.isFinite(value) && value >= 0);
const firstRoundHitRanks = labeled.map((search) => search.firstHitRank)
  .filter((rank) => Number.isFinite(rank));
function qualityFor(searchesInGroup) {
  return {
    searches: searchesInGroup.length,
    top1_accuracy: searchesInGroup.length
      ? Number((searchesInGroup.filter((search) => search.firstHitRank === 1).length / searchesInGroup.length).toFixed(3))
      : null,
    recall_at_5: searchesInGroup.length
      ? Number((searchesInGroup.filter((search) => search.firstHitRank !== null && search.firstHitRank <= 5).length / searchesInGroup.length).toFixed(3))
      : null,
  };
}
const serverTotals = new Map();
for (const search of measuredSearches) {
  const stages = search.metrics && search.metrics.server_timing_ms;
  if (!stages || typeof stages !== 'object') continue;
  for (const [name, rawValue] of Object.entries(stages)) {
    const value = Number(rawValue);
    if (Number.isFinite(value) && value >= 0) {
      if (!serverTotals.has(name)) serverTotals.set(name, []);
      serverTotals.get(name).push(value);
    }
  }
}

const batchDiagnostics = measuredSearches.flatMap((search) => search.metrics
  && Array.isArray(search.metrics.batch_diagnostics) ? search.metrics.batch_diagnostics : []);
const batchesBySearch = measuredSearches.map((search) => search.metrics
  && Array.isArray(search.metrics.batch_diagnostics) ? search.metrics.batch_diagnostics : []);
const calibrationVariesWithinSearch = batchesBySearch.filter((batches) => {
  const states = new Set(batches.map((batch) => batch.color_normalizer_used).filter((value) => typeof value === 'boolean'));
  return states.size > 1;
}).length;
const pieceCounts = batchDiagnostics.map((batch) => Number(batch.pieces_detected))
  .filter((value) => Number.isFinite(value) && value >= 0);
const result = {
  searches_with_search_id: searches.size,
  searches_with_timing: durations.length,
  labeled_searches_with_confirmed_hit: labeled.length,
  unresolved_searches: searches.size - labeled.length,
  top1_accuracy: labeled.length
    ? Number((labeled.filter((search) => search.firstHitRank === 1).length / labeled.length).toFixed(3))
    : null,
  recall_at_5: labeled.length
    ? Number((labeled.filter((search) => search.firstHitRank !== null && search.firstHitRank <= 5).length / labeled.length).toFixed(3))
    : null,
  quality_by_completeness: {
    complete: qualityFor(labeled.filter((search) => !search.partial)),
    partial: qualityFor(labeled.filter((search) => search.partial)),
  },
  mean_first_hit_rank: firstRoundHitRanks.length
    ? Number((firstRoundHitRanks.reduce((sum, rank) => sum + rank, 0) / firstRoundHitRanks.length).toFixed(2))
    : null,
  false_confident_top1_rate: (() => {
    if (!sureFirstSearches.length) return null;
    return Number((sureFirstSearches.filter((search) => search.sureFirstMiss).length
      / sureFirstSearches.length).toFixed(3));
  })(),
  request_ms: {
    p50: percentile(durations, 0.5),
    p95: percentile(durations, 0.95),
  },
  server_stage_ms_p50: Object.fromEntries(
    [...serverTotals.entries()].map(([name, values]) => [name, percentile(values, 0.5)]),
  ),
  batch_diagnostics: {
    measured_batches: batchDiagnostics.length,
    pieces_detected_min: pieceCounts.length ? Math.min(...pieceCounts) : null,
    pieces_detected_max: pieceCounts.length ? Math.max(...pieceCounts) : null,
    searches_with_mixed_color_normalizer: calibrationVariesWithinSearch,
  },
  legacy_events_without_search_id: eventsWithoutId,
};

console.log(JSON.stringify(result, null, 2));
