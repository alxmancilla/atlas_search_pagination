# Atlas Search Pagination Benchmark

A Locust-driven benchmark that compares twelve pagination strategies for
MongoDB Atlas Search against the same 100,000-document corpus. The goal is
to give each strategy a fair, side-by-side latency profile across shallow
and deep page depths, so you can pick the one that fits your UI and
workload.

## What it measures

Every strategy runs as a Locust task that issues one paginated query and
reports the wall-clock time through `events.request.fire(...)`. Locust's
built-in stats engine produces avg / min / max / median / p95 / p99 / RPS
for each `(strategy, page-depth)` pair. The benchmark cycles through
`PAGES_TO_TEST = [1, 10, 50, 100, 500]` so you can see how each strategy
degrades with depth.

## Strategies

Strategies 1–10 map directly to patterns in the
[Atlas Search "Paginate Results" documentation](https://www.mongodb.com/docs/atlas/atlas-search/paginate-results/).
Strategies 11 and 12 measure the cost of pushing a filter into `$search`
(`compound.filter`) versus running it as a post-`$search` `$match`, the
canonical "good vs. bad pattern" comparison from the Atlas Search
performance guidance.

| #  | Strategy                          | Pattern                                                       | Best for                                     |
| -- | --------------------------------- | ------------------------------------------------------------- | -------------------------------------------- |
| 1  | `basic_skip_limit`                | `$search` → `$skip` → `$limit`                                | Small corpora, shallow pages                 |
| 2  | `skip_limit_total_count`          | `count: total` + `$facet` / `$$SEARCH_META`                   | "Page X of Y" UIs, exact totals              |
| 3  | `skip_limit_lower_bound`          | `count: lowerBound` + `$facet` / `$$SEARCH_META`              | "1000+ results" UIs, cheaper count           |
| 4  | `search_after_sequential`         | Walk page-by-page collecting `searchSequenceToken`            | Infinite scroll, "Next" button               |
| 5  | `search_after_cached`             | Direct jump using a pre-built `{page → token}` cache          | Stable list views with cached state          |
| 6  | `range_based`                     | `compound.filter.range` keyset on `createdAt`                 | Time-ordered feeds                           |
| 7  | `search_before_cached`            | `searchBefore` for backward navigation (with cache)           | "Previous" button                            |
| 8  | `search_after_plus_skip`          | Sparse cache (every Nth page) + small `$skip`                 | Bounded-memory caches, deep jumps            |
| 9  | `search_meta_count`               | Standalone `$searchMeta count: total` (parallel to page read) | Counts decoupled from page fetch             |
| 10 | `facet_with_search_after`         | Two queries: facets via `$searchMeta`, page via `$search`     | UIs that show facet buckets + pages          |
| 11 | `compound_filter_pagination`      | `compound.must` (text) + `compound.filter` (category)         | **Recommended** filtered pagination          |
| 12 | `match_after_search_antipattern`  | `$search` → `$match {category}` → `$skip` → `$limit`          | **Anti-pattern**, baseline for comparison    |

## Best-practice settings applied

The benchmark intentionally enables several MongoDB best practices so the
numbers reflect what production code should do:

- **`returnStoredSource: true`** on every `$search` that projects fields
  defined in the index `storedSource`. This avoids the per-document lookup
  to the underlying collection.
- **`maxTimeMS`** on every `aggregate()` so a runaway query can't pin a
  pool slot.
- **`MongoClient` pool sized for Locust concurrency** with `maxPoolSize`
  proportional to expected `-u`, `minPoolSize` to pre-warm, and explicit
  `serverSelectionTimeoutMS`, `socketTimeoutMS`, `waitQueueTimeoutMS`.
- **Pool pre-warming** at `test_start` so first-page measurements don't
  include TCP+TLS+auth setup.
- **`compressors="snappy,zlib"`** to cut response-body bytes on the wire.
- **Token / range caches built once** in `test_start` and not measured.

## Files

| File                       | Purpose                                                |
| -------------------------- | ------------------------------------------------------ |
| `generateData.js`          | Loads 100k synthetic articles via `mongosh`            |
| `searchIndex.json`         | Atlas Search index definition with `storedSource`      |
| `pagination_strategies.py` | Pure pymongo functions for the ten strategies + caches |
| `locustfile.py`            | Locust user class wiring strategies to tasks           |
| `verify.py`                | Correctness check across strategies 4, 5, 7, 8         |
| `requirements.txt`         | `locust`, `pymongo`, `dnspython`, `python-dotenv`      |
| `.env.example`             | Template for the local `.env` file                     |

## Setup

1. **Create a virtualenv and install Python deps**:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

2. **Configure environment** — copy the template and fill in your Atlas
   connection string:

   ```bash
   cp .env.example .env
   $EDITOR .env        # set MONGODB_URI
   ```

   Both `locustfile.py` and `verify.py` call `dotenv.load_dotenv()` at
   import time, so anything in `.env` becomes available via `os.environ`.
   The shipped `.gitignore` already excludes `.env` from version control.

3. **Load data** (uses the same connection string from your `.env`):

   ```bash
   mongosh "$(grep ^MONGODB_URI .env | cut -d= -f2-)" --file generateData.js
   ```

   This drops and recreates `search_pagination_demo.articles`, inserts 100k
   documents in batches of 5000, and creates B-tree indexes used by the
   range-based strategy.

4. **Create the Atlas Search index** named `default` on
   `search_pagination_demo.articles` using the JSON in `searchIndex.json`
   (Atlas UI → Search → Create Index → JSON Editor, or via the Atlas Admin
   API). Wait until the index status reads `READY` / `ACTIVE` before
   running anything below.

## Run

With the venv activated and `.env` populated:

```bash
# Headless: 10 virtual users, ramp 2 users/s, 2-minute run, CSV output
locust -f locustfile.py --headless -u 10 -r 2 -t 2m --host atlas --csv results

# Web UI on http://localhost:8089
locust -f locustfile.py --host atlas
```

`--host` is unused by this test (no HTTP) but Locust requires the flag —
any string works.

Environment variables in `.env` (see `.env.example`):

| Variable          | Required | Default                    | Notes                                          |
| ----------------- | -------- | -------------------------- | ---------------------------------------------- |
| `MONGODB_URI`     | yes      | —                          | Atlas connection string                        |
| `DB_NAME`         | no       | `search_pagination_demo`   |                                                |
| `COLLECTION_NAME` | no       | `articles`                 |                                                |
| `MONGO_MAX_POOL`  | no       | `50`                       | Raise for `-u >= 100`                          |
| `MONGO_MIN_POOL`  | no       | `10`                       | Pre-warmed connections (avoids cold-start)     |

After a headless run you'll get:

- `results_stats.csv` — avg / min / max / median / p95 / p99 / RPS / failures, one row per `<strategy> | page=<n>`
- `results_stats_history.csv` — time series
- `results_failures.csv` — exceptions per name

## Verify correctness

Strategies 4, 5, 7, and 8 should return the same set of `sequenceId`s for
each page (modulo direction). `verify.py` asserts that:

```bash
python verify.py                  # default pages: 1, 10, 50, 100, 500
python verify.py 1 5 25 200       # custom pages
```

Exits `0` on agreement, `1` on any mismatch (with up to three
missing/extra ids per row), `2` on missing config.

## Interpreting the results

Once you have `results_stats.csv` open, the row name encodes both the
strategy and page depth (`<strategy> | page=<n>`), so you can sort by
`name` to read each strategy's depth profile, or by `Average Response
Time` to rank strategies at a fixed depth. The patterns to look for:

| Observation                                                                    | Likely cause / takeaway                                                                                          |
| ------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| Strategies 1–3 latency grows roughly linearly with page depth                  | `$skip` discards documents one by one; classic skip-pagination cost                                              |
| Strategy 2 noticeably slower than 3 at depth                                   | `count: total` is exact and expensive; `lowerBound` short-circuits at the threshold                              |
| Strategy 4 latency grows linearly with page depth                              | Sequential `searchAfter` walks 1..N pages on every "jump"                                                        |
| Strategy 5 stays flat across all depths                                        | Cached token gives O(pageSize) cost regardless of depth                                                          |
| Strategy 6 stays flat and is often the fastest                                 | Range filter is index-driven; no skip work                                                                       |
| Strategy 7 looks similar to strategy 5 at every depth                          | Backward cursor has the same per-page cost as forward                                                            |
| Strategy 8 sits between 5 and 1                                                | Skip distance is bounded by `checkpoint_interval × pageSize`                                                     |
| Strategy 9 is roughly constant and small                                       | `$searchMeta` count is the cheapest "how many?" answer                                                           |
| Strategy 10 ≈ strategy 5 + strategy 9                                          | Two queries run serially; faster if you parallelize them                                                         |
| Strategy 11 stays flat across depths                                           | Filter pushed into `compound.filter`; mongot evaluates it at index time, no scoring overhead                     |
| Strategy 12 is much slower than 11 at every depth                              | `$match` runs after the full text-result set leaves mongot; `$skip` then discards filtered-out docs              |
| Strategy 12 latency grows super-linearly with page depth                       | The category filter rejects ~7/8 docs, so `$skip` must walk through many more text matches to reach the page     |

## Recommendations

- **Forward navigation only** (infinite scroll, "Next" button): use
  `searchAfter` and store the last token in the page response. If you can
  cache `{page → token}` (e.g., signed URLs), prefer **strategy 5**;
  otherwise **strategy 4** is correct but pays for the depth on every
  jump.
- **Forward + backward** (Prev/Next buttons): combine **strategy 5**
  (Next) and **strategy 7** (Previous), serving both tokens in the page
  response.
- **"Page X of Y" UIs**: pair page reads (any cursor strategy) with
  **strategy 9** running in parallel for the total. Avoid **strategy 2**
  unless you specifically need the count inline.
- **"1000+ results" UIs**: **strategy 3** with a `lowerBound.threshold`
  matching what the UI actually displays.
- **Time-ordered feeds**: **strategy 6** is the cheapest and most
  predictable when results have a natural monotonic key.
- **Random deep jumps with bounded cache** (e.g., Redis can only hold
  every 10th token): **strategy 8** keeps skip cost bounded.
- **Faceted search UIs**: **strategy 10**, ideally executing the two
  queries in parallel from the application layer.
- **Filtered result sets** (category, status, tags, owner): always push
  the filter into `compound.filter` (**strategy 11**). Avoid the
  post-`$match` pattern (**strategy 12**) — it forces mongot to return
  the unfiltered text-match set and the driver/server to discard most of
  it before pagination, which compounds badly at depth.
- **Avoid `basic_skip_limit` past page 50** — **strategy 1** is included
  as a baseline so you can quantify how bad deep skip pagination becomes,
  not as a recommendation. The same applies to **strategy 12**: included
  to quantify the anti-pattern's cost, not for production use.

## Tuning knobs

Edit `pagination_strategies.CONFIG` to change:

- `search_term`, `search_paths` — what to search for
- `page_size` — page size (default 20)
- `lower_bound_threshold` — `lowerBound` count threshold (default 1000)
- `checkpoint_interval` — sparse-cache spacing for strategy 8 (default 10)
- `filter_category` — category value used by strategies 11 and 12 (default `engineering`)
- `max_time_ms` — server-side query budget (default 5s)
- `return_stored_source` — set `False` to measure the no-stored-source baseline

Edit `locustfile.PAGES_TO_TEST` to change which depths Locust samples.

## Caveats

- **Strategy 6 timestamp ties**: `range_based` uses `lt` on `createdAt`,
  so two documents sharing the same timestamp on a page boundary can be
  skipped. Production code should add a tiebreaker key (e.g.,
  `sequenceId`) — noted in code.
- **Strategy 10 runs the facet and docs queries serially** for clarity.
  Real apps should issue them in parallel (threads, `asyncio`,
  `gevent.spawn`) — the Locust number is therefore a worst case.
- **`$$SEARCH_META` is set by the prior `$search` stage** — using a
  separate `$searchMeta` query (strategies 9, 10) means two trips to
  `mongot`, but each one is much cheaper than the single combined
  count+page query.
- **Connection-pool sizing** in `locustfile.py` defaults to
  `maxPoolSize=50, minPoolSize=10`. For `-u >= 100`, raise both via
  `MONGO_MAX_POOL` / `MONGO_MIN_POOL` env vars. Rule of thumb:
  `maxPoolSize ≈ peak concurrent users × 1.2`.
