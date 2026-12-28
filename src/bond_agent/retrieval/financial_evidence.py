"""Narrow public finance projections; embedded source pointers are never authority."""

import json
import re
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select

from bond_agent.errors import AppError
from bond_agent.ingestion.sec import SecEdgarProvider
from bond_agent.ingestion.storage import RawStore
from bond_agent.master_data.decimals import decimal_text
from bond_agent.master_data.service import TERMS
from bond_agent.models import Bond, Issuer, RawFile, SourceDocument
from bond_agent.rag.limits import (
    MAX_CITATION_JSON_BYTES,
    MAX_CITATIONS,
    MAX_CONTEXT_CHARS,
    require_budget,
)
from bond_agent.rag.parsers import parse_document

FIELD_QUOTES = ("payment_frequency", "day_count", "seniority", "callable")


def financial_facts(content, group):
    keys = (
        TERMS
        if group == "terms"
        else ("agency", "rating", "scale", "status", "rating_effective_at")
        if group in {"issue_rating", "issuer_rating"}
        else ("price_per_100", "currency", "as_of", "yield_pct")
    )
    result = {key: content[key] for key in keys if key in content}
    if group == "terms" and "issuance_disclosures" in content:
        disclosure = content["issuance_disclosures"]
        if isinstance(disclosure, dict):
            result["issuance_disclosures"] = {
                key: disclosure[key]
                for key in ("schema_version", "disclosed_on", "as_of_kind")
                if key in disclosure
            }
            result["issuance_disclosures"]["issue_ratings"] = [
                {
                    key: rating[key]
                    for key in (
                        "agency",
                        "rating",
                        "outlook",
                        "nature",
                        "rating_effective_at",
                    )
                    if key in rating
                }
                for rating in disclosure.get("issue_ratings", [])
                if isinstance(rating, dict)
            ]
            price = disclosure.get("offering_price")
            result["issuance_disclosures"]["offering_price"] = (
                {
                    key: price[key]
                    for key in ("price_pct_of_par", "currency", "quote_type")
                    if key in price
                }
                if isinstance(price, dict)
                else None
            )
        else:
            result["issuance_disclosures"] = None
    return result


def _pricing_proofs(data, media_type, facts):
    from bond_agent.automation.extraction import candidates
    from bond_agent.master_data.terms import disclosure_values

    selected = [
        row
        for row in candidates(data, media_type)
        if all(
            row.get(key) == facts.get(key)
            for key in ("currency", "coupon_type", "issue_date", "maturity_date")
        )
        and row.get("coupon_rate_pct") is not None
        and Decimal(row["coupon_rate_pct"]) == Decimal(facts["coupon_rate_pct"])
    ]
    if len(selected) != 1:
        return {}
    row = selected[0]
    result = {
        field: proof
        for field, proof in row["evidence"]["fields"].items()
        if field in FIELD_QUOTES and row.get(field) == facts.get(field)
    }
    observation = row.get("issuance_disclosures")
    try:
        normalized = disclosure_values(observation, facts.get("currency"))
    except (ValueError, TypeError):
        return result
    current = facts.get("issuance_disclosures")
    if not normalized or not isinstance(current, dict):
        return result
    if normalized["offering_price"] == current.get(
        "offering_price"
    ) and observation.get("offering_price"):
        result["issuance_disclosures.offering_price"] = observation["offering_price"]
    for rating in normalized["issue_ratings"]:
        if rating not in current.get("issue_ratings", []):
            continue
        rich = next(
            item
            for item in observation["issue_ratings"]
            if item["agency"] == rating["agency"] and item["nature"] == rating["nature"]
        )
        result[
            "issuance_disclosures.issue_ratings."
            + rating["agency"]
            + "."
            + rating["nature"]
        ] = rich
    return result


def _html_proofs(data, media_type, facts, issuer_name=None, parent_source=None):
    result = _pricing_proofs(data, media_type, facts)
    if issuer_name:
        from bond_agent.automation.extraction import supplement_fields

        observation = supplement_fields(facts, data, media_type, issuer_name=issuer_name)
        for field, value in observation["fields"].items():
            if field in FIELD_QUOTES and value == facts.get(field):
                result[field] = observation["evidence"][field]
    if parent_source and facts.get("seniority") is not None:
        from bond_agent.automation.extraction import candidates, closing_seniority

        parent_data, parent_media_type = parent_source
        selected = [
            row
            for row in candidates(parent_data, parent_media_type)
            if all(
                row.get(key) == facts.get(key)
                for key in ("currency", "coupon_type", "issue_date", "maturity_date")
            )
            and row.get("coupon_rate_pct") is not None
            and Decimal(row["coupon_rate_pct"]) == Decimal(facts["coupon_rate_pct"])
        ]
        if len(selected) == 1:
            proof = closing_seniority(selected[0], data, media_type)
            if proof and proof["value"] == facts["seniority"]:
                result["seniority"] = proof
    return result


def _anchor(anchor, text, field, quote, value, html_proofs):
    if (
        anchor == "document:disclosure-date"
        and field == "issuance_disclosures.disclosed_on"
    ):
        from bond_agent.automation.extraction import dates

        return value in {date for _, date in dates(quote)}
    supplement = re.fullmatch(r"html:supplement:([a-z_]+):(\d+)-(\d+)", anchor)
    if supplement:
        expected = html_proofs.get(field)
        return bool(
            supplement[1] == field
            and expected
            and expected.get("anchor") == anchor
            and quote == expected.get("quote")
            and 0 <= int(supplement[2]) < int(supplement[3]) <= len(text)
            and quote in text[int(supplement[2]) : int(supplement[3])]
        )
    table = re.fullmatch(r"html:table:(\d+)/row:(\d+)", anchor)
    if table:
        expected = html_proofs.get(field)
        return bool(
            expected
            and expected.get("anchor") == anchor
            and quote in expected.get("quote", "")
        )
    position = re.fullmatch(r"document:chars:(\d+)-(\d+)", anchor)
    expected = html_proofs.get(field)
    if not position or not expected or expected.get("anchor") != anchor:
        return False
    from bond_agent.master_data.enrichment import _short_quote

    try:
        assertion, _ = _short_quote(field, expected["quote"])
    except (KeyError, AppError):
        return False
    return bool(
        quote == assertion
        and 0 <= int(position[1]) < int(position[2]) <= len(text)
        and quote in text[int(position[1]) : int(position[2])]
    )


def _quote_entries(projection, facts):
    evidence = projection.get("source_evidence", {})
    if not isinstance(evidence, dict):
        return []
    supplied = evidence.get("fields", {})
    result = [
        (field, facts[field], supplied.get(field))
        for field in FIELD_QUOTES
        if isinstance(supplied, dict) and facts.get(field) is not None
    ]
    disclosure = financial_facts(facts, "terms").get("issuance_disclosures")
    proofs = evidence.get("issuance_disclosures")
    if not isinstance(disclosure, dict) or not isinstance(proofs, dict):
        return result
    for rating in disclosure.get("issue_ratings", []):
        proof = next(
            (
                item
                for item in proofs.get("issue_ratings", [])
                if isinstance(item, dict)
                and item.get("agency") == rating.get("agency")
                and item.get("nature") == rating.get("nature")
            ),
            None,
        )
        field = (
            "issuance_disclosures.issue_ratings."
            + rating["agency"]
            + "."
            + rating["nature"]
        )
        result.append((field, rating, proof))
    for field in ("offering_price", "disclosed_on"):
        if disclosure.get(field) is not None:
            result.append(
                ("issuance_disclosures." + field, disclosure[field], proofs.get(field))
            )
    return result


def financial_quotes(session, settings, bond_id, pinned):
    """Read only a verified projection's same-bond SEC fields, including closing proof."""
    if pinned["group"] != "terms":
        return []
    store = RawStore(session.bind, settings.resolved_data_dir)
    bond = session.get(Bond, UUID(str(bond_id)))
    projection_raw = session.get(RawFile, UUID(pinned["raw_record_id"]))
    if (
        not bond
        or bond.dataset != settings.data_mode
        or not projection_raw
        or projection_raw.dataset != settings.data_mode
        or projection_raw.evidence_kind != "record_projection"
        or projection_raw.source != "import"
        or not projection_raw.input_raw_record_id
    ):
        return []
    parent = session.get(RawFile, projection_raw.input_raw_record_id)
    if not parent or parent.dataset != settings.data_mode or parent.source != "sec":
        return []
    try:
        parent_data = store.read(parent)
        projection = json.loads(pinned["text"])
    except (OSError, ValueError, AppError):
        return []
    if not isinstance(projection, dict) or "manual_input" in projection:
        return []
    facts = pinned["facts"]
    try:
        original_coupon = decimal_text(projection.get("coupon_rate_pct"), 0, 100)
        fact_coupon = decimal_text(facts.get("coupon_rate_pct"), 0, 100)
        if original_coupon != fact_coupon or any(
            projection.get(key) != facts.get(key)
            for key in TERMS
            if key != "coupon_rate_pct"
        ):
            return []
    except (ValueError, TypeError, ArithmeticError):
        return []
    issuer = session.get(Issuer, bond.issuer_id)
    expected = {
        "issuer_code": issuer.code,
        "bond_code": bond.code,
        **{
            key: facts.get(key)
            for key in (
                "currency",
                "coupon_type",
                "coupon_rate_pct",
                "issue_date",
                "maturity_date",
            )
        },
    }
    result, parsed = [], {}
    for field, value, proof in _quote_entries(projection, facts):
        if not isinstance(proof, dict):
            continue
        try:
            if (
                proof.get("field") != field
                or proof.get("input_parent_raw_record_id") != str(parent.id)
                or proof.get("tranche") != expected
            ):
                continue
            raw = session.get(RawFile, UUID(proof["raw_record_id"]))
            if (
                not raw
                or raw.dataset != settings.data_mode
                or raw.source != "sec"
                or raw.sha256 != proof["raw_sha256"]
            ):
                continue
            url = proof["source_url"]
            SecEdgarProvider.check_url(url)
            query = (
                select(SourceDocument)
                .join(RawFile, SourceDocument.raw_record_id == RawFile.id)
                .where(
                    SourceDocument.dataset == settings.data_mode,
                    SourceDocument.bond_id == bond.id,
                    SourceDocument.source_url == url,
                    SourceDocument.content_hash == raw.sha256,
                    RawFile.dataset == settings.data_mode,
                    RawFile.source == "sec",
                    RawFile.sha256 == raw.sha256,
                )
            )
            if proof.get("source_document_id"):
                query = query.where(
                    SourceDocument.id == UUID(proof["source_document_id"])
                )
            document = session.scalar(
                query.order_by(SourceDocument.revision.desc()).limit(1)
            )
            if not document:
                continue
            store.read(session.get(RawFile, document.raw_record_id))
            if raw.id not in parsed:
                data = store.read(raw)
                text = " ".join(
                    " ".join(
                        p["text"] for p in parse_document(data, raw.media_type)
                    ).split()
                )
                parsed[raw.id] = {"data": data, "text": text, "html_proofs": None}
            cached = parsed[raw.id]
            data, text = cached["data"], cached["text"]
            quote, anchor = proof["quote"], proof["anchor"]
            require_budget("financial_quote_characters", len(quote), MAX_CONTEXT_CHARS)
            if (
                (
                    re.fullmatch(r"html:table:\d+/row:\d+", anchor)
                    or re.fullmatch(r"html:supplement:[a-z_]+:\d+-\d+", anchor)
                    or re.fullmatch(r"document:chars:\d+-\d+", anchor)
                )
                and cached["html_proofs"] is None
            ):
                cached["html_proofs"] = _html_proofs(
                    data,
                    raw.media_type,
                    facts,
                    issuer.name,
                    (parent_data, parent.media_type),
                )
            if (
                not quote
                or quote != " ".join(quote.split())
                or quote not in text
                or not _anchor(
                    anchor, text, field, quote, value, cached["html_proofs"] or {}
                )
            ):
                continue
            result.append(
                {
                    "field": field,
                    "value": value,
                    "quote": quote,
                    "anchor": anchor,
                    "source_url": url,
                    "source_href": "/api/public/source-documents/" + str(document.id),
                    "raw_sha256": raw.sha256,
                }
            )
        except AppError as error:
            if error.code == "SOURCE_BUDGET_EXCEEDED":
                raise
        except (KeyError, ValueError, TypeError, OSError):
            continue
    require_budget("financial_quote_count", len(result), MAX_CITATIONS)
    require_budget(
        "financial_quote_json_bytes",
        len(json.dumps(result, ensure_ascii=False).encode()),
        MAX_CITATION_JSON_BYTES,
    )
    return result


def public_fact_source(session, settings, bond_id, pinned):
    approved = (
        "id",
        "snapshot_id",
        "raw_record_id",
        "group",
        "title",
        "content_hash",
        "fact_content_hash",
        "effective_at",
        "observed_at",
        "source_revision",
        "page_or_anchor",
        "created_at",
        "source_url",
        "is_current",
        "version_kind",
        "evidence_kind",
        "input_record_index",
    )
    facts = financial_facts(pinned["facts"], pinned["group"])
    financial = json.dumps(facts, ensure_ascii=False)
    return {
        **{key: pinned[key] for key in approved if key in pinned},
        "facts": facts,
        "text": financial,
        "parent_text": financial,
        "financial_quotes": financial_quotes(session, settings, bond_id, pinned),
        "evidence_notice": "顯示當時已核對的金融事實及已驗證的原文摘錄；原始匯入紀錄由管理者保管。",
    }
