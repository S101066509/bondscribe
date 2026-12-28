"""Explicit administrative recovery of derived report search indexes."""

from typing import Literal
from uuid import UUID

from fastapi import Query, Request

from bond_agent.auth import actor_for


def install_report_management(app):
    if getattr(app.state, "report_management_installed", False):
        return
    app.state.report_management_installed = True
    service = app.state.runtime.reports

    @app.get("/api/admin/report-indexes")
    def report_indexes(
        request: Request,
        status: Literal["failed", "pending", "indexing", "ready", "stale"]
        | None = None,
        limit: int = Query(100, ge=1, le=100),
        offset: int = Query(0, ge=0, le=1000000),
    ):
        actor_for(request, {"admin"})
        return service.list_indexes(status, limit, offset)

    @app.get("/api/admin/reports/{document_id}/index")
    def report_index_status(document_id: UUID, request: Request):
        actor_for(request, {"admin"})
        return service.status(document_id)

    @app.post("/api/admin/reports/{document_id}/reindex", status_code=202)
    def retry_report_index(document_id: UUID, request: Request):
        actor = actor_for(request, {"admin"})
        return service.retry(document_id, actor=actor)
