import hashlib
import re
import secrets
from datetime import timedelta
from typing import Literal

from fastapi import Request, Response
from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.contracts import DTO, ActorContext, Role, utcnow
from bond_agent.errors import AppError
from bond_agent.models import AuditEvent, AuthSession, UserAccount
from bond_agent.platform.login_budget import LoginBudget


def password_hash(value):
    salt = secrets.token_hex(16)
    hashed = hashlib.pbkdf2_hmac("sha256", value.encode(), salt.encode(), 310000).hex()
    return salt + "$" + hashed


def verify_password(value, stored):
    salt, hashed = stored.split("$", 1)
    return secrets.compare_digest(
        hashlib.pbkdf2_hmac("sha256", value.encode(), salt.encode(), 310000).hex(),
        hashed,
    )


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class LoginRequest(DTO):
    username: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=200)
    surface: Literal["user", "admin"] = "user"


class AccountRequest(DTO):
    username: str = Field(pattern=r"^[a-zA-Z0-9_.-]{3,40}$")
    password: str = Field(min_length=12, max_length=200)
    role: Role = "viewer"


class AuthService:
    def __init__(self, engine, settings):
        settings.validate_role_tokens()
        self.engine, self.settings = engine, settings
        self.login_budget = LoginBudget()
        self.attempts = self.login_budget.accounts

    def ensure_accounts(self):
        with Session(self.engine) as session, session.begin():
            for name, role, key in [
                ("user", "viewer", "poc_user_password"),
                ("admin", "admin", "poc_admin_password"),
            ]:
                value = getattr(self.settings, key).get_secret_value()
                if not value:
                    continue
                existing = session.scalar(
                    select(UserAccount.id).where(
                        UserAccount.dataset == self.settings.data_mode,
                        UserAccount.username == name,
                    )
                )
                if existing:
                    continue
                session.execute(
                    insert(UserAccount)
                    .values(
                        dataset=self.settings.data_mode,
                        username=name,
                        role=role,
                        password_hash=password_hash(value),
                        active=True,
                    )
                    .on_conflict_do_nothing(index_elements=["dataset", "username"])
                )

    def audit(self, actor, action, subject, detail=None):
        safe = {
            k: v
            for k, v in (detail or {}).items()
            if not any(
                part in k.lower()
                for part in ["password", "token", "key", "secret", "url"]
            )
        }
        with Session(self.engine) as session, session.begin():
            session.add(
                AuditEvent(
                    dataset=actor.dataset,
                    actor_id=actor.actor_id,
                    action=action,
                    subject=str(subject),
                    detail=safe,
                )
            )

    def login(self, body, request, response):
        # Forwarding headers are untrusted; the loopback proxy shares this budget.
        listener = request.scope.get("server")
        client = (
            "loopback"
            if listener and listener[0] in {"127.0.0.1", "::1", "localhost"}
            else request.client.host
            if request.client
            else "local"
        )
        self.login_budget.reserve(client, body.username)
        self.ensure_accounts()
        with Session(self.engine) as session, session.begin():
            user = session.scalar(
                select(UserAccount)
                .where(
                    UserAccount.dataset == self.settings.data_mode,
                    UserAccount.username == body.username,
                    UserAccount.active.is_(True),
                )
                .with_for_update()
            )
            if user is None or not verify_password(body.password, user.password_hash):
                raise AppError("INVALID_LOGIN", "帳號或密碼不正確。", 401)
            if body.surface == "admin" and user.role == "viewer":
                raise AppError("FORBIDDEN", "此帳號沒有後台權限。", 403)
            raw = secrets.token_urlsafe(40)
            session.add(
                AuthSession(
                    token_hash=token_hash(raw),
                    account_id=user.id,
                    dataset=self.settings.data_mode,
                    surface=body.surface,
                    expires_at=utcnow()
                    + timedelta(seconds=self.settings.session_seconds),
                )
            )
            actor = ActorContext(
                actor_id=str(user.id), role=user.role, dataset=user.dataset
            )
        cookie = (
            "bond_admin_session" if body.surface == "admin" else "bond_user_session"
        )
        response.set_cookie(
            cookie,
            raw,
            httponly=True,
            samesite="strict",
            max_age=self.settings.session_seconds,
            path="/",
        )
        self.login_budget.success(body.username)
        self.audit(actor, "login", body.surface)
        return actor

    def actor(self, request, roles=None):
        requested = request.query_params.get("dataset")
        if requested and requested != self.settings.data_mode:
            raise AppError("FORBIDDEN", "無權存取此資料集。", 403)
        bearer = request.headers.get("authorization", "")
        actor = None
        if (
            request.url.path.startswith("/api/public/")
            and "authorization" not in request.headers
            and roles is None
        ):
            from bond_agent.platform.public_site import visitor

            return visitor(request)
        if "authorization" in request.headers:
            scheme, separator, supplied = bearer.partition(" ")
            if (
                len(request.headers.getlist("authorization")) != 1
                or scheme.lower() != "bearer"
                or not separator
                or not supplied.isascii()
                or len(supplied) > 512
                or not re.fullmatch(r"[A-Za-z0-9\-._~+/]+=*", supplied)
            ):
                raise AppError("UNAUTHORIZED", "請先登入。", 401)
            for role in ["viewer", "reviewer", "admin"]:
                expected = getattr(
                    self.settings, "poc_" + role + "_token"
                ).get_secret_value()
                if expected and secrets.compare_digest(
                    supplied.encode("ascii"), expected.encode("utf-8")
                ):
                    actor = ActorContext(
                        actor_id="token-" + role,
                        role=role,
                        dataset=self.settings.data_mode,
                    )
                    break
        else:
            admin = (
                request.url.path.startswith("/api/admin")
                or request.headers.get("X-Bond-Surface") == "admin"
            )
            raw = request.cookies.get(
                "bond_admin_session" if admin else "bond_user_session"
            )
            if not raw:
                raw = request.cookies.get(
                    "bond_user_session" if admin else "bond_admin_session"
                )
            if raw:
                with Session(self.engine) as session:
                    login = session.scalar(
                        select(AuthSession).where(
                            AuthSession.token_hash == token_hash(raw),
                            AuthSession.dataset == self.settings.data_mode,
                            AuthSession.expires_at > utcnow(),
                        )
                    )
                    user = session.get(UserAccount, login.account_id) if login else None
                    if user and user.active:
                        request.state.must_change_password = user.must_change_password
                        actor = ActorContext(
                            actor_id=str(user.id), role=user.role, dataset=user.dataset
                        )
        if actor is None:
            raise AppError("UNAUTHORIZED", "請先登入。", 401)
        if roles and actor.role not in roles:
            raise AppError("FORBIDDEN", "此操作需要管理或覆核權限。", 403)
        if getattr(
            request.state, "must_change_password", False
        ) and request.url.path not in {
            "/api/context",
            "/api/auth/change-password",
            "/api/auth/logout",
        }:
            raise AppError(
                "PASSWORD_CHANGE_REQUIRED", "首次登入請先更改臨時密碼。", 403
            )
        return actor


def actor_for(request: Request, roles=None):
    return request.app.state.auth.actor(request, roles)


def install_auth(app):
    from bond_agent.db import make_engine

    app.state.engine = make_engine(app.state.settings)
    app.state.auth = AuthService(app.state.engine, app.state.settings)

    @app.post("/api/auth/login")
    def login(body: LoginRequest, request: Request, response: Response):
        return app.state.auth.login(body, request, response)

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        for name in ["bond_user_session", "bond_admin_session"]:
            raw = request.cookies.get(name)
            if raw:
                with Session(app.state.engine) as session, session.begin():
                    session.execute(
                        delete(AuthSession).where(
                            AuthSession.token_hash == token_hash(raw)
                        )
                    )
            response.delete_cookie(name, path="/")
        return {"status": "signed_out"}

    @app.get("/api/context")
    def context(request: Request):
        actor = actor_for(request)
        s = app.state.settings
        return {
            **actor.model_dump(),
            "version": app.version,
            "data_mode": s.data_mode,
            "llm_mode": s.llm_mode,
            "model": s.llm_model,
            "model_provider": s.llm_provider,
            "document_publication_mode": s.document_publication_mode,
            "authenticated": not request.url.path.startswith("/api/public/"),
            "anonymous": request.url.path.startswith("/api/public/"),
            "must_change_password": getattr(
                request.state, "must_change_password", False
            ),
        }

    @app.get("/api/admin/users")
    def users(request: Request):
        actor = actor_for(request, {"admin"})
        with Session(app.state.engine) as session:
            return [
                {
                    "id": str(u.id),
                    "username": u.username,
                    "role": u.role,
                    "active": u.active,
                    "must_change_password": u.must_change_password,
                }
                for u in session.scalars(
                    select(UserAccount)
                    .where(UserAccount.dataset == actor.dataset)
                    .order_by(UserAccount.username)
                )
            ]

    @app.post("/api/admin/users", status_code=201)
    def create_user(body: AccountRequest, request: Request):
        actor = actor_for(request, {"admin"})
        encoded = password_hash(body.password)
        with Session(app.state.engine) as session, session.begin():
            user = session.scalar(
                insert(UserAccount)
                .values(
                    dataset=actor.dataset,
                    username=body.username,
                    password_hash=encoded,
                    role=body.role,
                    must_change_password=True,
                )
                .on_conflict_do_nothing(index_elements=["dataset", "username"])
                .returning(UserAccount)
            )
            if user is None:
                raise AppError(
                    "ACCOUNT_EXISTS", "帳號已存在。", 409, {"field": "username"}
                )
            result = {"id": str(user.id), "username": user.username, "role": user.role}
            session.add(
                AuditEvent(
                    dataset=actor.dataset,
                    actor_id=actor.actor_id,
                    action="account_created",
                    subject=result["id"],
                    detail={"role": body.role, "first_change_required": True},
                )
            )
        return result

    from bond_agent.platform.accounts import install_accounts

    install_accounts(app)
