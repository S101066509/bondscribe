import re

from fastapi import Request
from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.auth import actor_for
from bond_agent.contracts import DTO
from bond_agent.errors import AppError
from bond_agent.models import SourceConfig


class SourceUpdate(DTO):
    enabled: bool = False
    organization: str = Field(default="", max_length=100)
    contact_email: str = Field(default="", max_length=200)
    license_acknowledged: bool = False

    @model_validator(mode="after")
    def valid(self):
        if "\n" in self.organization or "\r" in self.organization:
            raise ValueError("組織名稱不可換行")
        if self.enabled and (
            not self.organization.strip()
            or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", self.contact_email)
            or not self.license_acknowledged
        ):
            raise ValueError("啟用前須填組織、有效聯絡信箱及使用規範確認")
        return self


def ensure_sources(engine, dataset):
    with Session(engine) as s, s.begin():
        for source in ["fixture", "sec", "licensed"]:
            s.execute(
                insert(SourceConfig)
                .values(
                    dataset=dataset,
                    source_id=source,
                    enabled=source == "fixture" and dataset == "demo",
                    config={},
                )
                .on_conflict_do_nothing(index_elements=["dataset", "source_id"])
            )


def source_view(row):
    config = row.config
    missing = (
        [
            k
            for k in ["organization", "contact_email", "license_acknowledged"]
            if not config.get(k)
        ]
        if row.source_id == "sec"
        else ["organization_license", "provider_adapter"]
        if row.source_id == "licensed"
        else []
    )
    return {
        "source_id": row.source_id,
        "enabled": row.enabled,
        "organization": config.get("organization", ""),
        "contact_email": config.get("contact_email", ""),
        "license_acknowledged": config.get("license_acknowledged", False),
        "missing_fields": missing,
        "last_success_at": row.last_success_at,
        "last_attempt_at": row.last_attempt_at,
        "last_error": row.last_error,
        "reminder": "使用單位須自行取得資料授權或申請；由管理者完成設定後啟用。",
        "capability": "public_filings"
        if row.source_id == "sec"
        else "adapter_required"
        if row.source_id == "licensed"
        else "synthetic",
    }


def install_sources(app):
    from bond_agent.ingestion.scheduling import ScheduleUpdate, SourceScheduler

    scheduler = SourceScheduler(app.state.engine, app.state.settings)

    @app.get("/api/admin/sources")
    def sources(request: Request):
        actor_for(request, {"admin", "reviewer"})
        return scheduler.views()

    @app.put("/api/admin/sources/{source_id}/schedule")
    def schedule(source_id: str, body: ScheduleUpdate, request: Request):
        actor = actor_for(request, {"admin"})
        result = scheduler.configure(source_id, body)
        app.state.auth.audit(
            actor, "source_schedule_configured", source_id, body.model_dump()
        )
        return result

    @app.post("/api/admin/sources/{source_id}/sync", status_code=202)
    def sync(source_id: str, request: Request):
        from bond_agent.platform.routes import job_view

        actor = actor_for(request, {"admin"})
        job = scheduler.request(source_id)
        app.state.auth.audit(
            actor, "source_sync_requested", source_id, {"job_id": str(job.id)}
        )
        return job_view(job)

    @app.put("/api/admin/sources/{source_id}")
    def update_source(source_id: str, body: SourceUpdate, request: Request):
        actor = actor_for(request, {"admin"})
        if source_id != "sec":
            raise AppError(
                "ADAPTER_REQUIRED", "此來源需另行實作授權供應商接入器。", 409
            )
        ensure_sources(app.state.engine, actor.dataset)
        with Session(app.state.engine) as s, s.begin():
            row = s.scalar(
                select(SourceConfig)
                .where(
                    SourceConfig.dataset == actor.dataset,
                    SourceConfig.source_id == source_id,
                )
                .with_for_update()
            )
            row.enabled = body.enabled
            row.config = body.model_dump(exclude={"enabled"})
            s.flush()
            result = source_view(row)
        app.state.auth.audit(
            actor, "source_configured", source_id, {"enabled": body.enabled}
        )
        return result
