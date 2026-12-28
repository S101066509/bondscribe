"""Explicit public finance routes; no anonymous alias of maintenance endpoints."""

import hashlib
import hmac
import secrets
import time
from uuid import UUID

from fastapi import Query, Request

from bond_agent.contracts import ActorContext
from bond_agent.errors import AppError
from bond_agent.generation.download_names import product_download_filename

COOKIE = "bond_visitor"
VISITOR_SECONDS = 86400


def visitor(request):
    settings = request.app.state.settings
    if not settings.public_access_enabled:
        raise AppError("UNAUTHORIZED", "請先登入。", 401)
    key = hashlib.sha256(
        (
            "public-visitor:"
            + settings.data_mode
            + ":"
            + settings.poc_admin_token.get_secret_value()
        ).encode()
    ).digest()
    raw = request.cookies.get(COOKIE, "")
    parts = raw.split(".")
    valid = False
    if len(parts) == 3 and len(raw) < 160:
        identity, expiry, supplied = parts
        payload = identity + "." + expiry
        expected = hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
        valid = (
            len(identity) == 32
            and all(c in "0123456789abcdef" for c in identity)
            and expiry.isascii()
            and expiry.isdecimal()
            and len(expiry) <= 12
            and time.time() < int(expiry) <= time.time() + VISITOR_SECONDS + 60
            and hmac.compare_digest(supplied.encode(), expected.encode())
        )
    if not valid:
        identity = secrets.token_hex(16)
        payload = identity + "." + str(int(time.time()) + VISITOR_SECONDS)
        raw = (
            payload + "." + hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
        )
        request.state.new_visitor_cookie = raw
    return ActorContext(
        actor_id="visitor-" + identity, role="viewer", dataset=settings.data_mode
    )


def available_document(documents, bond_id):
    """Describe scoped current work without enqueueing or exposing its journal."""
    from datetime import datetime

    from sqlalchemy import String, cast, func, or_, select
    from sqlalchemy.orm import Session

    from bond_agent.contracts import digest, utcnow
    from bond_agent.freshness import group_checks, source_check
    from bond_agent.models import (
        AutomationCase,
        Bond,
        GeneratedDocument,
        Issuer,
        Job,
        RawFile,
        SourceDocument,
    )

    try:
        identifier = UUID(str(bond_id))
    except (ValueError, TypeError) as error:
        raise AppError("NOT_FOUND", "找不到債券。", 404) from error

    def result(status, message, **fields):
        return {
            "status": status,
            "message": message,
            "synthetic": documents.dataset == "demo",
            **fields,
        }

    with Session(documents.engine) as session:
        bond = session.scalar(
            select(Bond).where(Bond.id == identifier, Bond.dataset == documents.dataset)
        )
        if bond is None:
            raise AppError("NOT_FOUND", "找不到債券。", 404)
        identities = list(
            session.scalars(
                select(GeneratedDocument.id)
                .where(
                    GeneratedDocument.dataset == documents.dataset,
                    GeneratedDocument.bond_id == identifier,
                    GeneratedDocument.status == "published",
                )
                .order_by(GeneratedDocument.created_at.desc())
                .limit(20)
            )
        )
    # detail owns the persisted template, source policy and freshness guard.
    for identity in identities:
        detail = documents.detail(identity)
        if detail.get("downloadable"):
            return result("ready", "說明書已可閱讀及下載。", document_id=str(identity))
    with Session(documents.engine) as session:
        bond = session.scalar(
            select(Bond).where(Bond.id == identifier, Bond.dataset == documents.dataset)
        )
        current_job = None
        try:
            manifest = documents.manifest(identifier, session)
            identity = documents.identity(manifest)
            jobs = list(
                session.scalars(
                    select(Job).where(
                        Job.dataset == documents.dataset,
                        Job.kind == "document",
                        Job.payload["bond_id"].astext == str(identifier),
                        Job.payload["content_key"].astext == identity.content_key,
                        Job.payload["manifest_hash"].astext == digest(manifest),
                        Job.payload["model_config_hash"].astext
                        == identity.model_config_hash,
                    )
                )
            )
            current_job = (
                max(
                    jobs,
                    key=lambda job: (
                        job.payload.get("rebuild_seq", 0),
                        job.created_at,
                        job.id,
                    ),
                )
                if jobs
                else None
            )
        except AppError:
            # No current executable identity: do not reuse an obsolete job.
            pass
        if current_job:
            current_document = session.scalar(
                select(GeneratedDocument).where(
                    GeneratedDocument.dataset == documents.dataset,
                    GeneratedDocument.job_id == current_job.id,
                )
            )
            if current_document and current_document.status == "withdrawn":
                return result(
                    "needs_data", "此說明書版本已撤回，待管理者修正或重新產稿。"
                )
        if current_job and current_job.status in {"queued", "running"}:
            message = "說明書工作已排隊，等待處理及原文檢核。"
            if (
                current_job.status == "running"
                and current_job.lease_until
                and current_job.lease_until > utcnow()
            ):
                message = "說明書正在生成及核對原文，尚未發布。"
            # Public clients have no private job polling endpoint.
            return result("pending", message)

        checks = group_checks(bond, session.get(Issuer, bond.issuer_id))
        checks["sources"] = source_check(session, bond.id, documents.dataset)
        required = documents.required_groups(bond, session)
        expired = False
        for group in required:
            stamp = checks.get(group)
            stamp = datetime.fromisoformat(stamp) if isinstance(stamp, str) else stamp
            if (
                stamp
                and stamp.tzinfo
                and (utcnow() - stamp).total_seconds()
                > documents.settings.source_freshness_seconds
            ):
                expired = True
        if current_job and current_job.status == "failed":
            code = current_job.result.get("error_code")
            if code in {
                "VALIDATION_FAILED",
                "UNSUPPORTED_CLAIM",
                "UNKNOWN_CITATION",
                "UNBOUND_FACT_VALUE",
                "FACT_BINDING_MISMATCH",
            }:
                message = "上次生成未通過原文驗證，尚未發布，需管理者處理。"
            elif code in {"MODEL_SCHEMA_FAILED", "MODEL_OUTPUT_INCOMPLETE"}:
                message = "上次生成的格式或完整性未通過檢核，尚未發布，需管理者處理。"
            else:
                message = "上次說明書生成未完成，需管理者檢查失敗工作。"
            if expired:
                message += "資料核對也已逾期。"
            return result("needs_data", message)
        if expired:
            source = "sec" if documents.dataset == "live" else "fixture"
            covered = False
            if source == "sec":
                from bond_agent.ingestion.scheduling import sec_targets

                covered = any(
                    target["bond_id"] == str(identifier)
                    for target in sec_targets(session, documents.dataset)
                )
            else:
                reference = bond.provenance.get("terms", {}).get("raw_record_id")
                raw = session.get(RawFile, UUID(reference)) if reference else None
                covered = bool(raw and raw.source == "fixture")
            recheck = (
                covered
                and session.scalar(
                    select(Job.id)
                    .where(
                        Job.dataset == documents.dataset,
                        Job.kind == "sync",
                        Job.status.in_(["queued", "running"]),
                        Job.payload["source"].astext == source,
                    )
                    .limit(1)
                )
                is not None
            )
            message = "說明書所需資料核對已逾期，目前無法提供有效版本。"
            message += (
                "目前已排入核對，完成後請再查詢。"
                if recheck
                else "請管理者核對來源與資料。"
            )
            return result("needs_data", message)
        if checks["sources"] is None:
            # A missing successful check also means quarantined, withdrawn,
            # unchecked or not-yet-indexed evidence. Do not turn those states
            # into an instruction to upload an original we already retain.
            has_source_record = session.scalar(
                select(SourceDocument.id)
                .where(
                    SourceDocument.dataset == documents.dataset,
                    SourceDocument.bond_id == identifier,
                )
                .limit(1)
            ) is not None
            if not has_source_record:
                has_source_record = session.scalar(
                    select(AutomationCase.id)
                    .join(
                        RawFile,
                        or_(
                            AutomationCase.raw_record_id == RawFile.id,
                            AutomationCase.attachments.contains(
                                func.jsonb_build_array(
                                    func.jsonb_build_object(
                                        "raw_id", cast(RawFile.id, String)
                                    )
                                )
                            ),
                        ),
                    )
                    .where(
                        AutomationCase.dataset == documents.dataset,
                        RawFile.dataset == documents.dataset,
                        or_(
                            AutomationCase.bond_id == identifier,
                            AutomationCase.details["imported_bond_ids"].contains(
                                [str(identifier)]
                            ),
                            AutomationCase.details["supporting_bond_ids"].contains(
                                [str(identifier)]
                            ),
                        ),
                    )
                    .limit(1)
                ) is not None
            if has_source_record:
                return result(
                    "needs_data",
                    "已保存原文紀錄，但來源或索引目前不可用。"
                    "可查看資料處理狀態與來源設定，無須重傳相同檔案。",
                )
            return result(
                "needs_data", "目前尚缺適用原文，請管理者確認或補入來源後再產生說明書。"
            )
        return result(
            "needs_data", "已保存原文紀錄，目前尚未產生可用說明書，可查看系統處理狀態。"
        )


def install_public(app):
    from bond_agent.auth import actor_for

    allowed = {
        "/api/context",
        "/api/bonds",
        "/api/bonds/{bond_id}",
        "/api/bond-catalog",
        "/api/query",
        "/api/chat/stream",
        "/api/conversations",
        "/api/conversations/{conversation_id}",
        "/api/conversations/{conversation_id}/archive",
        "/api/sources/{chunk_id}",
        "/api/source-documents/{document_id}",
    }
    for route in list(app.routes):
        if getattr(route, "path", None) in allowed:
            app.add_api_route(
                "/api/public" + route.path.removeprefix("/api"),
                route.endpoint,
                methods=list(route.methods),
                response_model=route.response_model,
                status_code=route.status_code,
                name="public_" + route.name,
            )

    @app.get("/api/public/documents")
    def documents(request: Request):
        from bond_agent.generation.public_products import PublicProducts

        actor_for(request)
        rt = app.state.runtime
        products = PublicProducts(app.state.engine, app.state.settings)
        ids = [document.id for document in products.documents()]
        data = [rt.documents.detail(identity) for identity in ids]
        summaries = []
        for item in data:
            if item.get("status") != "published" or not item.get("downloadable"):
                continue
            # Display labels belong to this immutable report, independent of
            # whichever page of the bond catalog the client has loaded.
            content = item.get("content")
            facts = content.get("facts") if isinstance(content, dict) else None
            facts = facts if isinstance(facts, dict) else {}
            summaries.append(
                {
                    **{
                        k: v
                        for k, v in item.items()
                        if k not in {"decision", "withdrawal", "content", "manifest", "validation"}
                    },
                    **{
                        field: facts.get(field)
                        for field in (
                            "issuer_name",
                            "currency",
                            "coupon_rate_pct",
                            "maturity_date",
                        )
                    },
                }
            )
        return summaries

    @app.get("/api/public/bonds/{bond_id}/document")
    def bond_document(bond_id: UUID, request: Request):
        from bond_agent.generation.public_products import PublicProducts

        actor_for(request)
        products = PublicProducts(app.state.engine, app.state.settings)
        return products.view(products.require(bond_id))

    @app.get("/api/public/documents/{document_id}")
    def detail(document_id: UUID, request: Request):
        from bond_agent.generation.public_products import PublicProducts

        actor_for(request)
        products = PublicProducts(app.state.engine, app.state.settings)
        products.require(document_id=document_id)
        data = app.state.runtime.documents.detail(document_id)
        if data["status"] != "published" or not data.get("downloadable"):
            raise AppError("NOT_FOUND", "目前沒有可用的說明書版本。", 404)
        return {
            k: v
            for k, v in data.items()
            if k not in {"validation", "decision", "withdrawal", "draft_refs", "prepared_refs"}
        }

    @app.get("/api/public/documents/{document_id}/download")
    def download(document_id: UUID, request: Request, format: str = "docx"):
        from fastapi.responses import FileResponse

        from bond_agent.generation.public_products import PublicProducts

        actor_for(request)
        if format not in {"md", "html", "docx"}:
            raise AppError("INVALID_FORMAT", "不支援此檔案格式。", 422)
        PublicProducts(app.state.engine, app.state.settings).require(document_id=document_id)
        path = app.state.runtime.documents.download(document_id, format)
        return FileResponse(
            path,
            filename=product_download_filename(
                app.state.runtime.documents.detail(document_id), format
            ),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/public/fact-sources/{bond_id}/snapshots/{snapshot_id}")
    def fact_source(bond_id: UUID, snapshot_id: UUID, request: Request, group: str):
        from sqlalchemy.orm import Session

        from bond_agent.master_data.evidence import GROUPS, source
        from bond_agent.retrieval.financial_evidence import public_fact_source

        actor_for(request)
        if group not in GROUPS:
            raise AppError("INVALID_GROUP", "不支援此事實群組。", 422)
        with Session(app.state.engine) as session:
            pinned = source(session, app.state.settings, bond_id, snapshot_id, group)
            return public_fact_source(session, app.state.settings, bond_id, pinned)

    @app.get("/api/public/reports/search")
    async def reports(
        request: Request,
        q: str = Query(default="", max_length=500),
        limit: int = Query(default=12, ge=1, le=20),
    ):
        actor = actor_for(request)
        from bond_agent.retrieval.chat import blocking

        permits = app.state.query_permits
        permits.acquire(actor.actor_id)
        try:

            def search():
                from bond_agent.generation.report_search import ReportSearch

                return ReportSearch(app.state.engine, app.state.settings).search(
                    q, limit=limit, public_only=True
                )

            return await blocking(search)
        finally:
            permits.release(actor.actor_id)
