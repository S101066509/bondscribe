"""Small, transactional account lifecycle with session revocation and audit."""

from uuid import UUID

from pydantic import Field
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from bond_agent.contracts import DTO, Role
from bond_agent.errors import AppError
from bond_agent.models import AuditEvent, AuthSession, UserAccount


class PasswordChange(DTO):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=12, max_length=200)


class PasswordReset(DTO):
    new_password: str = Field(min_length=12, max_length=200)
    reason: str = Field(min_length=1, max_length=2000)


class AccountUpdate(DTO):
    role: Role | None = None
    active: bool | None = None
    reason: str = Field(min_length=1, max_length=2000)


def install_accounts(app):
    from fastapi import Request

    from bond_agent.auth import actor_for, password_hash, verify_password

    def record(session, actor, action, user, detail):
        session.add(
            AuditEvent(
                dataset=actor.dataset,
                actor_id=actor.actor_id,
                action=action,
                subject=str(user.id),
                detail=detail,
            )
        )

    def target(session, actor, user_id):
        # Serialize administrator changes, including independent last-admin targets.
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": "accounts:" + actor.dataset},
        )
        if not actor.actor_id.startswith("token-"):
            acting = session.get(UserAccount, UUID(actor.actor_id))
            if not acting or not acting.active or acting.role != "admin":
                raise AppError("FORBIDDEN", "需要有效管理者權限。", 403)
        user = session.scalar(
            select(UserAccount)
            .where(UserAccount.id == user_id, UserAccount.dataset == actor.dataset)
            .with_for_update()
        )
        if not user:
            raise AppError("NOT_FOUND", "找不到帳號。", 404)
        return user

    @app.post("/api/auth/change-password")
    def change_password(body: PasswordChange, request: Request):
        actor = actor_for(request)
        if actor.actor_id.startswith("token-"):
            raise AppError("USER_SESSION_REQUIRED", "請以個人帳號登入。", 403)
        app.state.auth.login_budget.reserve("password-change", actor.actor_id)
        with Session(app.state.engine) as session, session.begin():
            user = session.scalar(
                select(UserAccount)
                .where(
                    UserAccount.id == UUID(actor.actor_id),
                    UserAccount.dataset == actor.dataset,
                    UserAccount.active.is_(True),
                )
                .with_for_update()
            )
            if not user or not verify_password(
                body.current_password, user.password_hash
            ):
                raise AppError("INVALID_CREDENTIALS", "目前密碼不正確。", 401)
            if verify_password(body.new_password, user.password_hash):
                raise AppError(
                    "PASSWORD_UNCHANGED",
                    "新密碼須與目前密碼不同。",
                    422,
                    {"field": "new_password"},
                )
            user.password_hash = password_hash(body.new_password)
            user.must_change_password = False
            session.execute(
                delete(AuthSession).where(AuthSession.account_id == user.id)
            )
            record(session, actor, "password_changed", user, {"sessions_revoked": True})
        return {
            "status": "password_changed",
            "message": "密碼已更新；此帳號所有登入已撤銷，請重新登入。",
        }

    @app.patch("/api/admin/users/{user_id}")
    def update_account(user_id: UUID, body: AccountUpdate, request: Request):
        actor = actor_for(request, {"admin"})
        if not body.reason.strip() or (body.role is None and body.active is None):
            raise AppError("INVALID_ACCOUNT_UPDATE", "請填寫異動與原因。", 422)
        with Session(app.state.engine) as session, session.begin():
            user = target(session, actor, user_id)
            new_role = body.role if body.role is not None else user.role
            new_active = body.active if body.active is not None else user.active
            if (
                user.active
                and user.role == "admin"
                and (not new_active or new_role != "admin")
            ):
                count = session.scalar(
                    select(func.count())
                    .select_from(UserAccount)
                    .where(
                        UserAccount.dataset == actor.dataset,
                        UserAccount.active.is_(True),
                        UserAccount.role == "admin",
                    )
                )
                if count <= 1:
                    raise AppError(
                        "LAST_ADMIN_REQUIRED", "必須保留至少一位有效管理者。", 409
                    )
            changed = (user.role, user.active) != (new_role, new_active)
            before = {"role": user.role, "active": user.active}
            user.role, user.active = new_role, new_active
            if changed:
                session.execute(
                    delete(AuthSession).where(AuthSession.account_id == user.id)
                )
                record(
                    session,
                    actor,
                    "account_updated",
                    user,
                    {
                        "before": before,
                        "after": {"role": new_role, "active": new_active},
                        "reason": body.reason,
                        "sessions_revoked": True,
                    },
                )
        return {
            "status": "updated",
            "message": "帳號已更新；受影響帳號的登入已撤銷。"
            if changed
            else "帳號狀態未變更。",
        }

    @app.post("/api/admin/users/{user_id}/reset-password")
    def reset_password(user_id: UUID, body: PasswordReset, request: Request):
        actor = actor_for(request, {"admin"})
        if not body.reason.strip():
            raise AppError("REASON_REQUIRED", "請填寫重設原因。", 422)
        encoded = password_hash(body.new_password)
        with Session(app.state.engine) as session, session.begin():
            user = target(session, actor, user_id)
            user.password_hash = encoded
            user.must_change_password = True
            session.execute(
                delete(AuthSession).where(AuthSession.account_id == user.id)
            )
            record(
                session,
                actor,
                "password_reset",
                user,
                {
                    "reason": body.reason,
                    "sessions_revoked": True,
                    "first_change_required": True,
                },
            )
        return {
            "status": "reset",
            "message": "臨時密碼已重設，使用者下次登入須更改密碼。",
        }
