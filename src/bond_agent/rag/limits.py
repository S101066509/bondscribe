"""PoC source budgets; exceeding a completeness budget is an error, not truncation."""

from bond_agent.errors import AppError

MAX_RAW_BYTES = 20 * 1024 * 1024
MAX_PARSED_CHARS = 500_000
MAX_PAGES = 200
MAX_CHUNKS = 512
MAX_CONTEXT_CHARS = 2048
MAX_CITATIONS = 8
MAX_CITATION_JSON_BYTES = 256 * 1024
# A full report processes all contexts in separately bounded model batches.
MAX_PRODUCT_CITATION_JSON_BYTES = MAX_CHUNKS * (MAX_CONTEXT_CHARS + 2048)
CHUNKING_VERSION = "bounded-context-5-visible-sec"
PACKED_CHUNKING_VERSION = "bounded-context-6-packed-sections-1"


def require_budget(metric, actual, limit):
    if actual > limit:
        raise AppError(
            "SOURCE_BUDGET_EXCEEDED",
            "原文超過本版解析或索引預算，未建立完整索引。",
            422,
            {"metric": metric, "actual": actual, "limit": limit},
        )


def excerpt(parent, child):
    if len(parent) <= MAX_CONTEXT_CHARS:
        return parent
    location = max(0, parent.find(child))
    start = max(0, location - (MAX_CONTEXT_CHARS - len(child)) // 2)
    return parent[start : start + MAX_CONTEXT_CHARS]
