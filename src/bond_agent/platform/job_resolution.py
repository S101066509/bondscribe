"""Read-only business disposition of immutable administrative job history."""

from collections import defaultdict
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import defer

from bond_agent.contracts import digest
from bond_agent.models import (
    AutomationCase,
    Bond,
    GeneratedDocument,
    RebuildRequest,
)

FAILURE_STATES = {"failed", "waiting_data"}


def _uuid(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _scope(job):
    payload = job.payload
    if job.kind == "automation" and _uuid(payload.get("target_id")):
        return (job.kind, payload["target_id"])
    if (
        job.kind == "sync"
        and isinstance(payload.get("source"), str)
        and payload["source"]
    ):
        return (job.kind, payload["source"], payload.get("event"))
    if job.kind == "sec" and _uuid(payload.get("bond_id")) and payload.get("url"):
        return (job.kind, payload["bond_id"], payload["url"])
    return None


def _success(job):
    result = job.result
    return job.status == "succeeded" and not (
        result.get("error_code")
        or result.get("errors")
        or result.get("failures")
        or result.get("status") in {"needs_data", "partial", "failed"}
    )


def administrative_job_annotations(runtime, session, jobs):
    """Use explicit rebuild lineage or exact source scope; never mutate jobs."""
    dataset = runtime.settings.data_mode
    jobs = [job for job in jobs if job.dataset == dataset]
    by_id = {job.id: job for job in jobs}
    docs = list(
        session.scalars(
            select(GeneratedDocument)
            .options(
                defer(GeneratedDocument.content),
                defer(GeneratedDocument.manifest),
                defer(GeneratedDocument.published_refs),
                defer(GeneratedDocument.validation),
            )
            .where(GeneratedDocument.dataset == dataset)
        )
    )
    by_doc = {doc.id: doc for doc in docs}
    docs_by_job = defaultdict(list)
    children = defaultdict(set)
    for doc in docs:
        docs_by_job[doc.job_id].append(doc)
        previous = by_doc.get(doc.replaces_document_id)
        if previous and previous.bond_id == doc.bond_id:
            children[previous.job_id].add(doc.job_id)
    for job in jobs:
        recovery = job.payload.get("recovery", {})
        if not isinstance(recovery, dict):
            continue
        parent = by_id.get(_uuid(recovery.get("source_job_id")))
        if (
            parent
            and parent.kind == job.kind == "document"
            and parent.payload.get("bond_id") == job.payload.get("bond_id")
        ):
            children[parent.id].add(job.id)
    for request in session.scalars(
        select(RebuildRequest).where(RebuildRequest.dataset == dataset)
    ):
        previous = by_doc.get(request.document_id)
        successor = by_id.get(request.job_id)
        if (
            previous
            and successor
            and str(previous.bond_id) == successor.payload.get("bond_id")
        ):
            children[previous.job_id].add(successor.id)
    scopes = defaultdict(list)
    for job in jobs:
        key = _scope(job)
        if key:
            scopes[key].append(job)
    case_ids = {
        identifier
        for job in jobs
        if job.kind == "automation_case" and job.status in FAILURE_STATES
        if (identifier := _uuid(job.payload.get("case_id"))) is not None
    }
    case_rows = (
        list(
            session.scalars(
                select(AutomationCase).where(
                    AutomationCase.dataset == dataset, AutomationCase.id.in_(case_ids)
                )
            )
        )
        if case_ids
        else []
    )
    cases = {case.id: case for case in case_rows}
    case_handling = (
        {
            _uuid(view["id"]): view["handling"]
            for view in runtime.automation.case_views(case_rows, session=session)
        }
        if case_rows
        else {}
    )
    checked = {}

    def usable(doc):
        if doc.id not in checked:
            bond = session.get(Bond, doc.bond_id)
            checked[doc.id] = bool(
                doc.status == "published"
                and doc.published_at
                and doc.published_refs
                and doc.validation.get("passed")
                and digest(doc.content) == doc.content_hash
                and digest(doc.manifest) == doc.manifest_hash
                and bond
                and bond.dataset == dataset
                and runtime.documents.is_current(doc, session)
                and runtime.documents.fresh(
                    bond, session, runtime.documents.document_mode(doc)
                )
            )
        return checked[doc.id]

    result = {}
    for job in jobs:
        if job.status not in FAILURE_STATES:
            continue
        annotation = {
            "state": "needs_attention",
            "reason": "scope_unconfirmed",
            "message": "待確認：工作對照不足，請查看工作詳情；未判定為已解決。",
        }
        if job.kind == "document":
            related, pending = {job.id}, list(children[job.id])
            while pending:
                identifier = pending.pop()
                if identifier in related:
                    continue
                related.add(identifier)
                pending.extend(children[identifier])
            valid = [
                doc
                for identifier in related
                for doc in docs_by_job[identifier]
                if usable(doc)
                and (identifier == job.id or doc.published_at >= job.updated_at)
            ]
            if valid:
                doc = max(valid, key=lambda item: (item.published_at, str(item.id)))
                annotation = {
                    "state": "resolved",
                    "reason": "replacement_published",
                    "message": "已由可用的產品說明書完成處理；原失敗紀錄保留。",
                    "document_id": str(doc.id),
                    "job_id": str(doc.job_id),
                }
            elif len(related) > 1:
                descendants = [
                    by_id[identifier]
                    for identifier in related - {job.id}
                    if identifier in by_id
                ]
                if any(
                    item.status in {"queued", "running", "failed", "waiting_data"}
                    for item in descendants
                ):
                    annotation = {
                        "state": "historical",
                        "reason": "explicit_replacement_attempt",
                        "message": "已建立明確關聯的後續工作，請追蹤後續結果；尚未宣稱已解決。",
                    }
                else:
                    annotation = {
                        "state": "active",
                        "reason": "replacement_not_available",
                        "message": "後續說明書目前不可用或核對已逾期，仍需處理。",
                    }
            elif _uuid(job.payload.get("bond_id")):
                annotation = {
                    "state": "active",
                    "reason": "document_failed",
                    "message": "產稿失敗且尚無有效的關聯替代版本。",
                }
        elif job.kind == "automation_case":
            case = cases.get(_uuid(job.payload.get("case_id")))
            handling = case_handling.get(case.id, {}) if case else {}
            if case and (
                case.status == "excluded" or handling.get("state") == "source_stopped"
            ):
                annotation = {
                    "state": "historical",
                    "reason": "case_excluded"
                    if case.status == "excluded"
                    else "case_stopped",
                    "message": "此案件已由管理者排除，保留原始證據與失敗紀錄。"
                    if case.status == "excluded"
                    else handling.get(
                        "message", "此來源已明確停止處理，原始紀錄保留。"
                    ),
                    "case_id": str(case.id),
                    "handling": handling,
                }
            elif (
                case
                and case.updated_at >= job.created_at
                and handling.get("needs_attention") is False
            ):
                completed = handling.get("state") in {"completed", "partial_complete"}
                annotation = {
                    "state": "resolved" if completed else "historical",
                    "reason": "case_processed" if completed else "case_out_of_scope",
                    "message": handling.get("message", "已依目前處理結果保留紀錄。"),
                    "case_id": str(case.id),
                    "handling": handling,
                }
            elif case:
                annotation = {
                    "state": "active",
                    "reason": "case_open",
                    "message": handling.get(
                        "message", "系統尚未完成此案件處理，請查看執行紀錄。"
                    ),
                    "case_id": str(case.id),
                    "handling": handling,
                }
        else:
            key = _scope(job)
            if key:
                later = [
                    other
                    for other in scopes[key]
                    if other.id != job.id and other.created_at > job.updated_at
                ]
                succeeded = [other for other in later if _success(other)]
                if succeeded:
                    other = max(succeeded, key=lambda item: item.updated_at)
                    annotation = {
                        "state": "resolved",
                        "reason": "same_scope_checked",
                        "message": "同一來源與更新範圍已在後續工作成功核對；原失敗紀錄保留。",
                        "job_id": str(other.id),
                    }
                elif any(other.status in {"queued", "running"} for other in later):
                    annotation = {
                        "state": "historical",
                        "reason": "same_scope_in_progress",
                        "message": "同一來源範圍已有後續工作執行，請追蹤其結果。",
                    }
                elif any(other.status in FAILURE_STATES for other in later):
                    annotation = {
                        "state": "historical",
                        "reason": "same_scope_newer_failure",
                        "message": "同一來源範圍已有較新的失敗工作，請處理最新工作；尚未宣稱已解決。",
                    }
                else:
                    annotation = {
                        "state": "active",
                        "reason": "source_failed",
                        "message": "來源工作尚未經相同範圍的後續成功核對恢復。",
                    }
        result[job.id] = annotation
    return result
