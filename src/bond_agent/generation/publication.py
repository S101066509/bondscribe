"""Automatic publication authorities and a fenced, recoverable publication gate."""

from hashlib import sha256
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.generation.identity import assert_execution
from bond_agent.generation.render import render_artifacts
from bond_agent.ingestion.storage import safe_path
from bond_agent.master_data.evidence import references as fact_references
from bond_agent.models import (
    AuditEvent,
    AutoPublication,
    GeneratedDocument,
    Issuer,
    Job,
    ReviewRecord,
)
from bond_agent.retrieval.grounding import document_validation_current
from bond_agent.review.service import DOCUMENT_VALIDATOR
from bond_agent.versioning.documents import DocumentService

AUTOMATIC_POLICY = "automatic-publication-1"
AUTOMATIC_LABEL = "自動檢核通過／自動發布"
FORMATS = {"md", "html", "docx"}


class AutomaticPublicationService:
    def __init__(self, engine, settings):
        self.engine, self.settings = engine, settings
        self.documents = DocumentService(engine, settings)

    def _locked(self, session, document_id):
        doc = session.scalar(
            select(GeneratedDocument).where(
                GeneratedDocument.id == UUID(str(document_id)),
                GeneratedDocument.dataset == self.settings.data_mode,
            )
        )
        if doc is None:
            raise AppError("NOT_FOUND", "找不到文件。", 404)
        # Keep the established issuer -> bond -> document lock order.
        bond = self.documents.lock_bond(session, doc.bond_id)
        doc = session.scalar(
            select(GeneratedDocument)
            .where(GeneratedDocument.id == doc.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        job = session.scalar(
            select(Job)
            .where(Job.id == doc.job_id, Job.dataset == self.settings.data_mode)
            .with_for_update()
        )
        record = session.scalar(
            select(AutoPublication).where(AutoPublication.document_id == doc.id)
        )
        if session.scalar(
            select(ReviewRecord.id).where(ReviewRecord.document_id == doc.id)
        ):
            raise AppError(
                "HUMAN_DECISION_EXISTS", "此稿件已有人工決定，不能改為自動發布。", 409
            )
        if (
            job is None
            or job.kind != "document"
            or job.payload.get("publication_mode") != "automatic"
        ):
            raise AppError(
                "AUTOMATIC_PUBLICATION_REQUIRED", "此工作未授權自動發布。", 409
            )
        return bond, doc, job, record

    @staticmethod
    def _lease(job, lease_token):
        # The caller must supply the token returned by its original queue.claim.
        # Reading a replacement worker's token here would bypass fencing.
        if (
            lease_token is None
            or job.status != "running"
            or job.lease_token != lease_token
            or job.lease_until is None
            or job.lease_until <= utcnow()
        ):
            raise AppError("LEASE_LOST", "工作執行權已更新或逾期，不能發布。", 409)

    @staticmethod
    def _record_matches(doc, job, record, *, completed=False):
        if (
            record.document_id != doc.id
            or record.job_id != job.id
            or record.dataset != doc.dataset
            or record.manifest_hash != doc.manifest_hash
            or record.content_hash != doc.content_hash
            or record.model_config_hash != job.payload.get("model_config_hash")
            or digest(doc.content) != record.content_hash
            or digest(doc.manifest) != record.manifest_hash
        ):
            raise AppError("CONTENT_MISMATCH", "自動發布紀錄與稿件內容不符。", 409)
        if not completed and (
            record.validator_version != DOCUMENT_VALIDATOR
            or record.validator_version != doc.validation.get("validator_version")
            or record.policy_version != AUTOMATIC_POLICY
        ):
            raise AppError(
                "VALIDATION_FAILED", "自動發布驗證版本不符，請重新產稿。", 409
            )

    def _guard(self, session, bond, doc, job, lease_token, record=None):
        self._lease(job, lease_token)
        completeness = self.documents.completeness(bond, session)
        if not completeness["complete"]:
            raise AppError("INCOMPLETE_PRODUCT", "核心條款尚未齊全，說明書留待補件。", 409, completeness)
        assert_execution(job, self.settings, document=doc)
        # A trusted old manifest plus a newer authority revision is a stale
        # draft, not malformed proof. The new financial binding must retain
        # the existing source-update recovery classification.
        if (
            digest(doc.manifest) == doc.manifest_hash
            and doc.manifest_hash == job.payload.get("manifest_hash")
            and doc.manifest.get("terms_revision") != bond.terms_revision
        ):
            raise AppError("STALE_DRAFT", "來源已有新版，舊稿不能發布。", 409)
        if (
            not doc.validation.get("passed")
            or doc.validation.get("validator_version") != DOCUMENT_VALIDATOR
            or not document_validation_current(
                doc.validation,
                {
                    "id": str(bond.id),
                    "dataset": bond.dataset,
                    "bond_code": bond.code,
                    "facts": bond.facts,
                    "terms_revision": bond.terms_revision,
                    "fact_references": fact_references(session, bond, session.get(Issuer, bond.issuer_id)),
                },
                len(doc.content.get("sections", [])),
                allow_mock=bond.dataset == "demo" and doc.model.get("mode") == "mock",
            )
            or doc.status not in {"draft", "validated", "review_required"}
        ):
            raise AppError("VALIDATION_FAILED", "稿件尚未通過目前的自動檢核。", 409)
        if (
            digest(doc.content) != doc.content_hash
            or digest(doc.manifest) != doc.manifest_hash
            or doc.manifest_hash != job.payload.get("manifest_hash")
            or digest(job.payload.get("manifest")) != doc.manifest_hash
            or doc.generation_key != job.payload.get("generation_key")
            or doc.content_key != job.payload.get("content_key")
            or doc.rebuild_seq != job.payload.get("rebuild_seq")
        ):
            raise AppError("CONTENT_MISMATCH", "發布正文或依賴校驗失敗。", 409)
        if record is not None:
            self._record_matches(doc, job, record)
        if not self.documents.is_current(doc, session) or not self.documents.fresh(
            bond, session, publication_mode="automatic"
        ):
            raise AppError("STALE_DRAFT", "來源已有新版、核對逾期或原始證據不足。", 409)

    def _verify_artifacts(self, refs):
        if set(refs) != FORMATS:
            raise AppError("ARTIFACT_MISSING", "正式檔案三種格式尚未準備完整。", 409)
        for ref in refs.values():
            try:
                path = safe_path(self.settings.resolved_data_dir, ref["path"])
                valid = (
                    path.is_file()
                    and sha256(path.read_bytes()).hexdigest() == ref["sha256"]
                )
            except (KeyError, TypeError, ValueError, OSError) as error:
                raise AppError(
                    "ARTIFACT_CORRUPTED", "已準備的正式檔案校驗失敗。", 409
                ) from error
            if not valid:
                raise AppError("ARTIFACT_CORRUPTED", "已準備的正式檔案校驗失敗。", 409)

    def _completed(self, doc, job, record):
        self._record_matches(doc, job, record, completed=True)
        if (
            doc.status not in {"published", "superseded", "withdrawn"}
            or doc.published_refs != record.artifact_refs
        ):
            raise AppError(
                "PUBLICATION_STATE_INVALID", "已發布紀錄與正式檔案狀態不符。", 409
            )
        return "withdrawn" if doc.status == "withdrawn" else "published"

    def publish(self, document_id, lease_token):
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            bond, doc, job, record = self._locked(session, document_id)
            if record is not None and record.applied_at is not None:
                # A committed publication can outlive queue.finish or a later source update.
                # Reconcile the result without acquiring a new publication authority.
                return self._completed(doc, job, record)
            self._guard(session, bond, doc, job, lease_token, record)
            if record is None:
                record = AutoPublication(
                    document_id=doc.id,
                    job_id=job.id,
                    dataset=doc.dataset,
                    manifest_hash=doc.manifest_hash,
                    content_hash=doc.content_hash,
                    model_config_hash=job.payload["model_config_hash"],
                    validator_version=DOCUMENT_VALIDATOR,
                    policy_version=AUTOMATIC_POLICY,
                    artifact_refs={},
                )
                session.add(record)
                session.flush()

        # Model calls and artifact I/O never hold the publication transaction locks.
        if doc.prepared_refs:
            refs = doc.prepared_refs
            self._verify_artifacts(refs)
            if refs != record.artifact_refs:
                raise AppError("CONTENT_MISMATCH", "準備成品與自動發布紀錄不符。", 409)
        else:
            if record.artifact_refs:
                raise AppError(
                    "ARTIFACT_MISSING", "已記錄的準備成品遺失，不能覆寫。", 409
                )
            refs = render_artifacts(
                self.settings,
                doc,
                "published/automatic/" + str(record.id),
                AUTOMATIC_LABEL,
                record.created_at,
            )
            self._verify_artifacts(refs)
            with Session(self.engine) as session, session.begin():
                bond, current, job, authority = self._locked(session, doc.id)
                if authority is not None and authority.applied_at is not None:
                    return self._completed(current, job, authority)
                self._guard(session, bond, current, job, lease_token, authority)
                if authority is None or authority.id != record.id:
                    raise AppError("CONTENT_MISMATCH", "自動發布紀錄已變更。", 409)
                if current.prepared_refs and current.prepared_refs != refs:
                    raise AppError(
                        "CONTENT_MISMATCH", "準備成品已變更，不能覆寫。", 409
                    )
                current.prepared_refs = refs
                authority.artifact_refs = refs

        return self._commit_publication(doc.id, record.id, lease_token, refs)

    def _commit_publication(
        self, document_id, publication_id, lease_token, verified_refs
    ):
        with Session(self.engine) as session, session.begin():
            bond, doc, job, record = self._locked(session, document_id)
            if record is None or record.id != publication_id:
                raise AppError("CONTENT_MISMATCH", "自動發布紀錄不存在或不符。", 409)
            if record.applied_at is not None:
                return self._completed(doc, job, record)
            self._guard(session, bond, doc, job, lease_token, record)
            if set(doc.prepared_refs) != FORMATS:
                raise AppError("ARTIFACT_MISSING", "正式檔案準備尚未完成。", 409)
            if (
                doc.prepared_refs != verified_refs
                or record.artifact_refs != verified_refs
            ):
                raise AppError(
                    "CONTENT_MISMATCH", "正式檔案與已校驗的準備紀錄不符。", 409
                )
            session.execute(
                update(GeneratedDocument)
                .where(
                    GeneratedDocument.bond_id == bond.id,
                    GeneratedDocument.dataset == self.settings.data_mode,
                    GeneratedDocument.status == "published",
                    GeneratedDocument.id != doc.id,
                )
                .values(status="superseded")
            )
            doc.status = "published"
            doc.published_refs = doc.prepared_refs
            doc.published_at = record.created_at
            record.applied_at = utcnow()
            session.add(
                AuditEvent(
                    dataset=doc.dataset,
                    actor_id="system:automatic-publication",
                    action="document_published_automatic",
                    subject=str(doc.id),
                    detail={
                        "publication_id": str(record.id),
                        "validator_version": record.validator_version,
                        "policy_version": record.policy_version,
                        "manifest_hash": record.manifest_hash,
                        "content_hash": record.content_hash,
                    },
                )
            )
            return "published"
