"""Successful checks are scoped to the data actually observed, never a whole row."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select

from bond_agent.contracts import utcnow
from bond_agent.errors import AppError
from bond_agent.models import RawFile, SourceDocument
from bond_agent.rag.sources import applicable

CORE_GROUPS = ("terms", "issue_rating", "issuer_rating")


def group_checks(bond, issuer):
    return {
        **bond.checked_at_by_group,
        "issuer_rating": issuer.rating_checked_at.isoformat()
        if issuer.rating_checked_at
        else None,
    }


def fresh_checks(checks, groups, seconds):
    now = utcnow()
    for group in groups:
        value = checks.get(group)
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        if (
            stamp is None
            or not stamp.tzinfo
            or not 0 <= (now - stamp).total_seconds() <= seconds
        ):
            return False
    return True


def source_check(session, bond_id, dataset, versions=None):
    docs = list(
        session.scalars(
            select(SourceDocument)
            .where(SourceDocument.bond_id == bond_id, SourceDocument.dataset == dataset)
            .order_by(SourceDocument.source_key, SourceDocument.revision.desc())
        )
    )
    if versions is not None:
        expected = {v["id"] for v in versions}
        docs = [d for d in docs if str(d.id) in expected]
        if len(docs) != len(expected):
            return None
    else:
        try:
            docs = applicable(docs)
        except AppError:
            return None
    if not docs or any(not doc.checked_at for doc in docs):
        return None
    return min(doc.checked_at for doc in docs).isoformat()


def original_precision(session, bond):
    reference = bond.provenance.get("terms", {}).get("raw_record_id")
    raw = session.get(RawFile, UUID(reference)) if reference else None
    return bool(raw and raw.evidence_kind in {"original_record", "record_projection"})
