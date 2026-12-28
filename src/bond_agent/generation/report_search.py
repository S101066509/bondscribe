"""Recoverable semantic indexing of published reports, never primary evidence."""

import logging
import math
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.generation.report_models import ReportChunk, ReportIndex
from bond_agent.models import AuditEvent, Bond, GeneratedDocument, Issuer
from bond_agent.rag.embeddings import E5Embeddings
from bond_agent.versioning.documents import DocumentService

REPORT_INDEX_VERSION = "published-report-1"


class ReportSearch:
    def __init__(self, engine, settings):
        self.engine, self.settings = engine, settings
        self.embeddings = E5Embeddings(settings)
        self.documents = DocumentService(engine, settings)
        self.policy_hash = digest(
            [
                REPORT_INDEX_VERSION,
                settings.embedding_model,
                self.embeddings.revision,
                320,
                48,
                2048,
            ]
        )

    def _eligible(self, doc, session):
        if not (
            doc
            and doc.dataset == self.settings.data_mode
            and doc.status == "published"
            and doc.published_at
            and doc.published_refs
            and doc.validation.get("passed")
            and digest(doc.content) == doc.content_hash
            and digest(doc.manifest) == doc.manifest_hash
            and doc.content.get("sections")
            and doc.content.get("citations")
        ):
            return False
        bond = session.get(Bond, doc.bond_id)
        return bool(
            bond
            and bond.dataset == self.settings.data_mode
            and self.documents.is_current(doc, session)
            and self.documents.fresh(bond, session, self.documents.document_mode(doc))
        )

    def _key(self, doc):
        return digest(
            [str(doc.id), doc.content_hash, doc.manifest_hash, self.policy_hash]
        )

    def _document(self, session, document_id, *, lock=False):
        try:
            identifier = UUID(str(document_id))
        except (ValueError, TypeError) as error:
            raise AppError("NOT_FOUND", "找不到報告。", 404) from error
        statement = select(GeneratedDocument).where(
            GeneratedDocument.id == identifier,
            GeneratedDocument.dataset == self.settings.data_mode,
        )
        if lock:
            statement = statement.with_for_update().execution_options(
                populate_existing=True
            )
        document = session.scalar(statement)
        if document is None:
            raise AppError("NOT_FOUND", "找不到報告。", 404)
        return document

    def _status(self, document, index, session):
        current = self._eligible(document, session)
        active = bool(
            index
            and index.status == "indexing"
            and index.claim_token
            and index.next_run_at > utcnow()
        )
        return {
            "document_id": str(document.id),
            "bond_id": str(document.bond_id),
            "bond_code": document.content.get("bond_code", ""),
            "document_status": document.status,
            "current": current,
            "status": index.status if index else "not_indexed",
            "attempts": index.attempts if index else 0,
            "next_run_at": index.next_run_at.isoformat()
            if index and index.status in {"pending", "indexing"}
            else None,
            "error_code": index.error_code if index else None,
            "chunk_count": index.chunk_count if index else 0,
            "retryable": current
            and (
                index is None
                or index.status in {"failed", "stale"}
                or (index.status == "indexing" and not active)
            ),
        }

    def status(self, document_id):
        with Session(self.engine) as session:
            document = self._document(session, document_id)
            index = session.scalar(
                select(ReportIndex).where(ReportIndex.index_key == self._key(document))
            )
            return self._status(document, index, session)

    def list_indexes(self, status=None, limit=100, offset=0):
        if status not in {None, "failed", "pending", "indexing", "ready", "stale"}:
            raise AppError("INVALID_INDEX_STATUS", "索引狀態不合法。", 422)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 100
        ):
            raise AppError("INVALID_SEARCH_LIMIT", "索引列表數量須為1至100。", 422)
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or not 0 <= offset <= 1000000
        ):
            raise AppError("INVALID_SEARCH_OFFSET", "索引列表起點不合法。", 422)
        statement = (
            select(ReportIndex, GeneratedDocument)
            .join(GeneratedDocument, ReportIndex.document_id == GeneratedDocument.id)
            .where(
                ReportIndex.dataset == self.settings.data_mode,
                GeneratedDocument.dataset == self.settings.data_mode,
                ReportIndex.policy_hash == self.policy_hash,
                ReportIndex.content_hash == GeneratedDocument.content_hash,
                ReportIndex.manifest_hash == GeneratedDocument.manifest_hash,
            )
        )
        if status:
            statement = statement.where(ReportIndex.status == status)
        with Session(self.engine) as session:
            total = session.scalar(
                select(func.count()).select_from(statement.subquery())
            )
            rows = session.execute(
                statement.order_by(ReportIndex.created_at.desc(), ReportIndex.id)
                .offset(offset)
                .limit(limit)
            ).all()
            return {
                "items": [
                    self._status(document, index, session) for index, document in rows
                ],
                "total": total,
            }

    def retry(self, document_id, actor=None):
        if actor is not None and (
            actor.role != "admin" or actor.dataset != self.settings.data_mode
        ):
            raise AppError("FORBIDDEN", "需要管理者權限。", 403)
        with Session(self.engine) as session, session.begin():
            document = self._document(session, document_id)
            self.documents.lock_bond(session, document.bond_id)
            document = self._document(session, document_id, lock=True)
            if not self._eligible(document, session):
                raise AppError(
                    "DOCUMENT_STALE",
                    "報告尚未發布、已過期或版本不符，請先完成有效報告。",
                    409,
                )
            index = session.scalar(
                select(ReportIndex)
                .where(ReportIndex.index_key == self._key(document))
                .with_for_update()
            )
            previous = {
                "previous_status": index.status if index else "not_indexed",
                "previous_attempts": index.attempts if index else 0,
                "previous_error_code": index.error_code if index else None,
            }
            changed = False
            if index is None:
                index = ReportIndex(
                    document_id=document.id,
                    dataset=self.settings.data_mode,
                    index_key=self._key(document),
                    content_hash=document.content_hash,
                    manifest_hash=document.manifest_hash,
                    policy_hash=self.policy_hash,
                    chunk_count=0,
                    attempts=0,
                    status="pending",
                    next_run_at=utcnow(),
                )
                session.add(index)
                changed = True
            elif index.status in {"failed", "stale"} or (
                index.status == "indexing"
                and (not index.claim_token or index.next_run_at <= utcnow())
            ):
                session.execute(
                    delete(ReportChunk).where(ReportChunk.index_id == index.id)
                )
                index.status, index.attempts, index.chunk_count = "pending", 0, 0
                index.next_run_at = utcnow()
                index.claim_token, index.error_code = None, None
                changed = True
            if actor is not None:
                session.add(
                    AuditEvent(
                        dataset=actor.dataset,
                        actor_id=actor.actor_id,
                        action="report_index_retry",
                        subject=str(document.id),
                        detail={
                            **previous,
                            "changed": changed,
                            "content_hash": document.content_hash,
                            "manifest_hash": document.manifest_hash,
                        },
                    )
                )
            session.flush()
            return self._status(document, index, session)

    @staticmethod
    def _text(doc):
        # Only the report body and exact server facts; no copied source corpus.
        import json

        parts = [
            doc.content["bond_code"]
            + " "
            + doc.content["facts"].get("issuer_name", ""),
            json.dumps(doc.content["facts"], ensure_ascii=False, sort_keys=True),
        ]
        parts.extend(
            section["title"] + "\n" + section["text"]
            for section in doc.content["sections"]
        )
        return "\n\n".join(parts)

    def reconcile(self, limit=10):
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 100
        ):
            raise AppError("INVALID_SEARCH_LIMIT", "報告索引批次數量須為1至100。", 422)
        result = {"indexed": 0, "skipped": 0, "failed": 0}
        with Session(self.engine) as session:
            settled = (
                select(ReportIndex.id)
                .where(
                    ReportIndex.document_id == GeneratedDocument.id,
                    ReportIndex.dataset == self.settings.data_mode,
                    ReportIndex.content_hash == GeneratedDocument.content_hash,
                    ReportIndex.manifest_hash == GeneratedDocument.manifest_hash,
                    ReportIndex.policy_hash == self.policy_hash,
                    (ReportIndex.status.in_(["ready", "failed", "stale"]))
                    | (ReportIndex.next_run_at > utcnow()),
                )
                .exists()
            )
            identifiers = list(
                session.scalars(
                    select(GeneratedDocument.id)
                    .where(
                        GeneratedDocument.dataset == self.settings.data_mode,
                        GeneratedDocument.status == "published",
                        ~settled,
                    )
                    .order_by(
                        GeneratedDocument.published_at.desc(), GeneratedDocument.id
                    )
                )
            )
        attempted = 0
        for identifier in identifiers:
            if attempted >= limit:
                break
            claim = None
            try:
                with Session(self.engine) as session, session.begin():
                    doc = session.get(GeneratedDocument, identifier)
                    self.documents.lock_bond(session, doc.bond_id)
                    session.refresh(doc)
                    if not self._eligible(doc, session):
                        result["skipped"] += 1
                        continue
                    key = self._key(doc)
                    index = session.scalar(
                        select(ReportIndex)
                        .where(ReportIndex.index_key == key)
                        .with_for_update()
                    )
                    if index and (
                        index.status in {"ready", "failed", "stale"}
                        or index.next_run_at > utcnow()
                    ):
                        result["skipped"] += 1
                        continue
                    if index and index.attempts >= 2:
                        index.status = "failed"
                        index.error_code = "REPORT_INDEX_ATTEMPTS_EXHAUSTED"
                        index.claim_token = None
                        result["skipped"] += 1
                        continue
                    if index is None:
                        index = ReportIndex(
                            document_id=doc.id,
                            dataset=self.settings.data_mode,
                            index_key=key,
                            content_hash=doc.content_hash,
                            manifest_hash=doc.manifest_hash,
                            policy_hash=self.policy_hash,
                            chunk_count=0,
                            attempts=0,
                        )
                        session.add(index)
                    index.status = "indexing"
                    index.attempts += 1
                    index.claim_token = uuid4()
                    index.next_run_at = utcnow() + timedelta(minutes=5)
                    session.flush()
                    claim = (index.id, index.claim_token)
                    text = self._text(doc)
                    bond_id, content_hash, manifest_hash = (
                        doc.bond_id,
                        doc.content_hash,
                        doc.manifest_hash,
                    )
                attempted += 1
                # Tokenization/embedding can be slow; never hold publication locks.
                chunks = self.embeddings.split([{"text": text, "anchor": "report"}])
                vectors = self.embeddings.embed_documents(
                    [chunk["text"] for chunk in chunks]
                )
                if (
                    not chunks
                    or len(vectors) != len(chunks)
                    or any(
                        len(vector) != 384
                        or not all(math.isfinite(x) for x in vector)
                        or abs(sum(x * x for x in vector) - 1) > 1e-4
                        for vector in vectors
                    )
                ):
                    raise AppError("INVALID_EMBEDDING", "報告向量不完整。", 500)
                with Session(self.engine) as session, session.begin():
                    self.documents.lock_bond(session, bond_id)
                    doc = session.scalar(
                        select(GeneratedDocument)
                        .where(GeneratedDocument.id == identifier)
                        .with_for_update()
                    )
                    index = session.scalar(
                        select(ReportIndex)
                        .where(ReportIndex.id == claim[0])
                        .with_for_update()
                    )
                    if (
                        index.claim_token != claim[1]
                        or index.status != "indexing"
                        or index.next_run_at <= utcnow()
                    ):
                        result["skipped"] += 1
                        continue
                    if not self._eligible(doc, session) or (
                        doc.content_hash,
                        doc.manifest_hash,
                    ) != (content_hash, manifest_hash):
                        index.status = "stale"
                        index.error_code = "STALE_REPORT"
                        index.claim_token = None
                        result["skipped"] += 1
                        continue
                    index.chunk_count = len(chunks)
                    index.status = "ready"
                    index.error_code = None
                    index.claim_token = None
                    session.add_all(
                        [
                            ReportChunk(
                                index_id=index.id,
                                ordinal=ordinal,
                                text=chunk["text"],
                                text_hash=digest(chunk["text"]),
                                embedding=vector,
                            )
                            for ordinal, (chunk, vector) in enumerate(
                                zip(chunks, vectors, strict=True)
                            )
                        ]
                    )
                result["indexed"] += 1
            except Exception as error:  # noqa: BLE001
                # A failed derived index is repairable on the next worker tick;
                # neither report publication nor the original source is changed.
                result["failed"] += 1
                if claim:
                    with Session(self.engine) as session, session.begin():
                        index = session.scalar(
                            select(ReportIndex)
                            .where(ReportIndex.id == claim[0])
                            .with_for_update()
                        )
                        if index and index.claim_token == claim[1]:
                            index.status = "pending" if index.attempts < 2 else "failed"
                            index.next_run_at = utcnow() + timedelta(seconds=60)
                            index.error_code = (
                                error.code
                                if isinstance(error, AppError)
                                else "REPORT_INDEX_FAILED"
                            )
                            index.claim_token = None
                logging.getLogger(__name__).warning("report_index_waiting_for_retry")
        return result

    def search(self, q, limit=12, *, public_only=False):
        if not isinstance(q, str) or not q.strip() or len(q) > 1000:
            raise AppError("INVALID_SEARCH_QUERY", "請輸入1至1000字的報告查詢。", 422)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 20
        ):
            raise AppError("INVALID_SEARCH_LIMIT", "報告結果數量須為1至20。", 422)
        products = None
        if public_only:
            from bond_agent.generation.public_products import PublicProducts

            products = PublicProducts(self.engine, self.settings)
        with Session(self.engine) as session:
            exists = session.scalar(
                select(ReportIndex.id)
                .where(
                    ReportIndex.dataset == self.settings.data_mode,
                    ReportIndex.policy_hash == self.policy_hash,
                    ReportIndex.status == "ready",
                )
                .limit(1)
            )
        if not exists:
            return {"items": [], "total": 0}
        vector = self.embeddings.embed_query(q.strip())
        distance = ReportChunk.embedding.cosine_distance(vector)
        with Session(self.engine) as session:
            rows = session.execute(
                select(ReportChunk, ReportIndex, distance)
                .join(ReportIndex, ReportChunk.index_id == ReportIndex.id)
                .where(
                    ReportIndex.dataset == self.settings.data_mode,
                    ReportIndex.policy_hash == self.policy_hash,
                    ReportIndex.status == "ready",
                )
                .order_by(distance, ReportIndex.document_id, ReportChunk.ordinal)
            ).all()
            found = {}
            for chunk, index, delta in rows:
                if index.document_id in found or digest(chunk.text) != chunk.text_hash:
                    continue
                doc = session.get(GeneratedDocument, index.document_id)
                if (
                    not self._eligible(doc, session)
                    or self._key(doc) != index.index_key
                    or (products is not None and not products.eligible(doc, session, index))
                ):
                    continue
                count = session.scalar(
                    select(func.count())
                    .select_from(ReportChunk)
                    .where(ReportChunk.index_id == index.id)
                )
                if count != index.chunk_count:
                    continue
                found[doc.id] = (
                    chunk.text,
                    max(-1.0, min(1.0, 1 - float(delta))),
                    index.index_key,
                )
        items = []
        # Recheck after embedding and candidate collection so a concurrent source
        # or publication switch cannot return a stale report from the first read.
        with Session(self.engine) as session:
            for identifier, (excerpt, score, index_key) in found.items():
                doc = session.get(GeneratedDocument, identifier)
                if not self._eligible(doc, session) or self._key(doc) != index_key:
                    continue
                if products is not None and not products.eligible(doc, session):
                    continue
                bond = session.get(Bond, doc.bond_id)
                issuer = session.get(Issuer, bond.issuer_id)
                sections = doc.content["sections"]
                items.append(
                    {
                        "document_id": str(doc.id),
                        "bond_id": str(bond.id),
                        "bond_code": bond.code,
                        "issuer_name": issuer.name,
                        "currency": doc.content["facts"].get("currency", ""),
                        "title": bond.code + " 債券產品說明書摘要",
                        "summary": sections[0]["text"][:240],
                        "excerpt": excerpt[:600],
                        "published_at": doc.published_at.isoformat(),
                        "href": "/documents/" + str(doc.id),
                        "score": score,
                        "source_references": [
                            {
                                key: citation[key]
                                for key in (
                                    "id",
                                    "source_document_id",
                                    "title",
                                    "page_or_anchor",
                                    "source_revision",
                                )
                                if key in citation
                            }
                            for citation in doc.content["citations"]
                        ],
                    }
                )
        return {"items": items[:limit], "total": len(items)}
