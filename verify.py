"""verify.py
------------------------------------------------------------------
Correctness check for the cursor-based Atlas Search pagination
strategies. Asserts that strategies 4, 5, 7, and 8 return the same
set of sequenceIds for each tested page (modulo sort direction).

Strategies covered:
  4. search_after_sequential  - walk page-by-page
  5. search_after_cached      - direct jump from token cache
  7. search_before_cached     - backward navigation
  8. search_after_plus_skip   - sparse cache + small $skip

Run:
  export MONGODB_URI="mongodb+srv://USER:PASS@cluster.mongodb.net"
  python verify.py                 # default pages: 1, 10, 50, 100, 500
  python verify.py 1 5 25 200      # custom pages

Exit code is 0 on success, 1 on any mismatch.
"""

import os
import sys

from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv()

from pagination_strategies import (
    build_token_cache,
    search_after_cached,
    search_after_plus_skip,
    search_after_sequential,
    search_before_cached,
)

DEFAULT_PAGES = [1, 10, 50, 100, 500]

DB_NAME = os.environ.get("DB_NAME", "search_pagination_demo")
COLLECTION_NAME = os.environ.get("COLLECTION_NAME", "articles")


def _seq_set(docs):
    return {d["sequenceId"] for d in docs if "sequenceId" in d}


def main(pages):
    uri = os.environ.get("MONGODB_URI")
    if not uri:
        print("MONGODB_URI env var must be set", file=sys.stderr)
        return 2

    # Single-threaded verification script: small pool, fail fast on issues.
    client = MongoClient(
        uri,
        appname="atlas-search-pagination-verify",
        maxPoolSize=5,
        serverSelectionTimeoutMS=5000,
        socketTimeoutMS=30000,
        connectTimeoutMS=10000,
        retryReads=True,
    )
    coll = client[DB_NAME][COLLECTION_NAME]

    max_page = max(pages)
    print(f"[setup] building token cache up to page {max_page}...")
    token_cache = build_token_cache(coll, max_page)
    after = token_cache.get("after", {})
    before = token_cache.get("before", {})
    print(f"[setup] cache ready (after={len(after)}, before={len(before)})")

    strategies = [
        ("4.searchAfterSequential", search_after_sequential),
        ("5.searchAfterCached",     search_after_cached),
        ("7.searchBeforeCached",    search_before_cached),
        ("8.searchAfterPlusSkip",   search_after_plus_skip),
    ]

    mismatches = 0
    print()
    print(f"{'page':>5}  {'strategy':<26}  {'count':>5}  {'min':>7}  {'max':>7}  status")
    print("-" * 72)

    for page in pages:
        baseline_set = None
        baseline_name = None
        page_results = []

        for name, fn in strategies:
            docs = fn(coll, page, token_cache, None)
            seq = _seq_set(docs)
            page_results.append((name, docs, seq))
            mn = min(seq) if seq else "-"
            mx = max(seq) if seq else "-"
            if baseline_set is None:
                baseline_set, baseline_name = seq, name
                status = "baseline"
            elif seq == baseline_set:
                status = "OK"
            else:
                missing = baseline_set - seq
                extra = seq - baseline_set
                status = f"MISMATCH (missing={sorted(missing)[:3]}, extra={sorted(extra)[:3]})"
                mismatches += 1
            print(f"{page:>5}  {name:<26}  {len(seq):>5}  {str(mn):>7}  {str(mx):>7}  {status}")
        print()

    client.close()

    if mismatches:
        print(f"FAIL: {mismatches} mismatch(es) across {len(pages)} page(s)")
        return 1
    print(f"PASS: all strategies agree across {len(pages)} page(s)")
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if args:
        try:
            pages = [int(a) for a in args]
        except ValueError:
            print("page arguments must be integers", file=sys.stderr)
            sys.exit(2)
    else:
        pages = DEFAULT_PAGES
    sys.exit(main(pages))
