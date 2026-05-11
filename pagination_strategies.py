"""pagination_strategies.py
------------------------------------------------------------------
Twelve Atlas Search pagination strategies as pymongo functions, used by
locustfile.py. Each strategy takes (collection, page, token_cache,
range_cache) and returns a list of documents for the requested page.

Strategies:
  1.  basic_skip_limit               - $search -> $skip -> $limit
  2.  skip_limit_total_count         - $search count:total + $facet/$$SEARCH_META
  3.  skip_limit_lower_bound         - $search count:lowerBound + $facet/$$SEARCH_META
  4.  search_after_sequential        - walk page-by-page using searchSequenceToken
  5.  search_after_cached            - direct jump using a pre-built token cache
  6.  range_based                    - keyset pagination via $search range filter
  7.  search_before_cached           - backward navigation via searchBefore token
  8.  search_after_plus_skip         - sparse token cache + small $skip (hybrid jump)
  9.  search_meta_count              - standalone $searchMeta count:total query
  10. facet_with_search_after        - paginated docs + parallel facet bucket query
  11. compound_filter_pagination     - search + compound.filter (good pattern)
  12. match_after_search_antipattern - search + post-$match (bad pattern; baseline)
"""

CONFIG = {
    "index_name": "default",
    "search_term": "mongodb",
    "search_paths": ["title", "content"],
    "page_size": 20,
    "lower_bound_threshold": 1000,
    "checkpoint_interval": 10,
    "facet_paths": {"category": "category", "tags": "tags"},
    # Category value used by strategies 11 and 12 to demonstrate the
    # filter-pushed-into-$search vs. post-$match cost difference.
    "filter_category": "engineering",
    # Server-side guard so a runaway query can't pin a pool slot indefinitely.
    "max_time_ms": 5000,
    # Opt in to stored source so projected fields are returned from the Atlas
    # Search index without a round trip to the underlying collection. Requires
    # storedSource to be configured in searchIndex.json.
    "return_stored_source": True,
}


def _text():
    return {"query": CONFIG["search_term"], "path": CONFIG["search_paths"]}


def _category_filter_clause():
    # text operator on a token-mapped path = exact-match filter, cheap because
    # filter clauses don't contribute to relevance scoring.
    return {"text": {"query": CONFIG["filter_category"], "path": "category"}}


def _search(extra):
    """Build a $search stage body merged with the shared options."""
    base = {
        "index": CONFIG["index_name"],
        "returnStoredSource": CONFIG["return_stored_source"],
    }
    base.update(extra)
    return base


def _agg(coll, pipeline):
    # No allowDiskUse: paginated $search results are bounded by $limit and
    # never spill. maxTimeMS bounds tail latency under load.
    return list(coll.aggregate(pipeline, maxTimeMS=CONFIG["max_time_ms"]))


# ---------------------------------------------------------------------------
# 1. Basic $skip / $limit
# ---------------------------------------------------------------------------
# Use when: small data sets or shallow pages only. Skip cost grows linearly
# with depth because Atlas Search must score and discard skipped documents.
def basic_skip_limit(coll, page, token_cache=None, range_cache=None):
    skip = (page - 1) * CONFIG["page_size"]
    pipeline = [
        {"$search": _search({"text": _text()})},
        {"$skip": skip},
        {"$limit": CONFIG["page_size"]},
        {"$project": {"_id": 1, "title": 1, "sequenceId": 1}},
    ]
    return _agg(coll, pipeline)


# ---------------------------------------------------------------------------
# 2. Skip/limit with exact total via $$SEARCH_META
# ---------------------------------------------------------------------------
# Use when: UI must show "page X of Y" with exact totals. count:"total" is
# accurate but the most expensive option.
def skip_limit_total_count(coll, page, token_cache=None, range_cache=None):
    skip = (page - 1) * CONFIG["page_size"]
    pipeline = [
        {"$search": _search({
            "text": _text(),
            "count": {"type": "total"},
        })},
        {"$facet": {
            "docs": [
                {"$skip": skip},
                {"$limit": CONFIG["page_size"]},
                {"$project": {"_id": 1, "title": 1, "sequenceId": 1}},
            ],
            "meta": [{"$replaceWith": "$$SEARCH_META"}, {"$limit": 1}],
        }},
    ]
    return _agg(coll, pipeline)


# ---------------------------------------------------------------------------
# 3. Skip/limit with lowerBound count
# ---------------------------------------------------------------------------
# Use when: an approximate "1000+ results" indicator is good enough. Much
# cheaper than total above the configured threshold.
def skip_limit_lower_bound(coll, page, token_cache=None, range_cache=None):
    skip = (page - 1) * CONFIG["page_size"]
    pipeline = [
        {"$search": _search({
            "text": _text(),
            "count": {"type": "lowerBound",
                      "threshold": CONFIG["lower_bound_threshold"]},
        })},
        {"$facet": {
            "docs": [
                {"$skip": skip},
                {"$limit": CONFIG["page_size"]},
                {"$project": {"_id": 1, "title": 1, "sequenceId": 1}},
            ],
            "meta": [{"$replaceWith": "$$SEARCH_META"}, {"$limit": 1}],
        }},
    ]
    return _agg(coll, pipeline)


# ---------------------------------------------------------------------------
# 4. searchAfter token, sequential traversal
# ---------------------------------------------------------------------------
# Use when: forward-only navigation (infinite scroll, Next button). Each page
# is O(pageSize), but jumping straight to page N requires walking 1..N-1.
def search_after_sequential(coll, page, token_cache=None, range_cache=None):
    token = None
    results = []
    for _ in range(page):
        extra = {"text": _text(), "sort": {"sequenceId": 1}}
        if token is not None:
            extra["searchAfter"] = token
        pipeline = [
            {"$search": _search(extra)},
            {"$limit": CONFIG["page_size"]},
            {"$project": {
                "_id": 1, "title": 1, "sequenceId": 1,
                "paginationToken": {"$meta": "searchSequenceToken"},
            }},
        ]
        results = _agg(coll, pipeline)
        if not results:
            break
        token = results[-1]["paginationToken"]
    return results


# ---------------------------------------------------------------------------
# 5. searchAfter with pre-cached tokens
# ---------------------------------------------------------------------------
# Use when: tokens for page boundaries are stored in a cache (Redis, app
# state, signed URLs). O(pageSize) at any depth.
def search_after_cached(coll, page, token_cache=None, range_cache=None):
    token = (token_cache or {}).get("after", {}).get(page)
    extra = {"text": _text(), "sort": {"sequenceId": 1}}
    if token is not None:
        extra["searchAfter"] = token
    pipeline = [
        {"$search": _search(extra)},
        {"$limit": CONFIG["page_size"]},
        {"$project": {
            "_id": 1, "title": 1, "sequenceId": 1,
            "paginationToken": {"$meta": "searchSequenceToken"},
        }},
    ]
    return _agg(coll, pipeline)



# ---------------------------------------------------------------------------
# 6. Range-based pagination (keyset on createdAt)
# ---------------------------------------------------------------------------
# Use when: results have a natural monotonic key (timestamp, sequence) and
# the UI sorts by that key. O(pageSize) at any depth.
def range_based(coll, page, token_cache=None, range_cache=None):
    # Caveat: documents sharing the cutoff timestamp on the page boundary may
    # be skipped because we use lt (not lte). Add a secondary tiebreaker key
    # (e.g., sequenceId) in production schemas to avoid the gap.
    cutoff = (range_cache or {}).get(page)
    # Avoid wrapping in compound when no filter is needed: a single-clause
    # compound is redundant work for mongot to evaluate.
    if cutoff is None:
        extra = {"text": _text(), "sort": {"createdAt": -1}}
    else:
        extra = {
            "compound": {
                "must": [{"text": _text()}],
                "filter": [{"range": {"path": "createdAt", "lt": cutoff}}],
            },
            "sort": {"createdAt": -1},
        }
    pipeline = [
        {"$search": _search(extra)},
        {"$limit": CONFIG["page_size"]},
        {"$project": {"_id": 1, "title": 1, "sequenceId": 1, "createdAt": 1}},
    ]
    return _agg(coll, pipeline)


# ---------------------------------------------------------------------------
# 7. searchBefore with pre-cached tokens (backward navigation)
# ---------------------------------------------------------------------------
# Use when: a UI supports a "Previous" button. Uses the cached token of the
# first document of page (p+1) to fetch page p in reverse. Atlas returns the
# slice in descending sort order, so callers reverse it to restore ascending.
def search_before_cached(coll, page, token_cache=None, range_cache=None):
    before = (token_cache or {}).get("before", {}).get(page)
    extra = {"text": _text(), "sort": {"sequenceId": 1}}
    if before is not None:
        extra["searchBefore"] = before
    pipeline = [
        {"$search": _search(extra)},
        {"$limit": CONFIG["page_size"]},
        {"$project": {"_id": 1, "title": 1, "sequenceId": 1}},
    ]
    docs = _agg(coll, pipeline)
    if before is not None:
        docs.reverse()
    return docs


# ---------------------------------------------------------------------------
# 8. searchAfter + $skip (sparse cache hybrid jump)
# ---------------------------------------------------------------------------
# Use when: only a sparse set of checkpoint tokens is cached (every Nth
# page). Snap to the nearest checkpoint at or before the target, then $skip
# the remainder. Skip cost is bounded by checkpoint_interval * pageSize.
def search_after_plus_skip(coll, page, token_cache=None, range_cache=None):
    interval = CONFIG["checkpoint_interval"]
    checkpoint = ((page - 1) // interval) * interval + 1
    extra_pages = page - checkpoint
    after = (token_cache or {}).get("after", {}).get(checkpoint)
    extra = {"text": _text(), "sort": {"sequenceId": 1}}
    if after is not None:
        extra["searchAfter"] = after
    pipeline = [
        {"$search": _search(extra)},
        {"$skip": extra_pages * CONFIG["page_size"]},
        {"$limit": CONFIG["page_size"]},
        {"$project": {"_id": 1, "title": 1, "sequenceId": 1}},
    ]
    return _agg(coll, pipeline)


# ---------------------------------------------------------------------------
# 9. Standalone $searchMeta count
# ---------------------------------------------------------------------------
# Use when: pagination cursor and total count are computed in parallel. The
# main page is fetched with searchAfter (no inline count); a second
# $searchMeta query returns just the total. Measures count cost in isolation.
def search_meta_count(coll, page, token_cache=None, range_cache=None):
    pipeline = [
        {"$searchMeta": {
            "index": CONFIG["index_name"],
            "text": _text(),
            "count": {"type": "total"},
        }},
    ]
    return _agg(coll, pipeline)


# ---------------------------------------------------------------------------
# 10. Faceted search with searchAfter pagination (two-query pattern)
# ---------------------------------------------------------------------------
# Use when: the UI shows facet bucket counts alongside paginated results.
# searchAfter/searchBefore can't be combined with the facet collector, so
# the docs recommend two queries: $searchMeta for facets, $search for docs.
def facet_with_search_after(coll, page, token_cache=None, range_cache=None):
    # $searchMeta does not accept returnStoredSource (no documents returned).
    after = (token_cache or {}).get("after", {}).get(page)
    facet_pipeline = [
        {"$searchMeta": {
            "index": CONFIG["index_name"],
            "facet": {
                "operator": {"text": _text()},
                "facets": {
                    "categoryFacet": {
                        "type": "string",
                        "path": CONFIG["facet_paths"]["category"],
                    },
                    "tagsFacet": {
                        "type": "string",
                        "path": CONFIG["facet_paths"]["tags"],
                    },
                },
            },
        }},
    ]
    docs_extra = {"text": _text(), "sort": {"sequenceId": 1}}
    if after is not None:
        docs_extra["searchAfter"] = after
    docs_pipeline = [
        {"$search": _search(docs_extra)},
        {"$limit": CONFIG["page_size"]},
        {"$project": {"_id": 1, "title": 1, "sequenceId": 1}},
    ]
    facets = _agg(coll, facet_pipeline)
    docs = _agg(coll, docs_pipeline)
    return docs + facets


# ---------------------------------------------------------------------------
# 11. Search + compound.filter (good pattern)
# ---------------------------------------------------------------------------
# Use when: results must be filtered by an indexed field (category, tags,
# status). Pushing the filter into compound.filter lets mongot skip docs
# at index time and avoids scoring filter clauses, which is significantly
# cheaper than a post-$search $match stage (see strategy 12 for the cost).
def compound_filter_pagination(coll, page, token_cache=None, range_cache=None):
    after = (token_cache or {}).get("filtered_after", {}).get(page)
    extra = {
        "compound": {
            "must": [{"text": _text()}],
            "filter": [_category_filter_clause()],
        },
        "sort": {"sequenceId": 1},
    }
    if after is not None:
        extra["searchAfter"] = after
    pipeline = [
        {"$search": _search(extra)},
        {"$limit": CONFIG["page_size"]},
        {"$project": {
            "_id": 1, "title": 1, "sequenceId": 1, "category": 1,
            "paginationToken": {"$meta": "searchSequenceToken"},
        }},
    ]
    return _agg(coll, pipeline)


# ---------------------------------------------------------------------------
# 12. $search + post-$match (anti-pattern, baseline)
# ---------------------------------------------------------------------------
# Anti-pattern from the docs: filter is applied AFTER $search, so mongot
# must materialize every text-matching document and the driver discards
# the non-matching ones before $skip even runs. Included as a baseline so
# the benchmark numerically demonstrates the cost vs. strategy 11. Do not
# use in production.
def match_after_search_antipattern(coll, page, token_cache=None, range_cache=None):
    skip = (page - 1) * CONFIG["page_size"]
    pipeline = [
        {"$search": _search({"text": _text()})},
        {"$match": {"category": CONFIG["filter_category"]}},
        {"$skip": skip},
        {"$limit": CONFIG["page_size"]},
        {"$project": {"_id": 1, "title": 1, "sequenceId": 1, "category": 1}},
    ]
    return _agg(coll, pipeline)


# ---------------------------------------------------------------------------
# Cache builders (run once at test_start; not measured by Locust)
# ---------------------------------------------------------------------------
def build_token_cache(coll, max_page):
    """Build a unified searchAfter / searchBefore token cache.

    Returns:
        {"after":  {page -> token to pass as searchAfter to fetch <page>},
         "before": {page -> token to pass as searchBefore to fetch <page>}}

    after[p] is the searchSequenceToken of the *last* document of page p-1.
    before[p] is the searchSequenceToken of the *first* document of page p+1.
    Walking max_page+1 pages once captures both directions in a single pass.
    """
    after = {1: None}
    before = {}
    first_tokens = {}
    token = None
    for p in range(1, max_page + 2):
        extra = {"text": _text(), "sort": {"sequenceId": 1}}
        if token is not None:
            extra["searchAfter"] = token
        pipeline = [
            {"$search": _search(extra)},
            {"$limit": CONFIG["page_size"]},
            {"$project": {"_id": 0,
                          "paginationToken": {"$meta": "searchSequenceToken"}}},
        ]
        docs = _agg(coll, pipeline)
        if not docs:
            break
        first_tokens[p] = docs[0]["paginationToken"]
        token = docs[-1]["paginationToken"]
        if p + 1 <= max_page:
            after[p + 1] = token
    for p, tok in first_tokens.items():
        if p > 1 and (p - 1) <= max_page:
            before[p - 1] = tok
    return {"after": after, "before": before}


def build_range_cache(coll, max_page):
    """Populate {page -> createdAt cutoff} up to max_page."""
    cache = {1: None}
    cutoff = None
    for p in range(1, max_page):
        compound = {"must": [{"text": _text()}]}
        if cutoff is not None:
            compound["filter"] = [{"range": {"path": "createdAt", "lt": cutoff}}]
        pipeline = [
            {"$search": _search({
                "compound": compound,
                "sort": {"createdAt": -1},
            })},
            {"$limit": CONFIG["page_size"]},
            {"$project": {"_id": 0, "createdAt": 1}},
        ]
        docs = _agg(coll, pipeline)
        if not docs:
            break
        cutoff = docs[-1]["createdAt"]
        cache[p + 1] = cutoff
    return cache


def build_filter_token_cache(coll, max_page):
    """Populate {page -> searchAfter token} for the filtered query used by
    strategy 11 (search + compound.filter on category). The pipeline mirrors
    compound_filter_pagination so cached tokens can be applied directly."""
    cache = {1: None}
    token = None
    for p in range(1, max_page):
        extra = {
            "compound": {
                "must": [{"text": _text()}],
                "filter": [_category_filter_clause()],
            },
            "sort": {"sequenceId": 1},
        }
        if token is not None:
            extra["searchAfter"] = token
        pipeline = [
            {"$search": _search(extra)},
            {"$limit": CONFIG["page_size"]},
            {"$project": {"_id": 0,
                          "paginationToken": {"$meta": "searchSequenceToken"}}},
        ]
        docs = _agg(coll, pipeline)
        if not docs:
            break
        token = docs[-1]["paginationToken"]
        cache[p + 1] = token
    return cache
