from datetime import date
from decimal import InvalidOperation
from difflib import unified_diff
from typing import Literal
from uuid import UUID, uuid4

from fastapi import Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import (
    AwareDatetime,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from bond_agent.auth import actor_for
from bond_agent.contracts import DTO, ReviewSubmission
from bond_agent.errors import AppError
from bond_agent.generation.download_names import product_download_filename
from bond_agent.models import (
    AuditEvent,
    Bond,
    GeneratedDocument,
    Job,
    RawFile,
    SourceDocument,
    SourceRun,
)
from bond_agent.platform.operations import DEFAULT_REASON, RoutineOperation
from bond_agent.runtime import Runtime


class DocumentRequest(DTO):
    bond_id: UUID
    request_id: UUID = Field(default_factory=uuid4)


class Rebuild(RoutineOperation):
    request_id: UUID
    expected_manifest_hash: str


class DocumentWithdrawal(RoutineOperation):
    request_id: UUID
    expected_manifest_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default=DEFAULT_REASON, max_length=1000)


class DemoEvent(DTO):
    event: Literal[
        "seed_v1",
        "issue_downgrade_v2",
        "issuer_downgrade_v2",
        "duplicate_v2",
        "late_v1",
        "correction_v3",
        "outage",
        "document_revision_v2",
    ]
    request_id: UUID = Field(default_factory=uuid4)


class SecImport(DTO):
    bond_id: UUID
    url: str = Field(max_length=2000)
    title: str = Field(min_length=1, max_length=200)
    bond_mapping_confirmed: bool = False
    request_id: UUID = Field(default_factory=uuid4)


class SourceInput(DTO):
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(max_length=24000)
    media_type: Literal["text/plain", "text/html"] = "text/plain"
    language: Literal["en", "zh-TW", "zh-CN"] = "en"
    source_key: str = Field(min_length=1, max_length=200)
    required: bool | None = None
    revises_document_id: UUID | None = None


class FactCorrection(RoutineOperation):
    request_id: UUID
    group: Literal["terms", "issue_rating", "issuer_rating", "market"]
    expected_revision: int = Field(ge=0)
    effective_at: AwareDatetime
    fields: dict = Field(min_length=1, max_length=20)


class ManualBondCreate(RoutineOperation):
    request_id: UUID
    effective_at: AwareDatetime
    manual_evidence: str = Field(min_length=1, max_length=24000)
    bond_code: str = Field(min_length=1, max_length=80)
    issuer_id: UUID | None = None
    issuer_code: str | None = Field(default=None, min_length=1, max_length=80)
    issuer_name: str | None = Field(default=None, min_length=1, max_length=200)
    issuer_country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    currency: Literal["USD", "EUR", "TWD"]
    isin: str | None = Field(pattern=r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
    issue_market: str | None = Field(min_length=1, max_length=200)
    issue_date: date
    maturity_date: date
    coupon_type: Literal["fixed"] = "fixed"
    coupon_rate_pct: StrictStr = Field(min_length=1, max_length=128)
    payment_frequency: StrictInt | None = Field(ge=1, le=366)
    day_count: str | None = Field(min_length=1, max_length=200)
    seniority: str | None = Field(min_length=1, max_length=200)
    callable: StrictBool | None
    guarantor: str | None = Field(min_length=1, max_length=200)

    @field_validator("issue_date", "maturity_date", mode="before")
    @classmethod
    def exact_date(cls, value):
        if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
            raise ValueError("日期須為YYYY-MM-DD")
        return value

    @field_validator("coupon_rate_pct")
    @classmethod
    def exact_coupon(cls, value):
        from bond_agent.master_data.decimals import decimal_text

        try:
            decimal_text(value, 0, 100)
        except (ValueError, InvalidOperation) as error:
            raise ValueError("票息須為0至100的精確字串，最多18位小數") from error
        return value

    @model_validator(mode="after")
    def valid_creation(self):
        from bond_agent.contracts import utcnow

        fields = (self.issuer_code, self.issuer_name, self.issuer_country)
        if (self.issuer_id is not None and any(v is not None for v in fields)) or (
            self.issuer_id is None and not all(fields)
        ):
            raise ValueError("須選擇既有發行人，或完整填寫新發行人；不可混用")
        for name in (
            "reason",
            "manual_evidence",
            "bond_code",
            "issuer_code",
            "issuer_name",
            "issue_market",
            "day_count",
            "seniority",
            "guarantor",
        ):
            value = getattr(self, name)
            if value is not None and not value.strip():
                raise ValueError("文字欄位不可只有空白")
        if self.bond_code != self.bond_code.strip() or (
            self.issuer_code is not None
            and self.issuer_code != self.issuer_code.strip()
        ):
            raise ValueError("識別碼前後不可包含空白")
        if self.maturity_date <= self.issue_date or self.effective_at > utcnow():
            raise ValueError("到期日須晚於發行日，有效時間不得晚於目前")
        return self


class SourceState(RoutineOperation):
    request_id: UUID
    action: Literal["quarantine", "withdraw", "activate", "replace_with"]
    replacement_document_id: UUID | None = None


def job_view(j, admin=False, resolution=None):
    result = {
        "id": str(j.id),
        "kind": j.kind,
        "status": j.status,
        "stage": j.stage,
        "attempts": j.attempts,
        "result": j.result,
        "created_at": j.created_at,
        "updated_at": j.updated_at,
    }
    if admin:
        result["bond_id"] = j.payload.get("bond_id")
        result["manifest_hash"] = j.payload.get("manifest_hash")
        if resolution is not None:
            result["resolution"] = resolution
    return result


def install_business(app):
    rt = Runtime(app.state.engine, app.state.settings)
    app.state.runtime = rt

    @app.post("/api/admin/bonds", status_code=201)
    def create_bond(body: ManualBondCreate, request: Request):
        actor = actor_for(request, {"admin"})
        return rt.master.create(body, actor)

    @app.get("/api/admin/issuers")
    def issuer_directory(
        request: Request,
        offset: int = Query(default=0, ge=0, le=1000000),
        limit: int = Query(default=100, ge=1, le=100),
        q: str = Query(default="", max_length=120),
    ):
        from bond_agent.master_data.creation import list_issuers

        actor = actor_for(request, {"admin"})
        return list_issuers(rt.master, actor, offset=offset, limit=limit, query=q)

    @app.post("/api/documents", status_code=202)
    def request_document(body: DocumentRequest, request: Request):
        actor_for(request)
        return rt.documents.request(body.bond_id)

    @app.get("/api/documents")
    def documents(request: Request):
        actor = actor_for(request)
        data = rt.documents.list()
        return (
            data
            if actor.role in {"admin", "reviewer"}
            else [
                {k: v for k, v in d.items() if k not in {"decision", "withdrawal"}}
                for d in data
            ]
        )

    @app.get("/api/documents/{document_id}")
    def detail(document_id: UUID, request: Request):
        actor = actor_for(request)
        d = rt.documents.detail(document_id)
        if actor.role == "viewer":
            d = {k: v for k, v in d.items() if k != "withdrawal"}
        if actor.role == "viewer" and not d["published_at"]:
            return {
                k: v
                for k, v in d.items()
                if k not in {"content", "validation", "decision"}
            }
        return d

    @app.post("/api/documents/{document_id}/rebuild", status_code=202)
    def rebuild(document_id: UUID, body: Rebuild, request: Request):
        actor = actor_for(request, {"admin", "reviewer"})
        return rt.documents.rebuild(
            document_id,
            body.request_id,
            body.expected_manifest_hash,
            body.reason,
            actor,
        )

    @app.post("/api/admin/documents/{document_id}/withdraw")
    def withdraw_document(
        document_id: UUID, body: DocumentWithdrawal, request: Request
    ):
        actor = actor_for(request, {"admin"})
        return rt.documents.withdraw(document_id, body, actor)

    @app.post("/api/admin/documents/{document_id}/publish")
    def publish_document(
        document_id: UUID, body: DocumentWithdrawal, request: Request
    ):
        actor = actor_for(request, {"admin"})
        return rt.documents.publish(document_id, body, actor)

    @app.post("/api/documents/{document_id}/review", status_code=202)
    def review(document_id: UUID, body: ReviewSubmission, request: Request):
        return rt.review.submit(
            document_id, body, actor_for(request, {"admin", "reviewer"})
        )

    @app.get("/api/documents/{document_id}/download")
    def download(
        document_id: UUID,
        request: Request,
        format: Literal["md", "html", "docx"] = "docx",
        historical: bool = False,
    ):
        actor = actor_for(request)
        if historical and actor.role not in {"admin", "reviewer"}:
            raise AppError("FORBIDDEN", "歷史匯出需要覆核權限。", 403)
        path = rt.documents.download(document_id, format, historical)
        types = {
            "md": "text/markdown",
            "html": "text/html",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }
        return FileResponse(
            path,
            media_type=types[format],
            filename=product_download_filename(
                rt.documents.detail(document_id), format, historical=historical
            ),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/jobs/{job_id}")
    def job(job_id: UUID, request: Request):
        actor_for(request)
        return job_view(rt.queue.get(job_id))

    @app.get("/api/admin/jobs")
    def jobs(request: Request):
        actor_for(request, {"admin", "reviewer"})
        from bond_agent.platform.job_resolution import administrative_job_annotations

        with Session(rt.engine) as s:
            records = list(s.scalars(select(Job).where(Job.dataset == rt.settings.data_mode).order_by(Job.created_at.desc())))
            annotations = administrative_job_annotations(rt, s, records)
            return [job_view(job, True, annotations.get(job.id)) for job in records[:100]]

    @app.post("/api/admin/jobs/{job_id}/retry")
    def retry(job_id: UUID, request: Request):
        actor = actor_for(request, {"admin"})
        rt.queue.retry(job_id)
        app.state.auth.audit(actor, "job_retried", job_id)
        return {"status": "queued"}

    @app.post("/api/admin/jobs/{job_id}/rebuild", status_code=202)
    def rebuild_failed_job(job_id: UUID, body: Rebuild, request: Request):
        actor = actor_for(request, {"admin"})
        return rt.documents.rebuild_failed_job(
            job_id, body.request_id, body.expected_manifest_hash, body.reason, actor
        )

    @app.post("/api/admin/sync", status_code=202)
    def sync(request: Request):
        actor = actor_for(request, {"admin"})
        if rt.settings.data_mode != "demo":
            raise AppError("SOURCE_DISABLED", "請先配置已授權的正式主資料接入器。", 409)
        job = rt.source_scheduler.request("fixture")
        app.state.auth.audit(actor, "sync_requested", job.id)
        return job_view(job)

    @app.post("/api/admin/demo/events", status_code=202)
    def event(body: DemoEvent, request: Request):
        actor = actor_for(request, {"admin"})
        if actor.dataset != "demo":
            raise AppError("DEMO_ONLY", "僅示範資料集可使用。", 403)
        job = rt.queue.enqueue(
            "sync",
            {"source": "fixture", "event": body.event},
            "demo:" + body.event + ":" + str(body.request_id),
        )
        app.state.auth.audit(actor, "demo_event", job.id, {"event": body.event})
        return job_view(job)

    @app.get("/api/admin/model-status")
    def model_status(request: Request):
        actor_for(request, {"admin", "reviewer"})
        try:
            return rt.model.verify()
        except AppError as e:
            return {
                "status": "unavailable",
                "code": e.code,
                "message": e.message,
                "local": False,
            }

    @app.get("/api/admin/overview")
    def overview(request: Request):
        actor_for(request, {"admin", "reviewer"})
        from bond_agent.platform.job_resolution import administrative_job_annotations

        with Session(rt.engine) as s:
            records = list(s.scalars(select(Job).where(Job.dataset == rt.settings.data_mode)))
            annotations = administrative_job_annotations(rt, s, records)
            count = lambda cls: s.scalar(
                select(func.count())
                .select_from(cls)
                .where(cls.dataset == rt.settings.data_mode)
            )
            waiting_review = s.scalar(
                select(func.count())
                .select_from(GeneratedDocument)
                .where(
                    GeneratedDocument.dataset == rt.settings.data_mode,
                    GeneratedDocument.status == "review_required",
                )
            )
            automatic = rt.settings.document_publication_mode == "automatic"
            return {
                "bonds": count(Bond),
                "documents": count(GeneratedDocument),
                "published_documents": s.scalar(
                    select(func.count())
                    .select_from(GeneratedDocument)
                    .where(
                        GeneratedDocument.dataset == rt.settings.data_mode,
                        GeneratedDocument.status == "published",
                    )
                ),
                "publication_mode": rt.settings.document_publication_mode,
                "waiting_review": 0 if automatic else waiting_review,
                "historical_waiting_review": waiting_review if automatic else 0,
                "failed_jobs": sum(value["state"] in {"active", "needs_attention"} for value in annotations.values()),
                "failed_jobs_total": len(annotations),
                "historical_failed_jobs": sum(value["state"] in {"resolved", "historical"} for value in annotations.values()),
                "version": app.version,
                "data_mode": rt.settings.data_mode,
            }

    @app.get("/api/admin/audit")
    def audit(request: Request):
        actor_for(request, {"admin", "reviewer"})
        with Session(rt.engine) as s:
            return [
                {
                    "id": str(e.id),
                    "action": e.action,
                    "actor_id": e.actor_id,
                    "subject": e.subject,
                    "detail": e.detail,
                    "created_at": e.created_at,
                }
                for e in s.scalars(
                    select(AuditEvent)
                    .where(AuditEvent.dataset == rt.settings.data_mode)
                    .order_by(AuditEvent.created_at.desc())
                    .limit(100)
                )
            ]

    @app.get("/api/admin/source-runs")
    def runs(request: Request):
        actor_for(request, {"admin", "reviewer"})
        with Session(rt.engine) as s:
            return [
                {
                    "id": str(r.id),
                    "source": r.source_id,
                    "event": r.event,
                    "status": r.status,
                    "index_status": r.index_status,
                    "details": r.details,
                    "created_at": r.created_at,
                }
                for r in s.scalars(
                    select(SourceRun)
                    .where(SourceRun.dataset == rt.settings.data_mode)
                    .order_by(SourceRun.created_at.desc())
                    .limit(100)
                )
            ]

    @app.get("/api/documents/{document_id}/diff")
    def diff(document_id: UUID, request: Request):
        actor_for(request, {"admin", "reviewer"})
        d = rt.documents.detail(document_id)
        with Session(rt.engine) as s:
            old = s.scalar(
                select(GeneratedDocument)
                .where(
                    GeneratedDocument.bond_id == UUID(d["bond_id"]),
                    GeneratedDocument.dataset == rt.settings.data_mode,
                    GeneratedDocument.id != document_id,
                    GeneratedDocument.created_at < d["created_at"],
                )
                .order_by(GeneratedDocument.created_at.desc())
                .limit(1)
            )
        if not old:
            return {"previous_id": None, "fields": [], "paragraph_diff": []}
        fields = [
            {"field": k, "old": old.content.get("facts", {}).get(k), "new": v}
            for k, v in d["content"].get("facts", {}).items()
            if old.content.get("facts", {}).get(k) != v
        ]
        before = [s["text"] for s in old.content.get("sections", [])]
        after = [s["text"] for s in d["content"].get("sections", [])]
        return {
            "previous_id": str(old.id),
            "fields": fields,
            "paragraph_diff": list(unified_diff(before, after, lineterm="")),
        }

    @app.get("/api/admin/bonds/{bond_id}/source-documents")
    def source_list(bond_id: UUID, request: Request):
        actor_for(request, {"admin"})
        return rt.rag.list_sources(bond_id)

    @app.get("/api/admin/source-documents/{document_id}/raw")
    def source_raw(document_id: UUID, request: Request):
        actor_for(request, {"admin"})
        with Session(app.state.engine) as session:
            doc = session.get(SourceDocument, document_id)
            if not doc or doc.dataset != app.state.settings.data_mode:
                raise AppError("NOT_FOUND", "找不到來源。", 404)
            raw = session.get(RawFile, doc.raw_record_id)
            if not raw or raw.dataset != app.state.settings.data_mode:
                raise AppError("NOT_FOUND", "找不到來源。", 404)
            data = rt.rag.store.read(raw)
            return Response(
                data,
                media_type="application/octet-stream",
                headers={
                    "Content-Disposition": 'attachment; filename="'
                    + str(doc.id)
                    + '.bin"',
                    "X-Content-SHA256": raw.sha256,
                },
            )

    @app.post("/api/admin/bonds/{bond_id}/source-documents")
    def source_input(bond_id: UUID, body: SourceInput, request: Request):
        actor = actor_for(request, {"admin"})
        rt.master.get(bond_id)
        identity = None
        if body.revises_document_id:
            with Session(app.state.engine) as session:
                previous = session.get(SourceDocument, body.revises_document_id)
                if (
                    not previous
                    or previous.dataset != actor.dataset
                    or previous.bond_id != bond_id
                ):
                    raise AppError("NOT_FOUND", "找不到適用來源版本。", 404)
                latest = session.scalar(
                    select(SourceDocument.id)
                    .where(
                        SourceDocument.dataset == actor.dataset,
                        SourceDocument.bond_id == bond_id,
                        SourceDocument.source_key == previous.source_key,
                    )
                    .order_by(SourceDocument.revision.desc())
                    .limit(1)
                )
                if latest != previous.id:
                    raise AppError("STALE_SOURCE", "已有新來源版本，請重新開啟。", 409)
                identity = previous.source_key
        doc = rt.rag.register(
            bond_id,
            body.text.encode(),
            body.media_type,
            body.title,
            body.language,
            source_key=body.source_key,
            required=body.required,
            _source_identity=identity,
            origin="manual",
        )
        app.state.auth.audit(
            actor, "source_import", str(doc.id), {"lifecycle": doc.lifecycle}
        )
        result = rt.rag.source_view(doc)
        result["indexing"] = (
            rt.documents.request_index(bond_id)
            if doc.lifecycle == "active"
            else {
                "status": "needs_data",
                "message": "原始證據已保存，請處理來源錯誤或人工政策。",
            }
        )
        return result

    @app.post("/api/admin/source-documents/{document_id}/state")
    def source_state(document_id: UUID, body: SourceState, request: Request):
        actor = actor_for(request, {"admin"})
        return rt.rag.change_source(document_id, body, actor)

    @app.post("/api/admin/bonds/{bond_id}/reindex")
    def source_reindex(bond_id: UUID, request: Request):
        actor = actor_for(request, {"admin"})
        rt.rag.build(bond_id)
        rt.documents.consume_changes()
        app.state.auth.audit(actor, "source_reindex", str(bond_id))
        return rt.rag.status(bond_id)

    @app.post("/api/admin/bonds/{bond_id}/corrections")
    def fact_correction(bond_id: UUID, body: FactCorrection, request: Request):
        from bond_agent.master_data.corrections import correct

        actor = actor_for(request, {"admin"})
        result = correct(rt.master, bond_id, body, actor)
        rt.documents.consume_changes()
        return result

    @app.post("/api/admin/sec/ingest", status_code=202)
    def sec_import(body: SecImport, request: Request):
        actor = actor_for(request, {"admin"})
        if actor.dataset != "live":
            raise AppError("LIVE_ONLY", "請在 live 實例匯入 SEC 文件。", 409)
        if not body.bond_mapping_confirmed:
            raise AppError("MAPPING_REQUIRED", "須人工確認該申報文件適用此債券。", 422)
        rt.master.get(body.bond_id)
        job = rt.queue.enqueue(
            "sec", body.model_dump(mode="json"), "sec:" + str(body.request_id)
        )
        return job_view(job)
