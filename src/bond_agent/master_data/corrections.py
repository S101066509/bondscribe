"""Administrator corrections use the same locked fact writer and immutable journal."""

from uuid import UUID

from sqlalchemy.orm import Session

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.master_data.service import TERMS
from bond_agent.master_data.terms import terms_payload
from bond_agent.models import Bond, Issuer


def correct(service, bond_id, body, actor):
    if actor.role != "admin" or actor.dataset != service.dataset:
        raise AppError("FORBIDDEN", "需要此資料集管理權限。", 403)
    if body.effective_at > utcnow():
        raise AppError("INVALID_CORRECTION", "有效時間不得晚於目前。", 422)
    group = body.group
    with Session(service.engine) as session:
        bond = session.get(Bond, UUID(str(bond_id)))
        if not bond or bond.dataset != service.dataset:
            raise AppError("NOT_FOUND", "找不到債券。", 404)
        issuer = session.get(Issuer, bond.issuer_id)
        fields = body.fields
        if group == "terms":
            if not fields or set(fields) - set(TERMS):
                raise AppError("INVALID_FACT", "條款欄位不合法。", 422)
            for key, value in fields.items():
                if key == "callable":
                    valid = isinstance(value, bool)
                elif key == "payment_frequency":
                    valid = (
                        isinstance(value, int)
                        and not isinstance(value, bool)
                        and 1 <= value <= 366
                    )
                else:
                    valid = isinstance(value, str) and 1 <= len(value) <= 200
                if not valid:
                    raise AppError("INVALID_FACT", "更正欄位的型別或長度不合法。", 422)
            # Legacy precision must be re-attested explicitly, never copied as proof.
            if (
                not service.get(bond.id, session)["precision_verified"]
                and "coupon_rate_pct" not in fields
            ):
                raise AppError(
                    "ORIGINAL_INPUT_REQUIRED", "請依原始證據補入確切票息。", 422
                )
        elif group in {"issue_rating", "issuer_rating"}:
            if set(fields) != {"agency", "rating", "scale"} or any(
                not isinstance(v, str) or not 1 <= len(v) <= 80 for v in fields.values()
            ):
                raise AppError("INVALID_FACT", "評等須含agency、rating與scale。", 422)
        elif group == "market" and (
            not fields
            or set(fields) - {"price_per_100", "as_of", "currency", "yield_pct"}
        ):
            raise AppError("INVALID_FACT", "行情欄位不合法。", 422)
        sequence = (
            issuer.rating_sequence
            if group == "issuer_rating"
            else bond.sequences.get(group, 0)
        )
        record = {
            **bond.facts,
            **terms_payload(bond.facts),
            "bond_code": bond.code,
            "issuer_code": issuer.code,
            "issuer_name": issuer.name,
            "issuer_country": issuer.country,
            "issuer_rating": issuer.rating,
            "effective_at": body.effective_at.isoformat(),
            "sequence": sequence + 1,
            "event_type": group,
            "manual_input": body.model_dump(mode="json"),
        }
        if group == "terms":
            record.update(fields)
        else:
            record[group] = (
                {**record.get(group, {}), **fields} if group == "market" else fields
            )
        # Unrelated market data are not re-observed by a core correction.
        if group != "market":
            record.pop("market", None)
        context = {
            "actor": actor,
            "request_id": str(body.request_id),
            "group": group,
            "expected_revision": body.expected_revision,
            "expected_sequence": sequence,
            "payload_hash": digest(
                [str(bond.id), body.model_dump(mode="json"), actor.actor_id]
            ),
            "reason": body.reason,
        }
    service.apply(record, manual_context=context)
    return context["result"]
