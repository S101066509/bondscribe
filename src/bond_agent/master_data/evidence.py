"""Scoped immutable fact evidence; historical links never resolve to current raw."""

import json
from uuid import UUID

from sqlalchemy import select

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.ingestion.storage import RawStore
from bond_agent.models import Bond, FactSnapshot, Issuer, RawFile

GROUPS = ("terms", "issue_rating", "issuer_rating", "market")


def references(session, bond, issuer):
    result = {}
    for group in GROUPS:
        provenance = bond.provenance.get(group, {})
        subject = issuer.id if group == "issuer_rating" else bond.id
        query = select(FactSnapshot).where(
            FactSnapshot.dataset == bond.dataset,
            FactSnapshot.subject_id == subject,
            FactSnapshot.group_name == group,
        )
        if provenance.get("snapshot_id"):
            query = query.where(FactSnapshot.id == UUID(provenance["snapshot_id"]))
        elif provenance.get("raw_record_id"):
            query = query.where(
                FactSnapshot.raw_record_id == UUID(provenance["raw_record_id"])
            )
        else:
            # Legacy rows may have only a mutable root raw reference. For a NEW
            # answer resolve immutable facts by exact revision + content, never
            # reinterpret an old answer's unversioned URL.
            from bond_agent.master_data.terms import terms_payload

            expected = (
                terms_payload(bond.facts)
                if group == "terms"
                else issuer.rating
                if group == "issuer_rating"
                else bond.facts.get(group, {})
            )
            revision = {
                "terms": bond.terms_revision,
                "issue_rating": bond.issue_ratings_revision,
                "issuer_rating": issuer.rating_revision,
            }.get(group)
            query = query.where(FactSnapshot.content_hash == digest(expected))
            if revision is not None:
                query = query.where(FactSnapshot.revision == revision)
            query = query.order_by(
                FactSnapshot.sequence.desc(), FactSnapshot.observed_at.desc()
            ).limit(1)
        snapshot = session.scalar(query)
        if not snapshot:
            continue
        raw = session.get(RawFile, snapshot.raw_record_id)
        if (
            not raw
            or raw.dataset != bond.dataset
            or digest(snapshot.content) != snapshot.content_hash
        ):
            continue
        result[group] = {
            "snapshot_id": str(snapshot.id),
            "raw_record_id": str(raw.id),
            "raw_sha256": raw.sha256,
            "fact_content_hash": snapshot.content_hash,
            "source_revision": snapshot.revision,
            "group": group,
        }
    return result


def citation(bond, group, content=None):
    reference = bond.get("fact_references", {}).get(group)
    if not reference:
        raise AppError(
            "FACT_VERSION_UNCONFIRMED",
            "無法確認這份事實的來源版本，請管理者重新匯入。",
            409,
        )
    return {
        **reference,
        "id": "fact-" + bond["id"] + "-" + group,
        "bond_id": bond["id"],
        "kind": "fact",
        "title": bond["bond_code"] + " 已核對主資料",
        "href": "/api/fact-sources/"
        + bond["id"]
        + "/snapshots/"
        + reference["snapshot_id"]
        + "?group="
        + group,
        "text": json.dumps(
            content if content is not None else bond["facts"].get(group, bond["facts"]),
            ensure_ascii=False,
        ),
        "page_or_anchor": "已核對主資料",
    }


def source(session, settings, bond_id, snapshot_id, group):
    bond = session.get(Bond, bond_id)
    if not bond or bond.dataset != settings.data_mode:
        raise AppError("NOT_FOUND", "找不到來源版本。", 404)
    snapshot = session.get(FactSnapshot, snapshot_id)
    subject = bond.issuer_id if group == "issuer_rating" else bond.id
    if (
        not snapshot
        or snapshot.dataset != bond.dataset
        or snapshot.subject_id != subject
        or snapshot.group_name != group
    ):
        raise AppError("NOT_FOUND", "找不到來源版本。", 404)
    raw = session.get(RawFile, snapshot.raw_record_id)
    if (
        not raw
        or raw.dataset != bond.dataset
        or digest(snapshot.content) != snapshot.content_hash
    ):
        raise AppError("NOT_FOUND", "找不到來源版本。", 404)
    text = RawStore(session.bind, settings.resolved_data_dir).read(raw).decode("utf-8")
    current = bond.provenance.get(group, {})
    is_current = (
        str(snapshot.id) == current.get("snapshot_id")
        if current.get("snapshot_id")
        else str(raw.id) == current.get("raw_record_id")
    )
    if not current.get("snapshot_id") and not current.get("raw_record_id"):
        current_reference = references(
            session, bond, session.get(Issuer, bond.issuer_id)
        ).get(group, {})
        is_current = current_reference.get("snapshot_id") == str(snapshot.id)
    return {
        "id": "fact-" + str(snapshot.id),
        "snapshot_id": str(snapshot.id),
        "raw_record_id": str(raw.id),
        "group": group,
        "title": bond.code + " 主資料原始紀錄",
        "text": text,
        "parent_text": text,
        "content_hash": raw.sha256,
        "fact_content_hash": snapshot.content_hash,
        "facts": snapshot.content,
        "effective_at": snapshot.effective_at,
        "observed_at": snapshot.observed_at,
        "source_revision": snapshot.revision,
        "page_or_anchor": "structured record",
        "created_at": raw.fetched_at,
        "source_url": None,
        "is_current": is_current,
        "version_kind": "current" if is_current else "historical",
        "evidence_kind": raw.evidence_kind,
        "original_href": "/api/fact-sources/"
        + str(bond_id)
        + "/snapshots/"
        + str(snapshot_id)
        + "/original?group="
        + group
        if raw.evidence_kind in {"original_record", "record_projection"}
        else None,
        "evidence_notice": "既存紀錄經舊流程正規化，票息原始精度無法確認，請管理者重新匯入。"
        if raw.evidence_kind == "legacy_normalized"
        else None,
        "input_record_index": raw.input_record_index,
    }
