"""Versioned manual company metadata; original documents remain immutable evidence."""

import re
from contextlib import contextmanager
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select, text

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.models import (
    AuditEvent,
    AutomationCase,
    CompanyTarget,
    Issuer,
    Job,
    RawFile,
)

# ISO3166-1 alpha-2. No runtime dependency on the host's country/locale data.
_COUNTRY_CODES = (
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ "
    "BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR "
    "CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR "
    "GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU "
    "ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ "
    "LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ "
    "MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF "
    "PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI "
    "SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR "
    "TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW"
)
COUNTRIES = frozenset(_COUNTRY_CODES.split())

MAPPING_REASONS = frozenset(
    {
        "COMPANY_MAPPING_REQUIRED",
        "COMPANY_MAPPING_MISMATCH",
        "SOURCE_MAPPING_REQUIRED",
        "ISSUER_COUNTRY_REQUIRED",
        "ISSUER_CHANGED",
        "INVALID_CIK",
        "AMBIGUOUS_BOND_MAPPING",
        "COMPANY_MAPPING_CONFLICT",
    }
)


def referenced_ids(row):
    values = [
        row.raw_record_id,
        *(a.get("raw_id") for a in row.attachments if isinstance(a, dict)),
    ]
    identifiers = set()
    for value in values:
        if value:
            try:
                identifiers.add(UUID(str(value)))
            except (ValueError, TypeError, AttributeError):
                continue
    return identifiers


def target_version(target):
    return digest(
        {
            key: getattr(target, key)
            for key in (
                "id",
                "dataset",
                "cik",
                "ticker",
                "name",
                "year_from",
                "year_to",
                "enabled",
                "excluded",
            )
        }
    )


def case_version(row, target, raws):
    return digest(
        {
            "case": {
                key: getattr(row, key)
                for key in (
                    "id",
                    "dataset",
                    "identity",
                    "target_id",
                    "bond_id",
                    "raw_record_id",
                    "url",
                    "title",
                    "filename",
                    "status",
                    "reason",
                    "details",
                    "attachments",
                    "updated_at",
                )
            },
            "target": {
                key: getattr(target, key)
                for key in (
                    "id",
                    "dataset",
                    "cik",
                    "ticker",
                    "name",
                    "year_from",
                    "year_to",
                    "enabled",
                    "excluded",
                )
            }
            if target
            else None,
            "originals": sorted(
                (str(raw_id), raws[raw_id].sha256 if raw_id in raws else None)
                for raw_id in referenced_ids(row)
            ),
        }
    )


def can_map(row, has_original):
    return bool(
        has_original
        and not row.bond_id
        and row.status
        not in {"excluded", "collected", "supporting", "resolved", "succeeded"}
        and row.reason in MAPPING_REASONS
        and not row.details.get("imported_bond_ids")
    )


def merge_details(row, incoming):
    """A missing upstream value never erases a persisted manual confirmation."""
    details = {**row.details, **incoming}
    manual = row.details.get("manual_company_mapping")
    if not manual:
        return details
    details["manual_company_mapping"] = manual
    country = manual["issuer_country"]
    observed = incoming.get("issuer_country")
    if observed and observed != country:
        acknowledged = row.details.get("company_mapping_conflict", {})
        if not (
            acknowledged.get("active") is False
            and acknowledged.get("source_country") == observed
        ):
            details["company_mapping_conflict"] = {
                "manual_country": country,
                "source_country": observed,
                "evidence_raw_id": incoming.get("issuer_country_evidence_raw_id"),
                "observed_at": utcnow().isoformat(),
            }
    confirmed_name = manual.get("issuer_name") or row.details.get("issuer_name")
    observed_name = incoming.get("issuer_name")
    if confirmed_name and observed_name and observed_name != confirmed_name:
        acknowledged = row.details.get("company_mapping_conflict", {})
        if not (
            acknowledged.get("active") is False
            and acknowledged.get("source_issuer_name") == observed_name
        ):
            details["company_mapping_conflict"] = {
                "manual_issuer_name": confirmed_name,
                "source_issuer_name": observed_name,
                "manual_country": country,
                "source_country": observed or country,
                "observed_at": utcnow().isoformat(),
            }
    if confirmed_name:
        details["issuer_name"] = confirmed_name
    details["issuer_country"] = country
    return details


def conflict_pending(row):
    conflict = row.details.get("company_mapping_conflict")
    return bool(conflict and conflict.get("active", True))


def _require_scope(session, service, row, target, ids):
    urls = {row.url}
    if ids:
        urls.update(
            session.scalars(
                select(AutomationCase.url).where(
                    AutomationCase.dataset == service.dataset,
                    AutomationCase.raw_record_id.in_(ids),
                )
            )
        )
    for value in urls:
        parsed = urlsplit(value)
        if parsed.hostname not in {"www.sec.gov", "sec.gov", "data.sec.gov"}:
            continue
        match = re.search(
            r"/Archives/edgar/data/(\d{1,10})/|/submissions/CIK(\d{10})", parsed.path
        )
        if (
            match
            and str(int(next(part for part in match.groups() if part))).zfill(10)
            != target.cik
        ):
            raise AppError(
                "COMPANY_MAPPING_MISMATCH",
                "官方原文的 CIK 與所選公司不同；不能以人工對照改成另一發行人。",
                409,
            )
    # Metadata confirmation does not activate sources. A per-bond manual policy
    # is checked at resolved-bond adoption, not promoted into a global raw blacklist.


def map_company(service, identifier, body, actor):
    if actor.role != "admin" or actor.dataset != service.dataset:
        raise AppError("FORBIDDEN", "需要此資料集管理權限。", 403)
    from bond_agent.automation.schemas import CompanyMapping
    from bond_agent.automation.supplements import case_lock

    body = CompanyMapping.model_validate(
        body.model_dump(mode="json") if hasattr(body, "model_dump") else body
    )
    payload_hash = digest(
        [service.dataset, actor.actor_id, str(identifier), body.model_dump(mode="json")]
    )
    audit_id = uuid5(
        NAMESPACE_URL,
        f"bondscribe-company-mapping:{service.dataset}:{identifier}:{body.request_id}",
    )
    with case_lock(service.engine, service.dataset, [identifier]) as session:
        row = service._case(session, identifier, lock=True)
        previous = session.get(AuditEvent, audit_id)
        if previous:
            if (
                previous.dataset != service.dataset
                or previous.detail.get("payload_hash") != payload_hash
            ):
                raise AppError(
                    "IDEMPOTENCY_CONFLICT", "相同公司對照識別的內容不同。", 409
                )
            return previous.detail["result"]
        lock_targets(session, service.dataset, [row.target_id, body.target_id])
        targets = {
            t.id: t
            for t in session.scalars(
                select(CompanyTarget)
                .where(
                    CompanyTarget.dataset == service.dataset,
                    CompanyTarget.id.in_({body.target_id, row.target_id} - {None}),
                )
                .order_by(CompanyTarget.id)
                .with_for_update()
            )
        }
        target = targets.get(body.target_id)
        if not target:
            raise AppError("NOT_FOUND", "找不到此資料集的公司目標。", 404)
        ids = referenced_ids(row)
        raws = {
            r.id: r
            for r in session.scalars(
                select(RawFile).where(
                    RawFile.dataset == service.dataset, RawFile.id.in_(ids)
                )
            )
        }
        if (
            case_version(row, targets.get(row.target_id), raws)
            != body.expected_case_version
        ):
            raise AppError(
                "STALE_CASE", "案件、附件或公司資料已更新；請重新開啟公司對照。", 409
            )
        if (
            body.expected_target_version is not None
            and body.expected_target_version != target_version(target)
        ) or (body.target_id != row.target_id and body.expected_target_version is None):
            raise AppError(
                "STALE_CASE",
                "所選公司資料需重新確認；請重新開啟對照並選擇目前版本。",
                409,
            )
        if not target.enabled or target.excluded:
            raise AppError("TARGET_EXCLUDED", "公司目標已停止；請先明確恢復追蹤。", 409)
        if target.cik != body.expected_cik:
            raise AppError(
                "COMPANY_MAPPING_MISMATCH",
                "公司 CIK 已不符合本次確認，請重新開啟。",
                409,
            )
        if row.status == "excluded":
            raise AppError("CASE_EXCLUDED", "案件已人工排除，公司對照不會恢復它。", 409)
        if not can_map(row, bool(raws)) or len(raws) != len(ids):
            raise AppError(
                "MAPPING_NOT_REQUIRED",
                "此案件不適用公司對照；請查看目前處理狀態。",
                409,
            )
        _require_scope(session, service, row, target, ids)
        authority = session.scalar(
            select(Issuer).where(
                Issuer.dataset == service.dataset,
                Issuer.code == "SEC-CIK-" + target.cik,
            )
        )
        if authority and authority.country != body.issuer_country:
            raise AppError(
                "COMPANY_MAPPING_CONFLICT",
                "已收錄發行人的國別為 "
                + authority.country
                + "；本次人工值不同，未覆寫既有資料。請依原始證據確認公司與國別。",
                409,
            )

        manual = {
            "request_id": str(body.request_id),
            "target_id": str(target.id),
            "cik": target.cik,
            "issuer_country": body.issuer_country,
            "issuer_name": target.name,
            "provenance": "manual",
            "actor_id": actor.actor_id,
            "reason": body.reason,
            "confirmed_at": utcnow().isoformat(),
            "expected_case_version": body.expected_case_version,
            "originals": [
                {"raw_record_id": str(r.id), "sha256": r.sha256} for r in raws.values()
            ],
        }
        conflict = row.details.get("company_mapping_conflict")
        row.target_id = target.id
        row.details = {
            **row.details,
            "issuer_name": target.name,
            "issuer_country": body.issuer_country,
            "manual_company_mapping": manual,
            **(
                {
                    "company_mapping_conflict": {
                        **conflict,
                        "active": False,
                        "resolved_by": str(body.request_id),
                    }
                }
                if conflict
                else {}
            ),
        }
        row.updated_at = utcnow()
        job = Job(
            dataset=service.dataset,
            kind="automation_case",
            dedupe_key="company-mapping:" + str(row.id) + ":" + str(body.request_id),
            payload={"case_id": str(row.id)},
            stage="公司對照已保存，等待重新處理原文",
        )
        session.add(job)
        session.flush()
        result = {
            "case_id": str(row.id),
            "job_id": str(job.id),
            "status": "pending",
            "message": "公司對照已保存，已安排使用原文繼續處理。",
        }
        session.add(
            AuditEvent(
                id=audit_id,
                dataset=service.dataset,
                actor_id=actor.actor_id,
                action="automation_case_mapped",
                subject=str(row.id),
                detail={
                    "request_id": str(body.request_id),
                    "payload_hash": payload_hash,
                    "mapping": manual,
                    "result": result,
                },
            )
        )
        return result


def audit_conflict(service, row, session):
    conflict = row.details.get("company_mapping_conflict")
    manual = row.details.get("manual_company_mapping")
    if not conflict_pending(row) or not manual:
        return
    identity = uuid5(
        NAMESPACE_URL,
        "bondscribe-company-conflict:"
        + str(row.id)
        + ":"
        + digest(
            [
                manual["request_id"],
                conflict.get("source_country"),
                conflict.get("evidence_raw_id"),
                conflict.get("source_issuer_name"),
            ]
        ),
    )
    if session.get(AuditEvent, identity) is None:
        session.add(
            AuditEvent(
                id=identity,
                dataset=service.dataset,
                actor_id="system",
                action="company_mapping_conflict",
                subject=str(row.id),
                detail={
                    "manual_request_id": manual["request_id"],
                    "manual_country": manual["issuer_country"],
                    "source_country": conflict.get("source_country"),
                    "evidence_raw_id": conflict.get("evidence_raw_id"),
                },
            )
        )


def lock_targets(session, dataset, identifiers):
    for identifier in sorted({str(value) for value in identifiers if value}):
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"bondscribe-company-target:{dataset}:{identifier}"},
        )


@contextmanager
def target_authority(service, target):
    """Adoption and a policy edit have one order; parsing/LLM happen before entry."""
    from sqlalchemy.orm import Session

    with Session(service.engine) as session, session.begin():
        lock_targets(session, service.dataset, [target.id])
        current = service._target(session, target.id)
        if not current.enabled or current.excluded:
            raise AppError("TARGET_EXCLUDED", "公司目標已停止，未使用舊處理結果。", 409)
        if any(
            getattr(current, key) != getattr(target, key)
            for key in ("cik", "ticker", "name", "year_from", "year_to")
        ):
            raise AppError(
                "TARGET_CHANGED",
                "公司設定在解析期間已變更，請重新處理已保存原文。",
                409,
            )
        yield
