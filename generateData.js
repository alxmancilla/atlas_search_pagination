/*
 * generateData.js
 * ------------------------------------------------------------------
 * Populates a collection with synthetic article documents used by the
 * Atlas Search pagination benchmark. Run inside mongosh:
 *
 *   mongosh "<connection-string>" --file generateData.js
 *
 * After data load, create the Atlas Search index from searchIndex.json
 * via the Atlas UI or the Atlas Admin API.
 */

// -----------------------------------------------------------------------------
// Configuration
// -----------------------------------------------------------------------------
const CONFIG = {
  dbName: "search_pagination_demo",
  collectionName: "articles",
  totalDocs: 100000,
  batchSize: 5000,
  // Term injected into ~80% of documents so search queries return many results.
  commonTerm: "mongodb",
  // Bound the createdAt range so range-based pagination can use it as a key.
  startDate: new Date("2020-01-01T00:00:00Z"),
  endDate: new Date("2025-01-01T00:00:00Z"),
  dropExisting: true,
};

// -----------------------------------------------------------------------------
// Word pools for synthetic content
// -----------------------------------------------------------------------------
const TITLE_WORDS = [
  "Guide", "Introduction", "Deep", "Dive", "Patterns", "Practices", "Performance",
  "Scaling", "Architecture", "Tutorial", "Overview", "Reference", "Handbook",
  "Cookbook", "Cheatsheet", "Primer", "Notes", "Lessons", "Insights", "Review",
];
const CONTENT_WORDS = [
  "database", "query", "index", "shard", "replica", "cluster", "atlas", "search",
  "aggregation", "pipeline", "document", "collection", "cursor", "operator",
  "performance", "throughput", "latency", "benchmark", "scaling", "pagination",
  "token", "filter", "compound", "facet", "score", "sort", "field", "schema",
  "design", "pattern", "optimization", "workload", "production", "developer",
];
const CATEGORIES = [
  "engineering", "tutorial", "case-study", "news", "opinion",
  "deep-dive", "release", "comparison",
];
const TAG_POOL = [
  "mongodb", "atlas", "search", "performance", "indexing", "query",
  "aggregation", "schema", "scaling", "sharding", "replication", "security",
  "nodejs", "python", "java", "golang", "rust", "kubernetes", "docker",
  "cloud", "serverless", "analytics", "vector", "ai", "rag",
];

// -----------------------------------------------------------------------------
// Helpers
// -----------------------------------------------------------------------------
function pick(arr) {
  return arr[Math.floor(Math.random() * arr.length)];
}

function pickN(arr, n) {
  const copy = arr.slice();
  const out = [];
  for (let i = 0; i < n && copy.length > 0; i++) {
    const idx = Math.floor(Math.random() * copy.length);
    out.push(copy.splice(idx, 1)[0]);
  }
  return out;
}

function randomInt(min, max) {
  return Math.floor(Math.random() * (max - min + 1)) + min;
}

function randomDateBetween(start, end) {
  const t = start.getTime() + Math.random() * (end.getTime() - start.getTime());
  return new Date(t);
}

function buildTitle() {
  const a = pick(TITLE_WORDS);
  const b = pick(CONTENT_WORDS);
  const c = pick(CONTENT_WORDS);
  return `${a} to ${b} ${c}`;
}

function buildContent(includeCommon) {
  const len = randomInt(40, 120);
  const words = [];
  for (let i = 0; i < len; i++) words.push(pick(CONTENT_WORDS));
  if (includeCommon) {
    // Sprinkle the common term a few times to make $search hit thousands of docs.
    const hits = randomInt(2, 5);
    for (let i = 0; i < hits; i++) {
      words.splice(randomInt(0, words.length), 0, CONFIG.commonTerm);
    }
  }
  return words.join(" ");
}

// -----------------------------------------------------------------------------
// Main
// -----------------------------------------------------------------------------
const target = db.getSiblingDB(CONFIG.dbName).getCollection(CONFIG.collectionName);

if (CONFIG.dropExisting) {
  print(`Dropping ${CONFIG.dbName}.${CONFIG.collectionName} (if it exists)...`);
  target.drop();
}

print(`Generating ${CONFIG.totalDocs} documents in batches of ${CONFIG.batchSize}...`);
const t0 = Date.now();
let inserted = 0;

for (let batchStart = 0; batchStart < CONFIG.totalDocs; batchStart += CONFIG.batchSize) {
  const batch = [];
  const upper = Math.min(batchStart + CONFIG.batchSize, CONFIG.totalDocs);
  for (let i = batchStart; i < upper; i++) {
    const includeCommon = Math.random() < 0.8;
    batch.push({
      sequenceId: i,
      title: buildTitle(),
      content: buildContent(includeCommon),
      category: pick(CATEGORIES),
      tags: pickN(TAG_POOL, randomInt(2, 5)),
      views: randomInt(0, 100000),
      rating: Math.round(Math.random() * 50) / 10, // 0.0 - 5.0
      createdAt: randomDateBetween(CONFIG.startDate, CONFIG.endDate),
    });
  }
  target.insertMany(batch, { ordered: false });
  inserted += batch.length;
  print(`  inserted ${inserted}/${CONFIG.totalDocs}`);
}

// Supporting B-tree indexes used by the range-based pagination strategy and
// by ad-hoc verification queries; Atlas Search uses its own index.
target.createIndex({ createdAt: 1, sequenceId: 1 });
target.createIndex({ sequenceId: 1 }, { unique: true });

const elapsed = ((Date.now() - t0) / 1000).toFixed(1);
print(`Done. Inserted ${inserted} docs in ${elapsed}s.`);
print(`Next step: create the Atlas Search index defined in searchIndex.json`);
print(`  (name: "default") on ${CONFIG.dbName}.${CONFIG.collectionName}`);
