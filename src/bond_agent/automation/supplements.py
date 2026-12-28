"""Join bounded same-offering prospectuses to the pricing evidence, never by year alone."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import date
from hashlib import sha256
from urllib.parse import urlsplit

from sqlalchemy import String, cast, select, text
from sqlalchemy.orm import Session

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.models import (
    AuditEvent,
    AutomationCase,
    Bond,
    Issuer,
    SourceDocument,
    SourcePolicy,
)
from bond_agent.rag.limits import require_budget

FORMS = {"424B2", "424B3", "424B5"}
FIELDS = ("payment_frequency", "day_count", "seniority", "callable")
MAX_SUPPLEMENTS = 8
MAX_SUPPLEMENT_BYTES = 40 * 1024 * 1024


@contextmanager
def case_lock(engine, dataset, identifiers):
    """Serialize exclusion/adoption without holding financial row locks or calling an LLM."""
    with Session(engine) as session, session.begin():
        for identifier in sorted({str(value) for value in identifiers}):
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": f"bondscribe-source-case:{dataset}:{identifier}"},
            )
        yield session


@contextmanager
def collection_authority(service, target, primary, supplemental):
    """Re-read all selected source cases after taking exclusion's transaction locks."""
    urls = {filing["url"] for filing, _, _ in supplemental}
    with Session(service.engine) as session:
        cases = (
            list(
                session.scalars(
                    select(AutomationCase).where(
                        AutomationCase.dataset == service.dataset,
                        AutomationCase.target_id == target.id,
                        AutomationCase.url.in_(urls),
                    )
                )
            )
            if urls
            else []
        )
    with case_lock(
        service.engine, service.dataset, [primary.id, *(c.id for c in cases)]
    ) as locked:
        current = service._case(locked, primary.id)
        if current.status == "excluded":
            raise AppError("CASE_EXCLUDED", "案件已排除，未使用其原文。", 409)
        current_cases = {item.id: service._case(locked, item.id) for item in cases}
        if any(item.status == "excluded" for item in current_cases.values()):
            raise AppError("CASE_EXCLUDED", "補充原文已排除，未啟用來源或補值。", 409)
        bindings = {}
        for filing, raw, _ in supplemental:
            expected = digest([target.cik, filing["url"]])
            source_case = next(
                (item for item in current_cases.values() if item.identity == expected),
                None,
            )
            if (
                source_case is None
                or source_case.target_id != target.id
                or source_case.raw_record_id != raw.id
            ):
                raise AppError(
                    "SOURCE_RECHECK_REQUIRED", "補充文件的本輪收件對照已變更。", 409
                )
            bindings[filing["url"]] = source_case.id
        yield bindings


def eligible(filing, target, issue_date):
    if not isinstance(filing, dict) or filing.get("form") not in FORMS:
        return False
    try:
        day = date.fromisoformat(filing["filing_date"])
        issued = date.fromisoformat(issue_date)
        url = urlsplit(filing["url"])
        from bond_agent.ingestion.sec import SecEdgarProvider

        SecEdgarProvider.check_url(filing["url"])
        prefix = f"/Archives/edgar/data/{int(target.cik)}/"
        return abs((day - issued).days) <= 14 and url.path.startswith(prefix)
    except (KeyError, ValueError, TypeError, AppError):
        return False


def enrich_row(service, target, row, receipts, issuer_name):
    """The pure parser must independently prove all selected subject identifiers."""
    from bond_agent.automation.extraction import supplement_fields

    selected = [
        receipt
        for receipt in receipts
        if eligible(receipt[0], target, row["issue_date"])
    ]
    require_budget("supplement_documents", len(selected), MAX_SUPPLEMENTS)
    result, used, total = deepcopy(row), [], 0
    for filing, raw, provided in selected:
        with Session(service.engine) as session:
            excluded = session.scalar(
                select(AutomationCase.id).where(
                    AutomationCase.dataset == service.dataset,
                    AutomationCase.target_id == target.id,
                    AutomationCase.url == filing["url"],
                    AutomationCase.status == "excluded",
                )
            )
        if excluded:
            continue
        if raw.dataset != service.dataset or raw.source != "sec":
            raise AppError("NOT_FOUND", "找不到同資料集的原始說明書。", 404)
        # A saved fallback is loaded only after the finite metadata/date filter.
        data = service.store.read(raw) if provided is None else provided
        if sha256(data).hexdigest() != raw.sha256:
            raise AppError("RAW_CORRUPTED", "原始說明書校驗失敗。", 409)
        total += len(data)
        require_budget("supplement_total_bytes", total, MAX_SUPPLEMENT_BYTES)
        observation = supplement_fields(
            row, data, raw.media_type, issuer_name=issuer_name
        )
        fields = observation.get("fields", {})
        proofs = observation.get("evidence", {})
        if not fields:
            continue
        contributed = False
        for field in FIELDS:
            value = fields.get(field)
            if value is None:
                continue
            proof = proofs.get(field)
            if not isinstance(proof, dict) or proof.get("raw_sha256") != raw.sha256:
                raise AppError(
                    "SOURCE_FIELD_EVIDENCE_INVALID", "補充說明書欄位缺少原文證據。", 409
                )
            if result.get(field) is not None and result[field] != value:
                raise AppError(
                    "SOURCE_FIELD_CONFLICT",
                    "同券的定價文件與說明書條款不一致，未任意覆蓋。",
                    409,
                    {"field": field},
                )
            if result.get(field) is None:
                result[field] = value
                result.setdefault("evidence", {}).setdefault("fields", {})[field] = (
                    proof
                )
                contributed = True
        if contributed:
            used.append((filing, raw, data))
    return result, used


def stage_required_observations(service, target, receipts):
    """An observed new body cannot leave its previously adopted required body current."""
    for filing, raw, data in receipts:
        with Session(service.engine) as session:
            case = session.scalar(
                select(AutomationCase).where(
                    AutomationCase.dataset == service.dataset,
                    AutomationCase.target_id == target.id,
                    AutomationCase.identity == digest([target.cik, filing["url"]]),
                )
            )
        if case is None:
            continue
        with case_lock(service.engine, service.dataset, [case.id]) as locked:
            current = service._case(locked, case.id)
            if current.status == "excluded":
                continue
            if current.raw_record_id != raw.id:
                raise AppError(
                    "SOURCE_RECHECK_REQUIRED", "補充原文收件版本已變更。", 409
                )
            # A durable actual adoption defines which logical keys depend on
            # this receipt. Do not quarantine unrelated same-URL sources.
            adopted = locked.execute(
                select(SourceDocument.bond_id, SourceDocument.source_key)
                .join(
                    AuditEvent,
                    (AuditEvent.dataset == SourceDocument.dataset)
                    & (AuditEvent.action == "source_financial_dependency")
                    & (AuditEvent.subject == cast(SourceDocument.id, String)),
                )
                .join(Bond, Bond.id == SourceDocument.bond_id)
                .join(Issuer, Issuer.id == Bond.issuer_id)
                .where(
                    SourceDocument.dataset == service.dataset,
                    SourceDocument.source_url == filing["url"],
                    Bond.dataset == service.dataset,
                    Issuer.dataset == service.dataset,
                    Issuer.code == "SEC-CIK-" + target.cik,
                    AuditEvent.detail["source_case_id"].astext == str(current.id),
                )
                .distinct()
            ).all()
            for bond_id, key in adopted:
                doc = locked.scalar(
                    select(SourceDocument)
                    .where(
                        SourceDocument.dataset == service.dataset,
                        SourceDocument.bond_id == bond_id,
                        SourceDocument.source_key == key,
                    )
                    .order_by(SourceDocument.revision.desc())
                    .limit(1)
                )
                if (
                    not doc
                    or not doc.required
                    or doc.lifecycle in {"withdrawn", "replaced"}
                    or service.rt.rag.policy(str(bond_id), key, locked)["state"]
                    != "active"
                ):
                    continue
                service.rt.rag.register(
                    str(bond_id),
                    data,
                    raw.media_type,
                    doc.title,
                    doc.language,
                    filing["url"],
                    _source_identity=key,
                    required=True,
                    origin="sec",
                    _financial_pending={
                        "source_case_id": str(current.id),
                        "observed_raw_record_id": str(raw.id),
                    },
                )


def supporting_bonds(service, target, case):
    """Only associations created by this exact verified supplement count as support."""
    with Session(service.engine) as session:
        rows = session.execute(
            select(SourceDocument, SourcePolicy.state)
            .join(
                AuditEvent,
                (AuditEvent.dataset == SourceDocument.dataset)
                & (AuditEvent.action == "source_financial_dependency")
                & (AuditEvent.subject == cast(SourceDocument.id, String)),
            )
            .join(Bond, Bond.id == SourceDocument.bond_id)
            .join(Issuer, Issuer.id == Bond.issuer_id)
            .outerjoin(
                SourcePolicy,
                (SourcePolicy.dataset == SourceDocument.dataset)
                & (SourcePolicy.bond_id == SourceDocument.bond_id)
                & (SourcePolicy.source_key == SourceDocument.source_key),
            )
            .where(
                SourceDocument.dataset == service.dataset,
                SourceDocument.source_url == case.url,
                Bond.dataset == service.dataset,
                Issuer.dataset == service.dataset,
                Issuer.code == "SEC-CIK-" + target.cik,
                AuditEvent.detail["source_case_id"].astext == str(case.id),
                AuditEvent.detail["observed_raw_record_id"].astext
                == str(case.raw_record_id),
                AuditEvent.detail["source_document_id"].astext
                == cast(SourceDocument.id, String),
                AuditEvent.detail["content_hash"].astext == SourceDocument.content_hash,
                AuditEvent.detail["source_key"].astext == SourceDocument.source_key,
            )
            .order_by(SourceDocument.revision.desc())
        )
        actual = list(rows)
        latest = {
            (source.bond_id, source.source_key): session.scalar(
                select(SourceDocument.id)
                .where(
                    SourceDocument.dataset == service.dataset,
                    SourceDocument.bond_id == source.bond_id,
                    SourceDocument.source_key == source.source_key,
                )
                .order_by(SourceDocument.revision.desc())
                .limit(1)
            )
            for source, _ in actual
        }
        return sorted(
            {
                str(source.bond_id)
                for source, policy in actual
                if source.id == latest[(source.bond_id, source.source_key)]
                and source.required
                and source.lifecycle == "active"
                and policy in {None, "active"}
            }
        )
