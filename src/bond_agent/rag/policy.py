"""One index identity and read gate for parser, chunking and embedding policy."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.models import ChangeOutbox, IndexManifest, SourceDocument
from bond_agent.rag import limits
from bond_agent.rag.embeddings import E5Embeddings
from bond_agent.rag.sources import applicable


def effective_embedding_revision(settings):
    # Construction validates configuration without loading a model or tokenizing.
    return E5Embeddings(settings).revision


def expected_index_version(content_hash, settings, *, chunking_policy=None):
    if chunking_policy not in {None, limits.PACKED_CHUNKING_VERSION}:
        raise AppError(
            "SOURCE_CHUNKING_POLICY_INVALID",
            "原文分段政策無法辨識，未沿用未知索引。",
            409,
        )
    return digest(
        [
            content_hash,
            settings.embedding_model,
            effective_embedding_revision(settings),
            chunking_policy or limits.CHUNKING_VERSION,
            320,
            48,
        ]
    )


def source_documents(session, bond):
    return applicable(
        list(
            session.scalars(
                select(SourceDocument).where(
                    SourceDocument.dataset == bond.dataset,
                    SourceDocument.bond_id == bond.id,
                )
            )
        )
    )


def expected_versions(documents, settings):
    return sorted(
        [version_entry(doc, settings) for doc in documents],
        key=lambda item: item["id"],
    )


def version_entry(doc, settings, *, index_version=None):
    policy = doc.chunking_policy
    result = {
        "id": str(doc.id),
        "revision": doc.revision,
        "index_version": index_version
        or expected_index_version(doc.content_hash, settings, chunking_policy=policy),
        "source_key": doc.source_key,
    }
    if policy is not None:
        result["chunking_policy"] = policy
    return result


def index_manifest(session, bond):
    return session.scalar(
        select(IndexManifest).where(
            IndexManifest.dataset == bond.dataset,
            IndexManifest.bond_id == bond.id,
            IndexManifest.generation == bond.ready_index_generation,
        )
    )


def index_is_current(session, bond, settings, *, documents=None, manifest=None):
    if (
        not bond.ready_index_generation
        or bond.required_index_generation != bond.ready_index_generation
    ):
        return False
    manifest = manifest or index_manifest(session, bond)
    if manifest is None or manifest.model_revision != effective_embedding_revision(
        settings
    ):
        return False
    if documents is None:
        try:
            documents = source_documents(session, bond)
        except AppError:
            return False
    return bool(documents) and sorted(
        manifest.versions, key=lambda item: item["id"]
    ) == expected_versions(documents, settings)


def require_current_index(session, bond, settings, *, manifest=None):
    manifest = manifest or index_manifest(session, bond)
    if not index_is_current(session, bond, settings, manifest=manifest):
        raise AppError(
            "INDEX_NOT_READY", "來源、模型或解析政策索引尚未就緒，請重建索引。", 409
        )
    return manifest


def ensure_policy_generation(session, bond, settings, documents):
    """Caller holds the bond lock; a pending generation must never be incremented."""
    if (
        bond.required_index_generation == bond.ready_index_generation
        and not index_is_current(session, bond, settings, documents=documents)
    ):
        bond.required_index_generation += 1
        session.execute(
            insert(ChangeOutbox)
            .values(
                dataset=bond.dataset,
                bond_id=bond.id,
                event_type="index_policy_changed",
                event_key=digest(
                    [
                        str(bond.id),
                        bond.required_index_generation,
                        "index_policy_changed",
                    ]
                ),
                payload={"index_generation": bond.required_index_generation},
            )
            .on_conflict_do_nothing(index_elements=["dataset", "event_key"])
        )
    return bond.required_index_generation
