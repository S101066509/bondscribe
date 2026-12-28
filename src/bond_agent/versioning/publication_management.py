"""Explicit admin publication; original content and publication evidence stay fixed."""

import re
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.generation.identity import assert_execution
from bond_agent.models import AuditEvent, GeneratedDocument, Job, ReviewRecord
from bond_agent.platform.operations import operational_reason

ACTION = "document_published_admin"


def _request(service, document_id, body, actor):
    if actor.role != "admin" or actor.dataset != service.dataset:
        raise AppError("FORBIDDEN", "需要此資料集管理權限。", 403)
    values = body.model_dump(mode="json") if hasattr(body, "model_dump") else body
    try:
        identifier = UUID(str(document_id))
        request_id = UUID(str(values["request_id"]))
        hashes = [
            values[key] for key in ("expected_manifest_hash", "expected_content_hash")
        ]
        if any(
            not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", value)
            for value in hashes
        ):
            raise ValueError("hash")
        reason = operational_reason(values.get("reason"), maximum=1000)
        if not isinstance(reason, str) or len(reason) > 1000:
            raise ValueError("reason")
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise AppError(
            "INVALID_PUBLICATION", "上架識別、版本或原因格式不符。", 422
        ) from error
    reason = reason.strip()
    manifest_hash, content_hash = (value.lower() for value in hashes)
    payload_hash = digest(
        [str(identifier), manifest_hash, content_hash, reason, actor.actor_id]
    )
    return identifier, request_id, manifest_hash, content_hash, reason, payload_hash


def _locked(service, session, identifier):
    document = session.scalar(
        select(GeneratedDocument).where(
            GeneratedDocument.id == identifier,
            GeneratedDocument.dataset == service.dataset,
        )
    )
    if document is None:
        raise AppError("NOT_FOUND", "找不到文件。", 404)
    bond = service.lock_bond(session, document.bond_id)
    document = session.scalar(
        select(GeneratedDocument)
        .where(GeneratedDocument.id == identifier)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return bond, document


def _replay(event, service, identifier, actor, payload_hash):
    if (
        event.dataset != service.dataset
        or event.actor_id != actor.actor_id
        or event.action != ACTION
        or event.subject != str(identifier)
        or event.detail.get("payload_hash") != payload_hash
    ):
        raise AppError("IDEMPOTENCY_CONFLICT", "相同請求識別的內容不同。", 409)
    return event.detail["result"]


def _guard(
    service, session, bond, document, manifest_hash, content_hash, *, lock_job=True
):
    if (document.manifest_hash, document.content_hash) != (manifest_hash, content_hash):
        raise AppError("CONTENT_MISMATCH", "畫面內容或版本不符，請重新整理。", 409)
    if document.status not in {
        "withdrawn",
        "published",
        "superseded",
        "validated",
        "draft",
        "review_required",
    }:
        raise AppError(
            "DOCUMENT_NOT_ELIGIBLE", "稿件狀態不允許上架，請先完成資料與產稿。", 409
        )
    if service.settings.document_publication_mode == "automatic":
        from bond_agent.versioning.documents import (
            AUTOMATIC_TEMPLATE_ID,
            AUTOMATIC_TEMPLATE_VERSION,
        )

        if (
            document.manifest.get("template_id") != AUTOMATIC_TEMPLATE_ID
            or str(document.manifest.get("template_version"))
            != AUTOMATIC_TEMPLATE_VERSION
        ):
            raise AppError(
                "FULL_PRODUCT_REBUILD_REQUIRED",
                "此稿件是舊版研究摘要；請重新產生完整版產品說明書後再上架。",
                409,
            )
    completeness = service.completeness(bond, session)
    if not completeness["complete"]:
        raise AppError(
            "INCOMPLETE_PRODUCT", "核心條款尚未齊全，請先補件。", 409, completeness
        )
    if not document.validation.get("passed"):
        raise AppError("VALIDATION_FAILED", "稿件尚未通過目前的檢核。", 409)
    query = select(Job).where(Job.id == document.job_id, Job.dataset == service.dataset)
    if lock_job:
        query = query.with_for_update()
    job = session.scalar(query.execution_options(populate_existing=True))
    if job is None or job.kind != "document":
        raise AppError("CONTENT_MISMATCH", "原始產稿工作不存在或不符。", 409)
    if job.status == "running" and job.lease_until and job.lease_until > utcnow():
        raise AppError(
            "JOB_IN_PROGRESS", "系統仍在處理此稿件，請待本輪完成再上架。", 409
        )
    assert_execution(job, service.settings, document=document)
    if (
        digest(document.content) != content_hash
        or digest(document.manifest) != manifest_hash
        or job.payload.get("manifest_hash") != manifest_hash
        or digest(job.payload.get("manifest")) != manifest_hash
        or document.generation_key != job.payload.get("generation_key")
        or document.content_key != job.payload.get("content_key")
        or document.rebuild_seq != job.payload.get("rebuild_seq")
    ):
        raise AppError("CONTENT_MISMATCH", "上架正文或依賴校驗失敗。", 409)
    review = session.scalar(
        select(ReviewRecord).where(ReviewRecord.document_id == document.id)
    )
    if review and review.action == "reject":
        raise AppError("DOCUMENT_REJECTED", "已退回稿件須先重新產稿。", 409)
    if not service.is_current(
        document, session, allow_withdrawn=True
    ) or not service.fresh(bond, session, service.document_mode(document)):
        raise AppError(
            "STALE_DRAFT", "來源已有新版、核對逾期或驗證政策已變更，請先重新產稿。", 409
        )
    return job


def publishable(service, document, session):
    """Read-only eligibility hint; the publication transaction rechecks everything."""
    if document.status == "published":
        return False
    from bond_agent.generation.publication import AutomaticPublicationService
    from bond_agent.models import Bond

    try:
        bond = session.get(Bond, document.bond_id)
        if bond is None or bond.dataset != service.dataset:
            return False
        _guard(
            service,
            session,
            bond,
            document,
            document.manifest_hash,
            document.content_hash,
            lock_job=False,
        )
        if document.published_refs:
            AutomaticPublicationService(
                service.engine, service.settings
            )._verify_artifacts(document.published_refs)
        return True
    except (AppError, OSError, TypeError, ValueError, KeyError):
        return False


def publish(service, document_id, body, actor):
    identifier, request_id, manifest_hash, content_hash, reason, payload_hash = (
        _request(service, document_id, body, actor)
    )
    # Share artifact verification with the automatic gate without borrowing its
    # worker lease or replacing its immutable publication authority.
    from bond_agent.generation.publication import AutomaticPublicationService
    from bond_agent.generation.render import render_artifacts

    verifier = AutomaticPublicationService(service.engine, service.settings)
    with Session(service.engine, expire_on_commit=False) as session, session.begin():
        bond, document = _locked(service, session, identifier)
        previous = session.get(AuditEvent, request_id)
        if previous is not None:
            return _replay(previous, service, identifier, actor, payload_hash)
        _guard(service, session, bond, document, manifest_hash, content_hash)
        refs = document.published_refs

    if not refs:
        refs = render_artifacts(
            service.settings,
            document,
            "published/admin/" + str(request_id),
            "自動檢核通過／管理者上架",
            document.created_at,
        )
    verifier._verify_artifacts(refs)

    with Session(service.engine) as session, session.begin():
        bond, current = _locked(service, session, identifier)
        previous = session.get(AuditEvent, request_id)
        if previous is not None:
            return _replay(previous, service, identifier, actor, payload_hash)
        job = _guard(service, session, bond, current, manifest_hash, content_hash)
        if current.published_refs:
            if current.published_refs != refs:
                raise AppError("CONTENT_MISMATCH", "正式成品已變更，請重新整理。", 409)
        elif document.published_refs:
            raise AppError("ARTIFACT_MISSING", "先前的正式成品遺失，不能覆寫。", 409)
        now = utcnow()
        result = {
            "id": str(identifier),
            "status": "published",
            "request_id": str(request_id),
            "published_at": now.isoformat(),
        }
        inserted = session.scalar(
            insert(AuditEvent)
            .values(
                id=request_id,
                dataset=service.dataset,
                actor_id=actor.actor_id,
                action=ACTION,
                subject=str(identifier),
                detail={
                    "payload_hash": payload_hash,
                    "expected_manifest_hash": manifest_hash,
                    "expected_content_hash": content_hash,
                    "reason": reason,
                    "artifact_refs": refs,
                    "previous_job_status": job.status,
                    "previous_job_result": job.result,
                    "result": result,
                },
            )
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(AuditEvent.id)
        )
        if inserted is None:
            return _replay(
                session.get(AuditEvent, request_id),
                service,
                identifier,
                actor,
                payload_hash,
            )
        session.execute(
            update(GeneratedDocument)
            .where(
                GeneratedDocument.bond_id == bond.id,
                GeneratedDocument.dataset == service.dataset,
                GeneratedDocument.status == "published",
                GeneratedDocument.id != identifier,
            )
            .values(status="superseded")
        )
        current.status = "published"
        if not current.published_refs:
            current.published_refs = refs
            current.published_at = now
        if job.status != "succeeded":
            job.status, job.stage = "succeeded", "已完成管理上架"
            job.result = {"document_id": str(identifier), "status": "published"}
            job.lease_token, job.lease_until = None, None
            job.updated_at = now
        return result
