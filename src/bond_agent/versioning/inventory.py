"""Bounded admin history plus each bond's current operational documents."""

from sqlalchemy import and_, func, or_, select

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.generation.identity import model_config_hash
from bond_agent.generation.policies import DOCUMENT_VALIDATOR
from bond_agent.models import Bond, GeneratedDocument
from bond_agent.versioning.publication_management import publishable

HISTORY_LIMIT = 100
PENDING_STATUSES = {"withdrawn", "validated", "draft", "review_required", "superseded"}


def operational_document_ids(service, session):
    """Return at most 100 + 3 * dataset bond count, without a global-history blind spot."""
    scope = GeneratedDocument.dataset == service.dataset
    order = (GeneratedDocument.created_at.desc(), GeneratedDocument.id.desc())
    selected = set(
        session.scalars(
            select(GeneratedDocument.id)
            .where(scope)
            .order_by(*order)
            .limit(HISTORY_LIMIT)
        )
    )
    for status in (None, "published"):
        query = select(
            GeneratedDocument.id,
            func.row_number()
            .over(partition_by=GeneratedDocument.bond_id, order_by=order)
            .label("position"),
        ).where(scope)
        if status:
            query = query.where(GeneratedDocument.status == status)
        ranked = query.subquery()
        selected.update(
            session.scalars(select(ranked.c.id).where(ranked.c.position == 1))
        )
    _add_publishable_candidates(service, session, selected, scope, order)
    if not selected:
        return []
    return list(
        session.scalars(
            select(GeneratedDocument.id)
            .where(scope, GeneratedDocument.id.in_(selected))
            .order_by(*order)
        )
    )


def _add_publishable_candidates(service, session, selected, scope, order):
    from bond_agent.versioning.documents import (
        AUTOMATIC_TEMPLATE_ID,
        AUTOMATIC_TEMPLATE_VERSION,
    )

    try:
        config_hash = model_config_hash(service.settings)
    except AppError:
        return
    candidates = (
        select(GeneratedDocument)
        .join(Bond, Bond.id == GeneratedDocument.bond_id)
        .where(
            scope,
            Bond.dataset == service.dataset,
            GeneratedDocument.status.in_(PENDING_STATUSES),
            GeneratedDocument.validation["passed"].as_boolean().is_(True),
            GeneratedDocument.validation["validator_version"].astext
            == DOCUMENT_VALIDATOR,
            GeneratedDocument.model["mode"].astext == service.settings.llm_mode,
            GeneratedDocument.model["config_hash"].astext == config_hash,
        )
    )
    if service.settings.document_publication_mode == "automatic":
        candidates = candidates.where(
            GeneratedDocument.manifest["template_id"].astext == AUTOMATIC_TEMPLATE_ID,
            GeneratedDocument.manifest["template_version"].astext
            == AUTOMATIC_TEMPLATE_VERSION,
        )
    bond_ids = list(
        session.scalars(
            candidates.with_only_columns(GeneratedDocument.bond_id).distinct()
        )
    )
    manifests = {}
    for bond_id in bond_ids:
        try:
            manifests[bond_id] = digest(service.manifest(bond_id, session))
        except AppError:
            continue
    if not manifests:
        return
    candidates = (
        candidates.where(
            or_(
                *(
                    and_(
                        GeneratedDocument.bond_id == bond_id,
                        GeneratedDocument.manifest_hash == manifest_hash,
                    )
                    for bond_id, manifest_hash in manifests.items()
                )
            )
        )
        .order_by(*order)
        .execution_options(yield_per=32)
    )
    found = set()
    stream = session.scalars(candidates)
    try:
        for document in stream:
            if document.bond_id in found:
                continue
            if publishable(service, document, session):
                selected.add(document.id)
                found.add(document.bond_id)
                if len(found) == len(manifests):
                    break
    finally:
        stream.close()
