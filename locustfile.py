"""locustfile.py
------------------------------------------------------------------
Locust load test for the ten Atlas Search pagination strategies in
pagination_strategies.py.

Setup:
  pip install -r requirements.txt
  export MONGODB_URI="mongodb+srv://USER:PASS@cluster.mongodb.net"
  # optional overrides:
  export DB_NAME=search_pagination_demo
  export COLLECTION_NAME=articles
  export MONGO_MAX_POOL=50
  export MONGO_MIN_POOL=10

Run (headless, 10 users, 2-min run, CSV output):
  locust -f locustfile.py --headless -u 10 -r 2 -t 2m \
         --host atlas --csv results

Run (web UI on :8089):
  locust -f locustfile.py --host atlas

Each task issues a single paginated query against MongoDB Atlas Search
using one of the ten strategies and reports the timing through the
standard Locust request events. Stats are bucketed by
"<strategy> | page=<n>" so the summary table shows depth-vs-strategy
behavior at a glance.
"""

import os
import random
import time

from dotenv import load_dotenv
from locust import User, between, events, task
from pymongo import MongoClient

# Load .env from the workspace root so MONGODB_URI and friends are available
# in os.environ before the rest of the module reads them.
load_dotenv()

from pagination_strategies import (
    basic_skip_limit,
    skip_limit_total_count,
    skip_limit_lower_bound,
    search_after_sequential,
    search_after_cached,
    range_based,
    search_before_cached,
    search_after_plus_skip,
    search_meta_count,
    facet_with_search_after,
    compound_filter_pagination,
    match_after_search_antipattern,
    build_token_cache,
    build_range_cache,
    build_filter_token_cache,
)

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------
PAGES_TO_TEST = [1, 10, 50, 100, 500]

MONGODB_URI = os.environ.get("MONGODB_URI")
DB_NAME = os.environ.get("DB_NAME", "search_pagination_demo")
COLLECTION_NAME = os.environ.get("COLLECTION_NAME", "articles")

# MongoClient pool sizing for a Locust load-test workload (bursty, gevent-
# driven). Defaults are tuned for the typical -u 10..50 range; override via
# env vars when running larger fleets. See the README for the rationale and
# a simple sizing rule of thumb.
MAX_POOL_SIZE = int(os.environ.get("MONGO_MAX_POOL", "50"))
MIN_POOL_SIZE = int(os.environ.get("MONGO_MIN_POOL", "10"))

# Process-level singletons. PyMongo's MongoClient is thread-safe (and works
# with Locust's gevent loop), so sharing one client per worker process is the
# documented pattern. Initialize lazily so workers in distributed mode still
# build their own client on first use.
_client = None
_token_cache = None
_range_cache = None


def get_collection():
    global _client
    if _client is None:
        if not MONGODB_URI:
            raise RuntimeError(
                "MONGODB_URI env var must be set to a MongoDB connection string."
            )
        _client = MongoClient(
            MONGODB_URI,
            appname="atlas-search-pagination-bench",
            # Pool sized to expected concurrent virtual users with headroom.
            maxPoolSize=MAX_POOL_SIZE,
            # Pre-warm so first-page measurements don't include TCP+TLS+auth.
            minPoolSize=MIN_POOL_SIZE,
            # Fail fast on a missing primary instead of stalling the test.
            serverSelectionTimeoutMS=5000,
            # Atlas Search queries are sub-second; cap any runaway socket.
            socketTimeoutMS=30000,
            connectTimeoutMS=10000,
            # Bound queueing under saturation so percentiles stay meaningful.
            waitQueueTimeoutMS=5000,
            # Long-running test; keep idle connections around between bursts.
            maxIdleTimeMS=300000,
            # Cheap on-the-wire compression for response bodies.
            compressors="snappy,zlib",
            retryReads=True,
        )
    return _client[DB_NAME][COLLECTION_NAME]


def _prewarm_pool(coll):
    """Fire MIN_POOL_SIZE pings in parallel so the pool is hot before traffic."""
    import gevent
    def _ping():
        coll.database.command("ping")
    greenlets = [gevent.spawn(_ping) for _ in range(MIN_POOL_SIZE)]
    gevent.joinall(greenlets, timeout=10)


# -----------------------------------------------------------------------------
# Lifecycle: build caches once per worker process before traffic starts
# -----------------------------------------------------------------------------
@events.test_start.add_listener
def on_test_start(environment, **kwargs):
    global _token_cache, _range_cache
    coll = get_collection()
    print(f"[setup] pre-warming connection pool (min={MIN_POOL_SIZE}, "
          f"max={MAX_POOL_SIZE})...")
    _prewarm_pool(coll)
    max_page = max(PAGES_TO_TEST)
    print(f"[setup] building searchAfter token cache up to page {max_page}...")
    _token_cache = build_token_cache(coll, max_page)
    print(f"[setup] building createdAt range cache up to page {max_page}...")
    _range_cache = build_range_cache(coll, max_page)
    print(f"[setup] building filtered token cache (category filter) "
          f"up to page {max_page}...")
    _token_cache["filtered_after"] = build_filter_token_cache(coll, max_page)
    print(f"[setup] caches ready (after={len(_token_cache.get('after', {}))}, "
          f"before={len(_token_cache.get('before', {}))}, "
          f"filtered_after={len(_token_cache.get('filtered_after', {}))}, "
          f"ranges={len(_range_cache)}); benchmark starting")


@events.test_stop.add_listener
def on_test_stop(environment, **kwargs):
    global _client
    if _client is not None:
        _client.close()
        _client = None


# -----------------------------------------------------------------------------
# Request firing helper - converts a strategy call into a Locust event
# -----------------------------------------------------------------------------
def _fire(name, fn):
    page = random.choice(PAGES_TO_TEST)
    coll = get_collection()
    start = time.perf_counter()
    exception = None
    length = 0
    try:
        out = fn(coll, page, _token_cache, _range_cache)
        length = len(out) if hasattr(out, "__len__") else 0
    except Exception as exc:  # caught & reported through Locust's stats
        exception = exc
    elapsed_ms = (time.perf_counter() - start) * 1000
    events.request.fire(
        request_type="MONGO",
        name=f"{name} | page={page:>3}",
        response_time=elapsed_ms,
        response_length=length,
        exception=exception,
        context={},
    )


# -----------------------------------------------------------------------------
# User class - one task per pagination strategy
# -----------------------------------------------------------------------------
class AtlasSearchPaginationUser(User):
    """A virtual user issues one paginated $search per task.

    Tasks are weighted equally; adjust @task(weight=N) to bias the mix.
    Page index is chosen uniformly from PAGES_TO_TEST so the Locust stats
    table breaks down each strategy across the configured page depths.
    """

    wait_time = between(0.1, 0.5)

    @task
    def basic_skip_limit(self):
        _fire("1.basicSkipLimit", basic_skip_limit)

    @task
    def skip_limit_total_count(self):
        _fire("2.skipLimitTotalCount", skip_limit_total_count)

    @task
    def skip_limit_lower_bound(self):
        _fire("3.skipLimitLowerBound", skip_limit_lower_bound)

    @task
    def search_after_sequential(self):
        _fire("4.searchAfterSequential", search_after_sequential)

    @task
    def search_after_cached(self):
        _fire("5.searchAfterCached", search_after_cached)

    @task
    def range_based(self):
        _fire("6.rangeBased", range_based)

    @task
    def search_before_cached(self):
        _fire("7.searchBeforeCached", search_before_cached)

    @task
    def search_after_plus_skip(self):
        _fire("8.searchAfterPlusSkip", search_after_plus_skip)

    @task
    def search_meta_count(self):
        _fire("9.searchMetaCount", search_meta_count)

    @task
    def facet_with_search_after(self):
        _fire("10.facetWithSearchAfter", facet_with_search_after)

    @task
    def compound_filter_pagination(self):
        _fire("11.compoundFilterPagination", compound_filter_pagination)

    @task
    def match_after_search_antipattern(self):
        _fire("12.matchAfterSearch (anti)", match_after_search_antipattern)
