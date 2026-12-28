"""HTTP foundation. Business routers are installed by their owning modules."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from uuid import UUID, uuid4

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from bond_agent.errors import AppError
from bond_agent.settings import PROJECT_ROOT, Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(instance):
        async def expire_login_state():
            budget = instance.state.auth.login_budget
            while True:
                await asyncio.sleep(budget.MAINTENANCE_SECONDS)
                budget.expire()

        maintenance = asyncio.create_task(expire_login_state())
        try:
            yield
        finally:
            maintenance.cancel()
            with suppress(asyncio.CancelledError):
                await maintenance
            instance.state.engine.dispose()

    app = FastAPI(
        title="BondScribe",
        version=(PROJECT_ROOT / "VERSION").read_text().strip(),
        lifespan=lifespan,
    )
    app.state.settings = (
        Settings.model_validate(settings.model_dump())
        if settings is not None
        else Settings()
    )

    def error_response(request, code, message, status, details=None):
        request_id = getattr(request.state, "request_id", str(uuid4()))
        return JSONResponse(
            {
                "code": code,
                "message": message,
                "request_id": request_id,
                "details": details or {},
            },
            status_code=status,
            headers={"X-Request-ID": request_id},
        )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        try:
            request.state.request_id = str(
                UUID(request.headers.get("X-Request-ID", ""))
            )
        except ValueError:
            request.state.request_id = str(uuid4())
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin and origin not in {
                "http://127.0.0.1:3000",
                "http://localhost:3000",
                "http://127.0.0.1:3001",
                "http://localhost:3001",
                f"http://127.0.0.1:{app.state.settings.web_port}",
                f"http://localhost:{app.state.settings.web_port}",
            }:
                return error_response(request, "FORBIDDEN", "不允許此來源的操作。", 403)
        try:
            response = await call_next(request)
        except Exception as error:  # noqa: BLE001 - never expose unexpected exception inputs to a client
            logging.getLogger("uvicorn.error").error(
                "request_failed id=%s type=%s",
                request.state.request_id,
                type(error).__name__,
            )
            return error_response(
                request, "INTERNAL_ERROR", "處理失敗，請稍後重試。", 500
            )
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if getattr(request.state, "new_visitor_cookie", None):
            from bond_agent.platform.public_site import COOKIE, VISITOR_SECONDS

            response.set_cookie(
                COOKIE,
                request.state.new_visitor_cookie,
                max_age=VISITOR_SECONDS,
                httponly=True,
                samesite="strict",
                secure=request.url.scheme == "https",
                path="/",
            )
        logging.getLogger("uvicorn.error").info(
            "request_completed id=%s method=%s path=%s status=%s",
            request.state.request_id,
            request.method,
            request.url.path,
            response.status_code,
        )
        return response

    @app.exception_handler(AppError)
    async def app_error(request, error):
        response = error_response(
            request, error.code, error.message, error.status, error.details
        )
        if error.status == 429 and error.details.get("retry_after_seconds"):
            response.headers["Retry-After"] = str(error.details["retry_after_seconds"])
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        problems = [
            {"loc": list(e["loc"]), "type": e["type"], "message": e["msg"]}
            for e in error.errors()
        ]
        return error_response(
            request, "VALIDATION_ERROR", "請檢查輸入欄位。", 422, {"errors": problems}
        )

    @app.exception_handler(HTTPException)
    async def http_error(request, error):
        return error_response(
            request,
            "NOT_FOUND" if error.status_code == 404 else "HTTP_ERROR",
            "找不到此項目。" if error.status_code == 404 else "無法完成此請求。",
            error.status_code,
        )

    @app.get("/health/live")
    def live():
        return {"status": "ok", "version": app.version}

    @app.get("/health/ready")
    def ready():
        from sqlalchemy import text
        from sqlalchemy.exc import SQLAlchemyError

        try:
            with app.state.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return {
                "status": "ready",
                "version": app.version,
                "service": "bondscribe-api",
                "project_id": sha256(str(PROJECT_ROOT).encode()).hexdigest()[:12],
            }
        except SQLAlchemyError:
            return JSONResponse(
                {"status": "not_ready", "version": app.version}, status_code=503
            )

    from bond_agent.auth import install_auth

    install_auth(app)
    from bond_agent.ingestion.config import install_sources

    install_sources(app)

    from bond_agent.auth import actor_for
    from bond_agent.master_data.service import MasterData

    app.state.master = MasterData(app.state.engine, app.state.settings)

    @app.get("/api/bonds")
    def bonds(
        request: Request,
        offset: int = Query(default=0, ge=0, le=1000000),
        limit: int = Query(default=100, ge=1, le=100),
    ):
        actor_for(request)
        from bond_agent.generation.public_products import PublicProducts, public_surface

        if public_surface(request):
            ids = set(PublicProducts(app.state.engine, app.state.settings).bond_ids())
            return [b for b in app.state.master.list_bonds() if UUID(b["id"]) in ids][offset:offset + limit]
        return app.state.master.list_bonds(offset=offset, limit=limit)

    @app.get("/api/bonds/{bond_id}")
    def bond_detail(bond_id: UUID, request: Request):
        actor_for(request)
        from bond_agent.generation.public_products import PublicProducts, public_surface

        if public_surface(request):
            PublicProducts(app.state.engine, app.state.settings).require(bond_id)
        return app.state.master.get(bond_id)

    from bond_agent.retrieval.chat import install_chat

    install_chat(app)
    from bond_agent.platform.routes import install_business

    install_business(app)
    from bond_agent.automation.routes import install_automation

    install_automation(app)
    from bond_agent.generation.report_routes import install_report_management

    install_report_management(app)
    from bond_agent.platform.public_site import install_public

    install_public(app)
    from bond_agent.platform.body_limits import BodyLimitMiddleware

    app.add_middleware(BodyLimitMiddleware)
    return app


app = create_app()
