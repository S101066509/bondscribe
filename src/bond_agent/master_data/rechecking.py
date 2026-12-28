"""Re-attest an unchanged terms version against newly checked immutable sources."""

import json
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.freshness import CORE_GROUPS, group_checks
from bond_agent.master_data.decimals import decimal_text
from bond_agent.master_data.evidence import references
from bond_agent.master_data.terms import canonical_disclosures, terms_payload
from bond_agent.models import (
    AuditEvent,
    Bond,
    FactSnapshot,
    Issuer,
    RawFile,
    SourceDocument,
    SourcePolicy,
)
from bond_agent.rag.sources import applicable


def _context(service, session, bond_id, verified):
    initial = session.get(Bond, UUID(str(bond_id)))
    if not initial or initial.dataset != service.dataset:
        raise AppError("NOT_FOUND", "找不到適用債券。", 404)
    issuer = session.scalar(
        select(Issuer)
        .where(Issuer.id == initial.issuer_id, Issuer.dataset == service.dataset)
        .with_for_update()
    )
    bond = session.scalar(
        select(Bond)
        .where(Bond.id == initial.id, Bond.dataset == service.dataset)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not issuer or bond.issuer_id != issuer.id:
        raise AppError("STALE_TERMS_RECHECK", "發行人對照已變更，請重新核對。", 409)
    current = terms_payload(bond.facts)
    observed = terms_payload(verified)
    try:
        current["coupon_rate_pct"] = decimal_text(current["coupon_rate_pct"], 0, 100)
        observed["coupon_rate_pct"] = decimal_text(observed["coupon_rate_pct"], 0, 100)
        for value in (current, observed):
            if "issuance_disclosures" in value:
                value["issuance_disclosures"] = canonical_disclosures(
                    value["issuance_disclosures"], value["currency"]
                )
    except (ValueError, ArithmeticError) as error:
        raise AppError(
            "TERMS_RECHECK_REQUIRED", "條款原值或原始精度無法核對。", 409
        ) from error
    differences = [
        k for k in current if current[k] is not None and current[k] != observed.get(k)
    ]
    if differences:
        raise AppError(
            "TERMS_RECHECK_REQUIRED",
            "現行條款包含本次原文未能證實或不符的欄位；保留原值並待人工核對。",
            409,
            {"unverified_fields": differences},
        )
    reference = references(session, bond, issuer).get("terms")
    snapshot = (
        session.get(FactSnapshot, UUID(reference["snapshot_id"])) if reference else None
    )
    sequence = bond.sequences.get("terms")
    if (
        not snapshot
        or sequence is None
        or snapshot.sequence != sequence
        or snapshot.revision != bond.terms_revision
        or snapshot.content_hash != digest(current)
        or digest(snapshot.content) != snapshot.content_hash
    ):
        raise AppError(
            "FACT_VERSION_UNCONFIRMED", "無法確認現行條款的原始觀察及來源水位。", 409
        )
    raw = session.get(RawFile, snapshot.raw_record_id)
    if (
        not raw
        or raw.dataset != service.dataset
        or raw.evidence_kind not in {"original_record", "record_projection"}
    ):
        raise AppError(
            "ORIGINAL_INPUT_REQUIRED", "現行條款缺少可核對的原始精度證據。", 409
        )
    try:
        original = json.loads(service.store.read(raw))
        original_terms = terms_payload(original)
        original_terms["coupon_rate_pct"] = decimal_text(
            original_terms["coupon_rate_pct"], 0, 100
        )
        if "issuance_disclosures" in original_terms:
            original_terms["issuance_disclosures"] = canonical_disclosures(
                original_terms["issuance_disclosures"], original_terms["currency"]
            )
        if original_terms != current:
            raise ValueError("original terms")
    except (ValueError, TypeError, ArithmeticError) as error:
        raise AppError(
            "FACT_VERSION_UNCONFIRMED", "現行快照與原始條款紀錄不符。", 409
        ) from error
    token = {
        "snapshot_id": str(snapshot.id),
        "raw_record_id": str(raw.id),
        "content_hash": snapshot.content_hash,
        "sequence": snapshot.sequence,
        "revision": snapshot.revision,
    }
    return bond, issuer, token


def prepare(service, bond_id, verified):
    with Session(service.engine) as session, session.begin():
        _, _, token = _context(service, session, bond_id, verified)
        return {**token, "started_at": utcnow().isoformat()}


def checked_evidence(service, session, bond, expected, evidence):
    try:
        started = datetime.fromisoformat(expected["started_at"])
        if not started.tzinfo:
            raise ValueError("timezone")
    except (KeyError, ValueError, TypeError) as error:
        raise AppError("STALE_TERMS_RECHECK", "缺少本次原文核對起點。", 409) from error
    documents = list(
        session.scalars(
            select(SourceDocument).where(
                SourceDocument.dataset == service.dataset,
                SourceDocument.bond_id == bond.id,
            )
        )
    )
    active = {doc.id: doc for doc in applicable(documents)}
    if not evidence:
        raise AppError("SOURCE_RECHECK_REQUIRED", "缺少本次完整原文核對依據。", 409)
    checked = []
    for item in evidence:
        doc = active.get(UUID(str(item["source_document_id"])))
        raw = session.get(RawFile, UUID(str(item["raw_record_id"])))
        policy = (
            session.scalar(
                select(SourcePolicy).where(
                    SourcePolicy.dataset == service.dataset,
                    SourcePolicy.bond_id == bond.id,
                    SourcePolicy.source_key == doc.source_key,
                )
            )
            if doc
            else None
        )
        if (
            not doc
            or not raw
            or raw.dataset != service.dataset
            or doc.content_hash != raw.sha256
            or not doc.checked_at
            or doc.checked_at < started
            or (policy and policy.state != "active")
        ):
            raise AppError(
                "SOURCE_RECHECK_REQUIRED",
                "原文版本、人工政策或本次核對時間不符；未刷新條款。",
                409,
            )
        service.store.read(raw)
        checked.append(
            {
                "source_document_id": str(doc.id),
                "raw_record_id": str(raw.id),
                "sha256": raw.sha256,
            }
        )
    return checked


def confirm(service, bond_id, verified, expected, evidence):
    with Session(service.engine) as session, session.begin():
        bond, issuer, token = _context(service, session, bond_id, verified)
        if any(expected.get(k) != value for k, value in token.items()):
            raise AppError(
                "STALE_TERMS_RECHECK", "條款在核對期間已變更，未延長舊版本有效期。", 409
            )
        checked = checked_evidence(service, session, bond, expected, evidence)
        now = utcnow()
        bond.checked_at_by_group = {
            **bond.checked_at_by_group,
            "terms": now.isoformat(),
        }
        checks = group_checks(bond, issuer)
        bond.last_checked_at = (
            min(datetime.fromisoformat(checks[g]) for g in CORE_GROUPS)
            if all(checks.get(g) for g in CORE_GROUPS)
            else None
        )
        session.add(
            AuditEvent(
                dataset=service.dataset,
                actor_id="system-sec-discovery",
                action="terms_rechecked",
                subject=str(bond.id),
                detail={**token, "evidence": checked, "checked_at": now.isoformat()},
            )
        )
        return {"status": "rechecked", "bond_id": str(bond.id), **token}
