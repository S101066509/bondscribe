"""Explicit Full-report context policy; reads never upgrade stored sources."""

from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.dialects.postgresql import insert

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.models import AuditEvent
from bond_agent.rag.limits import PACKED_CHUNKING_VERSION
from bond_agent.rag.policy import ensure_policy_generation, source_documents

FULL_CONTEXT_INDEX_PROFILE = "automatic-full-packed-context-1"


def require_full_contexts(session, bond, settings):
    documents = source_documents(session, bond)
    if not documents or any(
        document.chunking_policy != PACKED_CHUNKING_VERSION
        for document in documents
    ):
        raise AppError(
            "INDEX_NOT_READY",
            "已保存原文需要完整段落索引，系統將重新索引後自動產稿。",
            409,
            {"requires_full_context_index": True},
        )


def upgrade_full_contexts(session, bond, settings):
    """Caller owns issuer/bond locks and has checked the nine core fields.

    Finish an already pending generation before changing its input policy, so
    an in-flight legacy index cannot lose its queue identity to a profile race.
    The next ordinary index-ready event then schedules the packed generation.
    """
    if bond.required_index_generation != bond.ready_index_generation:
        return False
    documents = source_documents(session, bond)
    unknown = [
        document for document in documents
        if document.chunking_policy not in {None, PACKED_CHUNKING_VERSION}
    ]
    if unknown:
        raise AppError(
            "SOURCE_CHUNKING_POLICY_INVALID", "原文索引政策無法辨識，請檢查來源狀態。", 409
        )
    legacy = [document for document in documents if document.chunking_policy is None]
    if not legacy:
        return False
    before_generation = bond.required_index_generation
    for document in legacy:
        document.chunking_policy = PACKED_CHUNKING_VERSION
    session.flush()
    ensure_policy_generation(session, bond, settings, documents)
    for document in legacy:
        detail = {
            "policy": FULL_CONTEXT_INDEX_PROFILE,
            "source_document_id": str(document.id),
            "source_key": document.source_key,
            "source_revision": document.revision,
            "content_hash": document.content_hash,
            "before_chunking_policy": None,
            "after_chunking_policy": PACKED_CHUNKING_VERSION,
            "before_generation": before_generation,
            "required_generation": bond.required_index_generation,
            "checked_at_retained": document.checked_at.isoformat()
            if document.checked_at else None,
        }
        session.execute(
            insert(AuditEvent).values(
                id=uuid5(NAMESPACE_URL, FULL_CONTEXT_INDEX_PROFILE + ":" + digest(detail)),
                dataset=bond.dataset,
                actor_id="system:full-product-contexts",
                action="source_full_context_policy",
                subject=str(document.id),
                detail=detail,
            ).on_conflict_do_nothing(index_elements=["id"])
        )
    # An old packed manifest can survive a nullable-profile schema downgrade.
    # The explicit policy recovery may already match that immutable index;
    # only return an indexing task when a new generation is actually needed.
    return bond.required_index_generation != bond.ready_index_generation
