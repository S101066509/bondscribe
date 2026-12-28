from pathlib import PurePath
from urllib.parse import unquote
from uuid import UUID

from fastapi import Query, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from bond_agent.auth import actor_for
from bond_agent.automation.schemas import (
    CompanyMapping,
    ExcludeCase,
    TargetCreate,
    TargetPatch,
)
from bond_agent.errors import AppError
from bond_agent.models import RawFile
from bond_agent.platform.routes import job_view
from bond_agent.rag.limits import MAX_RAW_BYTES


def install_automation(app):
    service = app.state.runtime.automation

    def audit(actor, action, subject, detail=None):
        app.state.auth.audit(actor, action, str(subject), detail or {})

    @app.get("/api/admin/automation/targets")
    def targets(request: Request):
        actor_for(request, {"admin", "reviewer"})
        return service.targets()

    @app.get("/api/admin/automation/company-lookup")
    def company_lookup(
        request: Request,
        q: str = Query(default="", max_length=120),
        limit: int = Query(default=10, ge=1, le=25),
    ):
        actor_for(request, {"admin", "reviewer"})
        from sqlalchemy import select

        from bond_agent.automation.company_lookup import lookup_companies
        from bond_agent.ingestion.sec import SecEdgarProvider
        from bond_agent.models import SourceConfig

        provider = None
        with Session(service.engine) as session:
            cfg = session.scalar(
                select(SourceConfig).where(
                    SourceConfig.dataset == service.dataset,
                    SourceConfig.source_id == "sec",
                )
            )
            if cfg is not None:
                try:
                    sec_cfg = cfg.config or {}
                    provider = SecEdgarProvider(
                        {
                            "enabled": cfg.enabled,
                            "organization": sec_cfg.get("organization", ""),
                            "contact_email": sec_cfg.get("contact_email", ""),
                            "license_acknowledged": sec_cfg.get("license_acknowledged", False),
                        }
                    )
                except AppError:
                    provider = None
        items = lookup_companies(q, sec_provider=provider, limit=limit)
        return {"query": q.strip(), "items": items}

    @app.post("/api/admin/automation/targets")
    def create_target(body: TargetCreate, request: Request):
        actor = actor_for(request, {"admin"})
        result = service.create_target(body)
        audit(actor, "company_target_created", result["id"], {"cik": result["cik"]})
        return result

    @app.patch("/api/admin/automation/targets/{identifier}")
    def update_target(identifier: UUID, body: TargetPatch, request: Request):
        actor = actor_for(request, {"admin"})
        result = service.update_target(identifier, body)
        audit(
            actor,
            "company_target_updated",
            identifier,
            body.model_dump(exclude_unset=True),
        )
        return result

    @app.post("/api/admin/automation/targets/{identifier}/sync", status_code=202)
    def sync_target(identifier: UUID, request: Request):
        actor = actor_for(request, {"admin"})
        job = service.request_target(identifier)
        audit(actor, "company_target_sync", identifier, {"job_id": str(job.id)})
        return job_view(job)

    @app.get("/api/admin/automation/cases")
    def cases(
        request: Request,
        limit: int = Query(100, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ):
        actor_for(request, {"admin", "reviewer"})
        return service.cases(limit, offset)

    @app.post("/api/admin/automation/cases/{identifier}/mapping", status_code=202)
    def map_company(identifier: UUID, body: CompanyMapping, request: Request):
        actor = actor_for(request, {"admin"})
        from bond_agent.automation.company_mapping import map_company

        return map_company(service, identifier, body, actor)

    @app.post("/api/admin/automation/cases/{identifier}/exclude")
    def exclude_case(identifier: UUID, body: ExcludeCase, request: Request):
        actor = actor_for(request, {"admin"})
        result = service.exclude_case(identifier, body.reason)
        audit(actor, "automation_case_excluded", identifier, {"reason": body.reason})
        return result

    @app.get("/api/admin/automation/cases/{identifier}/raw")
    def raw_case(identifier: UUID, request: Request, raw_id: UUID | None = None):
        actor_for(request, {"admin", "reviewer"})
        with Session(service.engine) as session:
            case = service._case(session, identifier)
            try:
                attachments = [UUID(a["raw_id"]) for a in case.attachments]
            except (KeyError, TypeError, ValueError) as error:
                raise AppError(
                    "NOT_FOUND", "找不到此案件的適用原始證據。", 404
                ) from error
            allowed = {
                case.raw_record_id,
                *attachments,
            }
            selected = (
                raw_id
                or case.raw_record_id
                or (attachments[0] if attachments else None)
            )
            if not selected or selected not in allowed:
                raise AppError("NOT_FOUND", "找不到此案件的適用原始證據。", 404)
            raw = session.get(RawFile, selected)
            if not raw or raw.dataset != service.dataset:
                raise AppError("NOT_FOUND", "找不到原始證據。", 404)
            data = service.store.read(raw)
        return Response(
            data,
            media_type="application/octet-stream",
            headers={"Content-Disposition": "attachment; filename=source-evidence.bin"},
        )

    @app.post("/api/admin/automation/cases/{identifier}/retry", status_code=202)
    def retry_case(identifier: UUID, request: Request):
        actor = actor_for(request, {"admin"})
        job = service.retry_case(identifier)
        audit(actor, "automation_case_retry", identifier, {"job_id": str(job.id)})
        return job_view(job)

    @app.post("/api/admin/automation/uploads")
    async def upload(
        request: Request,
        bond_id: UUID | None = None,
        case_id: UUID | None = None,
        target_id: UUID | None = None,
    ):
        actor = actor_for(request, {"admin"})
        media_type = request.headers.get("content-type", "").split(";")[0].lower()
        if media_type not in {"application/pdf", "text/html", "text/plain"}:
            raise AppError(
                "UNSUPPORTED_MEDIA_TYPE", "請上傳 PDF、HTML 或純文字原檔。", 415
            )
        filename = PurePath(
            unquote(request.headers.get("x-filename", "source-document"))
        ).name
        if not filename or len(filename) > 200 or any(ord(c) < 32 for c in filename):
            raise AppError("INVALID_FILENAME", "檔案名稱不合法。", 422)
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > MAX_RAW_BYTES:
                raise AppError("SOURCE_TOO_LARGE", "上傳文件超過 20MiB 上限。", 413)
            data.extend(part)
        from starlette.concurrency import run_in_threadpool

        result = await run_in_threadpool(
            service.upload,
            bytes(data),
            media_type,
            filename,
            bond_id=bond_id,
            case_id=case_id,
            target_id=target_id,
        )
        audit(
            actor,
            "automation_file_uploaded",
            result["case_id"],
            {"filename": filename, "bytes": len(data)},
        )
        return result
