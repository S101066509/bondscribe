"""Bounded section selection for a product's server-resolved bond scope."""

import json
import re
from collections import deque
from collections.abc import Mapping
from datetime import date
from itertools import islice

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.generation.policies import PRODUCT_EVIDENCE_PROFILE
from bond_agent.rag.limits import (
    MAX_CHUNKS,
    MAX_CITATION_JSON_BYTES,
    MAX_CONTEXT_CHARS,
    MAX_PRODUCT_CITATION_JSON_BYTES,
    require_budget,
)


def _mismatch():
    return AppError(
        "PRODUCT_EVIDENCE_CONTEXT_MISMATCH",
        "產品原文上下文與所選債券或不可變引用不符，未擴大證據。",
        422,
    )


def _scope(candidate):
    # Distinct files, revisions and locations retain independent provenance,
    # including when their visible text happens to be identical.
    return tuple(
        candidate.get(key)
        for key in (
            "dataset",
            "source_document_id",
            "source_revision",
            "content_hash",
            "page_or_anchor",
        )
    )


def _context(candidate, bond):
    """Project only the bounded parent already returned by trusted RagIndex.

    This neither joins sources nor edits chunks. The original child remains
    addressable by the same immutable id and source API.
    """
    child = candidate["text"]
    require_budget("citation_text_characters", len(child), MAX_CONTEXT_CHARS)
    if candidate.get("bond_id") is not None and str(candidate["bond_id"]) != str(
        bond["id"]
    ):
        raise _mismatch()
    if bond.get("dataset") and candidate.get("dataset") != bond["dataset"]:
        raise _mismatch()
    parent = candidate.get("parent_text")
    scope = _scope(candidate)
    if parent is None or parent == "":
        # Older pure-child adapters remain usable. Without source identity,
        # dedupe only the immutable chunk id rather than unrelated evidence.
        key = (
            "child",
            scope if candidate.get("source_document_id") else candidate["id"],
            " ".join(child.split()).casefold(),
        )
        return candidate, key
    if not isinstance(parent, str):
        raise _mismatch()
    require_budget("product_context_characters", len(parent), MAX_CONTEXT_CHARS)
    if (
        not all(
            isinstance(candidate.get(key), str) and candidate[key].strip()
            for key in ("source_document_id", "page_or_anchor", "content_hash")
        )
        or candidate.get("bond_id") is None
        or candidate.get("dataset") not in {"demo", "live"}
        or candidate.get("chunk_id") != candidate["id"]
        or type(candidate.get("source_revision")) is not int
        or candidate["source_revision"] < 1
        or re.fullmatch(r"[a-f0-9]{64}", candidate["content_hash"]) is None
        or " ".join(child.split()) not in " ".join(parent.split())
    ):
        raise _mismatch()
    context_hash = digest(" ".join(parent.split()))
    return (
        {
            **candidate,
            "text": parent,
            "chunk_text": child,
            "evidence_profile": PRODUCT_EVIDENCE_PROFILE,
            "evidence_text_hash": digest(parent),
        },
        ("context", scope, context_hash),
    )


def product_evidence(rag, bond, limit=4):
    """Reuse scoped retrieval without inventing evidence for a missing section."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 4:
        raise AppError("INVALID_SEARCH_LIMIT", "產品引用數量須為1至4。", 422)
    try:
        maturity = bond["facts"]["maturity_date"]
        maturity = (
            maturity if isinstance(maturity, date) else date.fromisoformat(maturity)
        )
        bond_id = bond["id"]
        if not bond_id:
            raise ValueError("missing bond identity")
    except (KeyError, TypeError, ValueError) as error:
        raise AppError("NEEDS_DATA", "產稿需要已確認標的及到期日。", 409) from error

    queries = (f"{maturity.year:04d} redemption", "senior unsecured", "risk factors")
    chapters = []
    for query in queries:
        candidates = deque()
        for candidate in islice(rag.search(bond_id, query, limit=4), 4):
            if not isinstance(candidate, Mapping):
                continue
            identifier, text = candidate.get("id"), candidate.get("text")
            if not isinstance(identifier, str) or not identifier.strip():
                continue
            if not isinstance(text, str) or not any(char.isalnum() for char in text):
                continue
            candidates.append(candidate)
        chapters.append(candidates)

    selected, identifiers, contexts = [], set(), set()
    while len(selected) < limit and any(chapters):
        for chapter in chapters:
            while chapter:
                candidate = chapter.popleft()
                if candidate["id"] in identifiers:
                    continue
                projected, context_key = _context(candidate, bond)
                if context_key in contexts:
                    continue
                identifiers.add(candidate["id"])
                contexts.add(context_key)
                selected.append(projected)
                try:
                    size = len(json.dumps(selected, ensure_ascii=False).encode())
                except (TypeError, ValueError) as error:
                    raise _mismatch() from error
                require_budget(
                    "citation_json_bytes", size, MAX_CITATION_JSON_BYTES
                )
                break
            if len(selected) == limit:
                break
    # A short list is deliberate: automatic summaries describe only retrieved
    # originals. Never pad absent topics with invented risk text or another bond.
    return selected



def direct_translation_evidence(rag, bond, limit=10):
    """Select high-signal bond-clause contexts across core topics for small-model full translation."""
    facts = bond.get("facts") or {}
    maturity = str(facts.get("maturity_date") or "")[:4]
    coupon = str(facts.get("coupon_rate_pct") or "")
    bond_id = bond["id"]
    queries = (
        f"{maturity} {coupon} interest rate coupon payment dates maturity day count principal",
        "ranking seniority senior unsecured unsubordinated guarantee",
        f"{maturity} optional redemption make-whole par call redemption price notice",
        "use of proceeds net proceeds general corporate purposes",
        "covenants events of default merger negative pledge trustee",
        "risk factors tax withholding ratings governing law settlement",
    )
    selected, seen_ids, seen_keys = [], set(), set()
    for query in queries:
        try:
            hits = list(rag.search(bond_id, query, limit=3))
        except AppError:
            hits = []
        for candidate in hits:
            if not isinstance(candidate, Mapping):
                continue
            cid, text = candidate.get("id"), candidate.get("text")
            if not isinstance(cid, str) or not cid.strip() or cid in seen_ids:
                continue
            if not isinstance(text, str) or len(text.strip()) < 20:
                continue
            try:
                projected, key = _context(candidate, bond)
            except AppError:
                continue
            if key in seen_keys:
                continue
            seen_ids.add(cid)
            seen_keys.add(key)
            selected.append(projected)
            if len(selected) >= limit:
                return selected
    if not selected:
        return full_product_evidence(rag, bond)[:limit]
    return selected


def full_product_evidence(rag, bond):
    """Use every applicable indexed context; completeness limits fail closed."""
    result = rag.product_contexts(bond["id"])
    require_budget("product_contexts", len(result), MAX_CHUNKS)
    for item in result:
        if item.get("bond_id") is not None and str(item["bond_id"]) != str(bond["id"]):
            raise _mismatch()
        if bond.get("dataset") and item.get("dataset") != bond["dataset"]:
            raise _mismatch()
        require_budget("product_context_characters", len(item["text"]), MAX_CONTEXT_CHARS)
    require_budget("product_citation_json_bytes", len(json.dumps(result, ensure_ascii=False).encode()), MAX_PRODUCT_CITATION_JSON_BYTES)
    return result
