"""One constrained SEC projection upgrade, never a general conflict bypass."""

import json
import re
from copy import deepcopy
from uuid import UUID

from sqlalchemy.orm import Session

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.master_data.decimals import decimal_text
from bond_agent.master_data.rechecking import _context, checked_evidence
from bond_agent.master_data.terms import canonical_disclosures, terms_payload
from bond_agent.models import AuditEvent, FactSnapshot, RawFile, SourceDocument
from bond_agent.rag.parsers import parse_document

POLICY = "sec-optional-terms-1"
FIELDS = ("payment_frequency", "day_count", "seniority", "callable")
EXTENSION = "issuance_disclosures"
MAX_QUOTE = 2048


def _typed(record, fields):
    for field in fields:
        value = record.get(field)
        if field == EXTENSION:
            canonical_disclosures(value, record["currency"])
            continue
        valid = (
            isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 366
            if field == "payment_frequency"
            else isinstance(value, bool)
            if field == "callable"
            else isinstance(value, str) and 1 <= len(value) <= 200
        )
        if not valid:
            raise AppError("INVALID_FACT", "補值欄位型別不符。", 422)


def _protected():
    raise AppError(
        "TERMS_ENRICHMENT_PROTECTED",
        "既有NULL不是可確認的舊SEC自動投影；保留人工／清空／未知來源，請管理者核對。",
        409,
    )


def _lineage(service, session, token, missing):
    raw = session.get(RawFile, UUID(token["raw_record_id"]))
    if (
        raw.source != "import"
        or raw.evidence_kind != "record_projection"
        or not raw.input_raw_record_id
    ):
        _protected()
    parent = session.get(RawFile, raw.input_raw_record_id)
    if not parent or parent.dataset != service.dataset or parent.source != "sec":
        _protected()
    service.store.read(parent)
    original = json.loads(service.store.read(raw))
    if (
        not isinstance(original, dict)
        or "manual_input" in original
        or any(
            field in original
            if field == EXTENSION
            else field not in original or original[field] is not None
            for field in missing
        )
    ):
        _protected()
    return original


def prepare(service, bond_id, verified):
    from bond_agent.contracts import utcnow

    with Session(service.engine) as session, session.begin():
        bond, issuer, token = _context(service, session, bond_id, verified)
        token = {**token, "started_at": utcnow().isoformat()}
        missing = [
            field
            for field in FIELDS
            if bond.facts.get(field) is None and verified.get(field) is not None
        ]
        if verified.get(EXTENSION) is not None and bond.facts.get(EXTENSION) is None:
            if EXTENSION in bond.facts:
                _protected()
            missing.append(EXTENSION)
        _typed(verified, missing)
        if not missing:
            return {"expected": token, "fields": [], "record": None}
        original = _lineage(service, session, token, missing)
        snapshot = session.get(FactSnapshot, UUID(token["snapshot_id"]))
        record = terms_payload(bond.facts)
        record.update({field: verified[field] for field in missing})
        record["source_evidence"] = deepcopy(original.get("source_evidence", {}))
        record.update(
            bond_code=bond.code,
            issuer_code=issuer.code,
            issuer_name=issuer.name,
            issuer_country=issuer.country,
            event_type="terms",
            sequence=snapshot.sequence,
            effective_at=snapshot.effective_at.isoformat(),
        )
        operation = digest(
            [
                service.dataset,
                str(bond.id),
                POLICY,
                token["snapshot_id"],
                {f: record[f] for f in missing},
            ]
        )
        return {
            "expected": token,
            "fields": missing,
            "record": record,
            "operation": operation,
            "bond_id": str(bond.id),
            "policy": POLICY,
        }


def _short_quote(field, quote):
    if len(quote) <= MAX_QUOTE:
        return quote, "source_row"
    patterns = {
        "callable": r"\b(?:Issuer|Company|we)\b.{0,100}?\bmay\b.{0,100}?\bredeem\b(?:\s+(?:(?:the|any)\s+)?(?:\d{4}\s+(?:Fixed Rate |Floating Rate )?Notes|any series of notes|any series|notes))?",
        "payment_frequency": r"\b(?:semi[ -]?annually|quarterly|monthly|annually)\b[^.;]{0,400}[.;]",
        "day_count": r"\b(?:30E|30|Actual|Act)\s*/\s*(?:360|365)\b",
        "seniority": r"\bsenior unsecured obligations\b",
    }
    match = (
        re.search(patterns[field], quote, re.IGNORECASE) if field in patterns else None
    )
    if not match:
        raise AppError(
            "SOURCE_FIELD_EVIDENCE_BUDGET",
            "未取得有界完整欄位斷言；原始全文保留，不截斷後宣稱完整。",
            409,
        )
    return match.group(), "field_assertion"


def _proofs(service, context, input_file, evidence, fields, observed=()):
    result = {}
    with Session(service.engine) as session:
        known = {}
        for item in evidence:
            raw = session.get(RawFile, UUID(str(item["raw_record_id"])))
            doc = session.get(SourceDocument, UUID(str(item["source_document_id"])))
            if (
                raw
                and doc
                and raw.dataset == doc.dataset == service.dataset
                and str(doc.bond_id) == context["bond_id"]
                and doc.content_hash == raw.sha256
            ):
                text = " ".join(
                    " ".join(
                        p["text"]
                        for p in parse_document(service.store.read(raw), raw.media_type)
                    ).split()
                )
                known[raw.sha256] = (
                    raw,
                    {"source_document_id": str(doc.id), "source_url": doc.source_url},
                    text,
                )
        for supplied, url in observed:
            raw = session.get(RawFile, supplied.id)
            if (
                not raw
                or raw.dataset != service.dataset
                or raw.sha256 != supplied.sha256
            ):
                raise AppError(
                    "SOURCE_FIELD_EVIDENCE_INVALID", "新券欄位原始檔不符。", 409
                )
            text = " ".join(
                " ".join(
                    p["text"]
                    for p in parse_document(service.store.read(raw), raw.media_type)
                ).split()
            )
            known[raw.sha256] = (
                raw,
                {"source_document_id": None, "source_url": url},
                text,
            )
        for field in context["fields"]:
            item = fields.get(field) or {}
            reference = known.get(item.get("raw_sha256"))
            if not reference:
                raise AppError(
                    "SOURCE_FIELD_EVIDENCE_INVALID", "欄位證據缺少同券原始檔參照。", 409
                )
            raw, metadata, text = reference
            quote = " ".join(str(item.get("quote", "")).split())
            if (
                not quote
                or quote not in text
                or not item.get("anchor")
                or (context.get("bond_id") and not metadata["source_url"])
            ):
                raise AppError(
                    "SOURCE_FIELD_EVIDENCE_INVALID",
                    "欄位quote、anchor或適用來源不符。",
                    409,
                )
            quote, scope = _short_quote(field, quote)
            record = context["record"]
            result[field] = {
                "field": field,
                "quote": quote,
                "quote_scope": scope,
                "anchor": str(item["anchor"]),
                "raw_sha256": raw.sha256,
                "raw_record_id": str(raw.id),
                "input_parent_raw_record_id": str(input_file.id),
                **metadata,
                "tranche": {
                    "issuer_code": record["issuer_code"],
                    "bond_code": record["bond_code"],
                    "currency": record["currency"],
                    "coupon_type": "fixed",
                    "coupon_rate_pct": decimal_text(record["coupon_rate_pct"], 0, 100),
                    "issue_date": record["issue_date"],
                    "maturity_date": record["maturity_date"],
                },
            }
    return result


def initial_fields(service, record, input_file, fields, observed):
    selected = [key for key in FIELDS if record.get(key) is not None]
    _typed(record, selected)
    return _proofs(
        service,
        {"fields": selected, "record": record},
        input_file,
        [],
        fields,
        observed,
    )


def _disclosure_proofs(
    service, context, input_file, evidence, observation, observed=()
):
    """Pin bounded quotes individually; none of this metadata enters terms content."""
    supplied, ratings = {}, {}
    for item in observation.get("issue_ratings", []):
        key = (
            "issuance_disclosures.issue_ratings."
            + item["agency"]
            + "."
            + item["nature"]
        )
        supplied[key] = item
        ratings[key] = item
    if observation.get("offering_price"):
        supplied["issuance_disclosures.offering_price"] = observation["offering_price"]
    date = observation.get("source_evidence", {})
    if observation.get("disclosed_on"):
        supplied["issuance_disclosures.disclosed_on"] = {
            "quote": date.get("date_quote"),
            "raw_sha256": date.get("raw_sha256"),
            "anchor": "document:disclosure-date",
        }
    proofs = _proofs(
        service,
        {**context, "fields": list(supplied)},
        input_file,
        evidence,
        supplied,
        observed,
    )
    return {
        "issue_ratings": [
            {
                **proofs[key],
                "agency": ratings[key]["agency"],
                "nature": ratings[key]["nature"],
            }
            for key in sorted(ratings)
        ],
        "offering_price": proofs.get("issuance_disclosures.offering_price"),
        "disclosed_on": proofs.get("issuance_disclosures.disclosed_on"),
    }


def initial_disclosures(service, record, input_file, observation, observed):
    return _disclosure_proofs(
        service, {"record": record}, input_file, [], observation, observed
    )


def apply(service, verified, context, input_file, input_index, evidence, fields):
    if not context["fields"]:
        return {"status": "unchanged"}
    if (
        not input_file
        or input_file.dataset != service.dataset
        or input_file.source != "sec"
    ):
        _protected()
    record = dict(context["record"])
    prior = record.get("source_evidence", {})
    new_fields = [key for key in context["fields"] if key in FIELDS]
    record["source_evidence"] = {
        **prior,
        "fields": {
            **prior.get("fields", {}),
            **_proofs(
                service, {**context, "fields": new_fields}, input_file, evidence, fields
            ),
        },
        "enrichment": {
            "policy": POLICY,
            "operation": context["operation"],
            "parent_snapshot_id": context["expected"]["snapshot_id"],
        },
    }
    if EXTENSION in context["fields"]:
        record["source_evidence"][EXTENSION] = _disclosure_proofs(
            service, context, input_file, evidence, fields.get(EXTENSION) or {}
        )
    service.apply(
        record,
        input_file=input_file,
        input_index=input_index,
        enrichment_context={**context, "verified": verified, "evidence": evidence},
    )
    return {"status": "enriched", "bond_id": context["bond_id"]}


def validate(service, session, bond, issuer, record, context):
    """Called inside the original writer's issuer/bond transaction."""
    if (
        context.get("policy") != POLICY
        or record.get("event_type") != "terms"
        or str(bond.id) != context.get("bond_id")
    ):
        _protected()
    current, _, token = _context(service, session, bond.id, context["verified"])
    checked_evidence(
        service, session, current, context["expected"], context["evidence"]
    )
    snapshot_raw = session.get(RawFile, UUID(token["raw_record_id"]))
    original = json.loads(service.store.read(snapshot_raw))
    same = terms_payload(current.facts) == terms_payload(record)
    if same and original.get("source_evidence", {}).get("enrichment", {}).get(
        "operation"
    ) == context.get("operation"):
        return False
    if any(context["expected"].get(k) != v for k, v in token.items()):
        raise AppError(
            "STALE_TERMS_RECHECK", "補值期間已有新條款／人工更正，未覆寫。", 409
        )
    _lineage(service, session, token, context["fields"])
    if (
        record["sequence"] != token["sequence"]
        or any(
            record.get(k) != current.facts.get(k)
            for k in set(terms_payload(record)) | set(terms_payload(current.facts))
            if k not in context["fields"]
        )
        or any(
            (k not in FIELDS and k != EXTENSION)
            or current.facts.get(k) is not None
            or record.get(k) is None
            or (k == EXTENSION and k in current.facts)
            for k in context["fields"]
        )
    ):
        _protected()
    session.add(
        AuditEvent(
            dataset=service.dataset,
            actor_id="system-sec-discovery",
            action="terms_enriched",
            subject=context["operation"],
            detail={
                "bond_id": str(bond.id),
                "parent_snapshot_id": token["snapshot_id"],
                "sequence": token["sequence"],
                "fields": context["fields"],
                "policy": POLICY,
            },
        )
    )
    return True
