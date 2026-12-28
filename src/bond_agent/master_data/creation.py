"""Create-only manual terms; existing issuer authority is never re-observed."""

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.models import AuditEvent, Issuer

MANUAL_ACTIONS = ("bond_created", "fact_corrected")


def require_admin(service, actor):
    if actor.role != "admin" or actor.dataset != service.dataset:
        raise AppError("FORBIDDEN", "需要此資料集管理權限。", 403)


def previous_result(session, dataset, context, action):
    previous = session.scalar(
        select(AuditEvent).where(
            AuditEvent.dataset == dataset,
            AuditEvent.action.in_(MANUAL_ACTIONS),
            AuditEvent.subject == context["request_id"],
        )
    )
    if previous is None:
        return None
    if (
        previous.action != action
        or previous.detail.get("payload_hash") != context["payload_hash"]
    ):
        raise AppError(
            "IDEMPOTENCY_CONFLICT", "相同操作識別已用於不同操作或內容。", 409
        )
    return previous.detail["result"]


def create(service, body, actor):
    require_admin(service, actor)
    # Keep service callers under the same strict contract as HTTP callers.
    from bond_agent.platform.routes import ManualBondCreate

    body = ManualBondCreate.model_validate(
        body.model_dump(mode="json", exclude_unset=True)
        if hasattr(body, "model_dump")
        else body
    )
    if body.effective_at > utcnow():
        raise AppError("INVALID_CREATION", "有效時間不得晚於目前。", 422)
    supplied = body.model_dump(mode="json", exclude_unset=True)
    context = {
        "actor": actor,
        "request_id": str(body.request_id),
        "payload_hash": digest(
            [service.dataset, actor.actor_id, body.model_dump(mode="json")]
        ),
        "reason": body.reason,
        "issuer_id": body.issuer_id,
    }
    with Session(service.engine) as session:
        previous = previous_result(session, service.dataset, context, "bond_created")
        if previous is not None:
            return previous
        if body.issuer_id is not None:
            issuer = session.scalar(
                select(Issuer).where(
                    Issuer.id == body.issuer_id, Issuer.dataset == service.dataset
                )
            )
            if issuer is None:
                raise AppError("NOT_FOUND", "找不到發行人。", 404)
            identity = {
                "issuer_code": issuer.code,
                "issuer_name": issuer.name,
                "issuer_country": issuer.country,
            }
        else:
            identity = {
                key: getattr(body, key)
                for key in ("issuer_code", "issuer_name", "issuer_country")
            }
    from bond_agent.master_data.service import TERMS

    record = {
        **{key: getattr(body, key) for key in TERMS},
        **identity,
        "issue_date": body.issue_date.isoformat(),
        "maturity_date": body.maturity_date.isoformat(),
        "bond_code": body.bond_code,
        "effective_at": body.effective_at.isoformat(),
        "sequence": 1,
        "event_type": "terms",
        "manual_input": supplied,
    }
    service.apply(record, creation_context=context)
    return context["result"]


def list_issuers(service, actor, *, offset=0, limit=100, query=""):
    require_admin(service, actor)
    if not 0 <= offset <= 1000000 or not 1 <= limit <= 100 or len(query) > 120:
        raise AppError("INVALID_PAGE", "發行人分頁參數不合法。", 422)
    conditions = [Issuer.dataset == service.dataset]
    if query.strip():
        conditions.append(
            or_(
                Issuer.code.icontains(query.strip(), autoescape=True),
                Issuer.name.icontains(query.strip(), autoescape=True),
            )
        )
    with Session(service.engine) as session:
        total = session.scalar(
            select(func.count()).select_from(Issuer).where(*conditions)
        )
        rows = list(
            session.scalars(
                select(Issuer)
                .where(*conditions)
                .order_by(Issuer.code, Issuer.id)
                .offset(offset)
                .limit(limit)
            )
        )
        items = [
            {
                "id": str(row.id),
                "issuer_code": row.code,
                "issuer_name": row.name,
                "issuer_country": row.country,
            }
            for row in rows
        ]
    return {
        "items": items,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(items) < total,
    }
