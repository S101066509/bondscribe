"""Company targets, source intake and durable ambiguity without invented facts."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.automation.case_handling import case_handling
from bond_agent.automation.discovery import DiscoveryFetch
from bond_agent.automation.extraction import (
    candidates,
    closing_proof,
    closing_seniority,
    valid_isin,
)
from bond_agent.automation.schemas import TargetCreate
from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.models import (
    AuditEvent,
    AutomationCase,
    Bond,
    CompanyTarget,
    Issuer,
    Job,
    RawFile,
    SourceConfig,
    SourceDocument,
)

US_STATES = frozenset(
    [
        "AL",
        "AK",
        "AZ",
        "AR",
        "CA",
        "CO",
        "CT",
        "DE",
        "DC",
        "FL",
        "GA",
        "HI",
        "ID",
        "IL",
        "IN",
        "IA",
        "KS",
        "KY",
        "LA",
        "ME",
        "MD",
        "MA",
        "MI",
        "MN",
        "MS",
        "MO",
        "MT",
        "NE",
        "NV",
        "NH",
        "NJ",
        "NM",
        "NY",
        "NC",
        "ND",
        "OH",
        "OK",
        "OR",
        "PA",
        "RI",
        "SC",
        "SD",
        "TN",
        "TX",
        "UT",
        "VT",
        "VA",
        "WA",
        "WV",
        "WI",
        "WY",
    ]
)


def enabled_targets(session, dataset):
    return bool(
        session.scalar(
            select(CompanyTarget.id)
            .where(
                CompanyTarget.dataset == dataset,
                CompanyTarget.enabled.is_(True),
                CompanyTarget.excluded.is_(False),
            )
            .limit(1)
        )
    )


class AutomationService:
    def __init__(self, runtime):
        self.rt = runtime
        self.engine, self.dataset = runtime.engine, runtime.settings.data_mode
        self.store = runtime.master.store

    def _target(self, session, identifier, *, lock=False):
        q = select(CompanyTarget).where(
            CompanyTarget.id == UUID(str(identifier)),
            CompanyTarget.dataset == self.dataset,
        )
        row = session.scalar(q.with_for_update() if lock else q)
        if row is None:
            raise AppError("NOT_FOUND", "找不到公司目標。", 404)
        return row

    def _case(self, session, identifier, *, lock=False):
        q = select(AutomationCase).where(
            AutomationCase.id == UUID(str(identifier)),
            AutomationCase.dataset == self.dataset,
        )
        row = session.scalar(q.with_for_update() if lock else q)
        if row is None:
            raise AppError("NOT_FOUND", "找不到適用補件案件。", 404)
        return row

    def target_view(self, row, session):
        from bond_agent.automation.company_mapping import target_version

        collected = {
            bond_id
            for detail in session.scalars(
                select(AutomationCase.details).where(
                    AutomationCase.target_id == row.id,
                    AutomationCase.dataset == self.dataset,
                )
            )
            for bond_id in detail.get("imported_bond_ids", [])
        }
        return {
            k: getattr(row, k)
            for k in (
                "id",
                "cik",
                "ticker",
                "name",
                "year_from",
                "year_to",
                "enabled",
                "excluded",
                "last_attempt_at",
                "last_success_at",
                "last_error",
                "last_job_id",
            )
        } | {"collected_count": len(collected), "target_version": target_version(row)}

    def targets(self):
        source = next(
            s for s in self.rt.source_scheduler.views() if s["source_id"] == "sec"
        )
        with Session(self.engine) as s:
            rows = s.scalars(
                select(CompanyTarget)
                .where(CompanyTarget.dataset == self.dataset)
                .order_by(CompanyTarget.created_at)
            )
            return {"items": [self.target_view(r, s) for r in rows], "schedule": source}

    def create_target(self, body):
        if self.dataset != "live":
            raise AppError("LIVE_ONLY", "公司自動抓取只適用正式資料集。", 409)
        with Session(self.engine) as s, s.begin():
            if (
                s.scalar(
                    select(func.count())
                    .select_from(CompanyTarget)
                    .where(CompanyTarget.dataset == self.dataset)
                )
                or 0
            ) >= 100:
                existing = s.scalar(
                    select(CompanyTarget.id).where(
                        CompanyTarget.dataset == self.dataset,
                        CompanyTarget.cik == body.cik,
                    )
                )
                if not existing:
                    raise AppError("TARGET_LIMIT", "本版最多 100 個公司目標。", 422)
            s.execute(
                insert(CompanyTarget)
                .values(dataset=self.dataset, **body.model_dump())
                .on_conflict_do_nothing(index_elements=["dataset", "cik"])
            )
            row = s.scalar(
                select(CompanyTarget)
                .where(
                    CompanyTarget.dataset == self.dataset, CompanyTarget.cik == body.cik
                )
                .with_for_update()
            )
            # Repeated creation never revives or rewrites existing target policies.
            if any(
                getattr(row, k) != getattr(body, k)
                for k in ("ticker", "name", "year_from", "year_to")
            ):
                raise AppError("TARGET_EXISTS", "CIK 已存在；請明確編輯既有目標。", 409)
            return self.target_view(row, s)

    def update_target(self, identifier, body):
        from bond_agent.automation.company_mapping import lock_targets

        with Session(self.engine) as s, s.begin():
            lock_targets(s, self.dataset, [identifier])
            row = self._target(s, identifier, lock=True)
            values = {k: getattr(row, k) for k in TargetCreate.model_fields}
            values.update(body.model_dump(exclude_unset=True, exclude={"excluded"}))
            try:
                checked = TargetCreate(**values)
            except ValueError as error:
                raise AppError(
                    "INVALID_TARGET", "公司名稱或年度範圍不合法。", 422
                ) from error
            for k, v in checked.model_dump().items():
                setattr(row, k, v)
            if "excluded" in body.model_fields_set:
                if body.excluded is None:
                    raise AppError("INVALID_TARGET", "排除狀態不可為空。", 422)
                row.excluded = body.excluded
            return self.target_view(row, s)

    def request_target(self, identifier):
        self.rt.source_scheduler.initialize()
        with Session(self.engine, expire_on_commit=False) as s, s.begin():
            row = self._target(s, identifier, lock=True)
            if not row.enabled or row.excluded:
                raise AppError("TARGET_EXCLUDED", "公司目標已停用或排除。", 409)
            cfg = s.scalar(
                select(SourceConfig).where(
                    SourceConfig.dataset == self.dataset,
                    SourceConfig.source_id == "sec",
                )
            )
            from bond_agent.ingestion.sec import SecEdgarProvider

            SecEdgarProvider({**cfg.config, "enabled": cfg.enabled})
            job = s.scalar(
                select(Job)
                .where(
                    Job.dataset == self.dataset,
                    Job.kind == "automation",
                    Job.status.in_(["queued", "running"]),
                    Job.payload["target_id"].astext == str(row.id),
                )
                .limit(1)
                .with_for_update()
            )
            if not job:
                job = Job(
                    dataset=self.dataset,
                    kind="automation",
                    dedupe_key="automation:" + str(uuid4()),
                    payload={"target_id": str(row.id), "trigger": "manual"},
                    next_run_at=self.rt.source_scheduler.allowed_at(cfg, utcnow(), trigger="manual"),
                )
                s.add(job)
                s.flush()
            elif job.status == "queued":
                job.payload = {**job.payload, "trigger": "manual"}
                job.next_run_at = self.rt.source_scheduler.allowed_at(cfg, utcnow(), trigger="manual")
            row.last_job_id = job.id
            cfg.schedule = {**cfg.schedule, "last_job_id": str(job.id)}
            return job

    def case_view(self, row, session=None):
        return self.case_views([row], session=session)[0]

    @staticmethod
    def _uuid(value):
        try:
            return UUID(str(value))
        except (ValueError, TypeError, AttributeError):
            return None

    def case_views(self, rows, session=None):
        rows = list(rows)
        if not rows:
            return []
        if session is None:
            with Session(self.engine) as current:
                return self.case_views(rows, session=current)
        references, declared, keys = {}, {}, {}
        raw_ids, bond_ids, urls, target_ids = set(), set(), set(), set()
        for row in rows:
            details = row.details if isinstance(row.details, dict) else {}
            values = details.get("imported_bond_ids", [])
            values = values if isinstance(values, list) else []
            declared[row.id] = {
                identifier
                for value in [row.bond_id, *values]
                if (identifier := self._uuid(value)) is not None
            }
            bond_ids.update(declared[row.id])
            own = []
            if row.raw_record_id:
                own.append((row.raw_record_id, row.filename or row.title, "primary"))
            attachments = row.attachments if isinstance(row.attachments, list) else []
            for attachment in attachments:
                if isinstance(attachment, dict) and (
                    identifier := self._uuid(attachment.get("raw_id"))
                ):
                    own.append(
                        (identifier, attachment.get("filename", ""), "attachment")
                    )
            references[row.id] = own
            raw_ids.update(identifier for identifier, _, _ in own)
            keys[row.id] = digest(["key", "automation-pricing:" + str(row.id)])
            if row.url:
                urls.add(row.url)
            if row.target_id:
                target_ids.add(row.target_id)
        raw_by_id = (
            {
                raw.id: raw
                for raw in session.scalars(
                    select(RawFile).where(
                        RawFile.dataset == self.dataset, RawFile.id.in_(raw_ids)
                    )
                )
            }
            if raw_ids
            else {}
        )
        by_key, by_url = {}, {}
        source_rows = session.execute(
            select(
                SourceDocument.source_key,
                SourceDocument.source_url,
                SourceDocument.bond_id,
            )
            .join(Bond, Bond.id == SourceDocument.bond_id)
            .where(
                SourceDocument.dataset == self.dataset,
                Bond.dataset == self.dataset,
                or_(
                    SourceDocument.source_key.in_(keys.values()),
                    SourceDocument.source_url.in_(urls),
                ),
            )
            .distinct()
        )
        for key, url, identifier in source_rows:
            by_key.setdefault(key, set()).add(identifier)
            if url:
                by_url.setdefault(url, set()).add(identifier)
        valid_declared = (
            set(
                session.scalars(
                    select(Bond.id).where(
                        Bond.dataset == self.dataset, Bond.id.in_(bond_ids)
                    )
                )
            )
            if bond_ids
            else set()
        )
        target_rows = (
            {
                target.id: target
                for target in session.scalars(
                    select(CompanyTarget).where(
                        CompanyTarget.dataset == self.dataset,
                        CompanyTarget.id.in_(target_ids),
                    )
                )
            }
            if target_ids
            else {}
        )
        target_states = {
            identifier: bool(target.enabled and not target.excluded)
            for identifier, target in target_rows.items()
        }
        from bond_agent.automation.company_mapping import can_map, case_version

        result = []
        for row in rows:
            originals, seen = [], set()
            for identifier, filename, kind in references[row.id]:
                raw = raw_by_id.get(identifier)
                if raw is None or identifier in seen:
                    continue
                seen.add(identifier)
                originals.append(
                    {
                        "raw_record_id": str(identifier),
                        "filename": filename,
                        "kind": kind,
                        "media_type": raw.media_type,
                        "sha256": raw.sha256,
                        "href": f"/api/admin/automation/cases/{row.id}/raw?raw_id={identifier}",
                    }
                )
            imported = (
                (declared[row.id] & valid_declared)
                | by_key.get(keys[row.id], set())
                | (by_url.get(row.url, set()) if row.url else set())
            )
            view = {
                k: getattr(row, k)
                for k in (
                    "id",
                    "target_id",
                    "bond_id",
                    "url",
                    "title",
                    "filename",
                    "status",
                    "reason",
                    "details",
                    "created_at",
                    "updated_at",
                )
            } | {
                "raw_record_id": row.raw_record_id,
                "originals": originals,
                "case_version": case_version(
                    row, target_rows.get(row.target_id), raw_by_id
                ),
                "can_map_company": can_map(row, bool(originals))
                and target_states.get(row.target_id, True),
                "handling": case_handling(
                    row.status,
                    row.reason,
                    row.details,
                    has_original=bool(originals),
                    imported_count=len(imported),
                    paired_target=target_states.get(row.target_id, False),
                    target_stopped=row.target_id in target_states
                    and not target_states[row.target_id],
                ),
            }
            result.append(view)
        return result

    def cases(self, limit=100, offset=0):
        with Session(self.engine) as s:
            query = select(AutomationCase).where(AutomationCase.dataset == self.dataset)
            total = s.scalar(select(func.count()).select_from(query.subquery()))
            return {
                "items": self.case_views(
                    s.scalars(
                        query.order_by(AutomationCase.updated_at.desc())
                        .offset(offset)
                        .limit(limit)
                    ),
                    session=s,
                ),
                "total": total,
            }

    def exclude_case(self, identifier, reason):
        from bond_agent.automation.supplements import case_lock

        with case_lock(self.engine, self.dataset, [identifier]) as s:
            row = self._case(s, identifier, lock=True)
            view = self.case_view(row, session=s)
            if row.status == "excluded":
                return view
            if view["handling"]["imported_count"]:
                raise AppError(
                    "CASE_HAS_IMPORTED_BONDS",
                    "此原文已有收錄債券，不能以一般排除停止其來源更新。",
                    409,
                )
            row.status, row.reason = "excluded", "ADMIN_EXCLUDED"
            row.details = {**row.details, "exclusion_reason": reason}
            row.updated_at = utcnow()
            return self.case_view(row, session=s)

    def retry_case(self, identifier):
        fetch_target = None
        with Session(self.engine) as s, s.begin():
            row = self._case(s, identifier, lock=True)
            if row.status == "excluded":
                raise AppError(
                    "CASE_EXCLUDED", "案件已由管理者排除，不會因重試而解除。", 409
                )
            if row.target_id:
                target = self._target(s, row.target_id)
                if not target.enabled or target.excluded:
                    raise AppError("TARGET_EXCLUDED", "公司目標已停用或排除。", 409)
                handling = self.case_view(row, session=s)["handling"]
                if (
                    not row.raw_record_id
                    and not row.attachments
                    or handling["can_refetch"]
                ):
                    fetch_target = row.target_id
        if fetch_target:
            return self.request_target(fetch_target)
        return self.rt.queue.enqueue(
            "automation_case",
            {"case_id": str(identifier)},
            "automation-case:" + str(identifier) + ":" + str(uuid4()),
        )

    def _save_case(
        self,
        identity,
        *,
        raw=None,
        target=None,
        url="",
        title="",
        filename="",
        details=None,
    ):
        from bond_agent.automation.company_mapping import (
            audit_conflict,
            conflict_pending,
            merge_details,
        )
        from bond_agent.automation.supplements import case_lock

        with Session(self.engine) as probe:
            existing_id = probe.scalar(
                select(AutomationCase.id).where(
                    AutomationCase.dataset == self.dataset,
                    AutomationCase.identity == identity,
                )
            )
        with case_lock(
            self.engine, self.dataset, [existing_id] if existing_id else []
        ) as s:
            s.expire_on_commit = False
            s.execute(
                insert(AutomationCase)
                .values(
                    dataset=self.dataset,
                    identity=identity,
                    target_id=target.id if target else None,
                    url=url,
                    title=title[:200],
                    filename=filename[:200],
                    raw_record_id=raw.id if raw else None,
                    details=details or {},
                )
                .on_conflict_do_nothing(index_elements=["dataset", "identity"])
            )
            row = s.scalar(
                select(AutomationCase)
                .where(
                    AutomationCase.dataset == self.dataset,
                    AutomationCase.identity == identity,
                )
                .with_for_update()
            )
            if row.status != "excluded":
                if raw:
                    row.raw_record_id = raw.id
                row.details = merge_details(row, details or {})
                if conflict_pending(row):
                    row.status, row.reason = "needs_data", "COMPANY_MAPPING_CONFLICT"
                    audit_conflict(self, row, s)
                row.updated_at = utcnow()
            return row

    def _result(self, identifier, status, reason, details=None, bond_id=None):
        with Session(self.engine) as s, s.begin():
            row = self._case(s, identifier, lock=True)
            if row.status != "excluded":
                row.status, row.reason, row.updated_at = status, reason, utcnow()
                from bond_agent.automation.company_mapping import (
                    conflict_pending,
                    merge_details,
                )

                row.details = merge_details(row, details or {})
                if conflict_pending(row):
                    row.status, row.reason = "needs_data", "COMPANY_MAPPING_CONFLICT"
                if bond_id:
                    row.bond_id = UUID(str(bond_id))
            view = self.case_view(row, session=s)
            return {
                "case_id": str(row.id),
                "status": row.status,
                "reason": row.reason,
                "bond_id": str(row.bond_id) if row.bond_id else None,
                "message": view["handling"]["message"],
                "handling": view["handling"],
                "originals": view["originals"],
                **(details or {}),
            }

    def discover(self, provider, target_id=None, *, job_id=None):
        if self.dataset != "live":
            raise AppError("LIVE_ONLY", "SEC 自動探索僅適用正式資料集。", 409)
        with Session(self.engine) as s:
            query = (
                select(CompanyTarget)
                .where(
                    CompanyTarget.dataset == self.dataset,
                    CompanyTarget.enabled.is_(True),
                    CompanyTarget.excluded.is_(False),
                )
                .order_by(CompanyTarget.created_at)
            )
            if target_id:
                query = query.where(CompanyTarget.id == UUID(str(target_id)))
            targets = list(s.scalars(query))
        fetch = DiscoveryFetch(provider, self.store, self.dataset)
        count = 0
        errors = []
        for target in targets:
            with Session(self.engine) as s, s.begin():
                active_target = self._target(s, target.id, lock=True)
                active_target.last_attempt_at = utcnow()
                if job_id:
                    active_target.last_job_id = job_id
            try:
                index, filings = fetch.company(target)
                state = index.get("stateOfIncorporation")
                country = "US" if state in US_STATES else None
                if not country:
                    with Session(self.engine) as s:
                        issuer = s.scalar(
                            select(Issuer).where(
                                Issuer.dataset == self.dataset,
                                Issuer.code == "SEC-CIK-" + target.cik,
                            )
                        )
                        country = issuer.country if issuer else None
                if index.get("_evidence_raw_id"):
                    with Session(self.engine) as s:
                        index_raw = s.get(RawFile, UUID(index["_evidence_raw_id"]))
                    index_case = self._save_case(
                        digest([str(target.id), "company-index"]),
                        raw=index_raw,
                        target=target,
                        title=index.get("name", target.name) + " SEC company index",
                        details={
                            "issuer_name": index.get("name", target.name),
                            "issuer_country": country,
                        },
                    )
                    self._result(index_case.id, "resolved", "COMPANY_INDEX")
                downloaded = []
                for filing in filings:
                    with Session(self.engine) as s:
                        skipped = s.scalar(
                            select(AutomationCase.id).where(
                                AutomationCase.dataset == self.dataset,
                                AutomationCase.identity
                                == digest([target.cik, filing["url"]]),
                                AutomationCase.status == "excluded",
                            )
                        )
                    if skipped:
                        continue
                    raw, data = fetch.fetch(filing["url"])
                    self._save_case(
                        digest([target.cik, filing["url"]]),
                        raw=raw,
                        target=target,
                        url=filing["url"],
                        title=index.get("name", target.name) + " " + filing["form"],
                        details={
                            "filing": filing,
                            "issuer_name": index.get("name", target.name),
                            "issuer_country": country,
                        },
                    )
                    downloaded.append((filing, raw, data))
                closings = [
                    (f, raw, data) for f, raw, data in downloaded if f["form"] == "8-K"
                ]
                from bond_agent.automation.supplements import (
                    FORMS,
                    stage_required_observations,
                    supporting_bonds,
                )

                supplements = [item for item in downloaded if item[0]["form"] in FORMS]
                stage_required_observations(self, target, supplements)
                for filing, raw, data in downloaded:
                    case = self._save_case(
                        digest([target.cik, filing["url"]]),
                        raw=raw,
                        target=target,
                        url=filing["url"],
                        title=index.get("name", target.name) + " " + filing["form"],
                        details={
                            "filing": filing,
                            "issuer_name": index.get("name", target.name),
                            "issuer_country": country,
                        },
                    )
                    if case.status == "excluded":
                        continue
                    if filing["form"] == "8-K":
                        self._result(case.id, "supporting", "ISSUANCE_SUPPORT_SOURCE")
                        continue
                    result = self.process_case(
                        case.id,
                        closing_documents=closings,
                        supplement_documents=[
                            item
                            for item in supplements
                            if item[0]["url"] != filing["url"]
                        ],
                        fresh_source_check=True,
                    )
                    count += len(result.get("imported_bond_ids", []))
                # A full prospectus may not itself be a stand-alone pricing
                # table. Its verified same-offering use is nevertheless real
                # work completed, regardless of filing iteration order.
                with Session(self.engine) as session:
                    support_cases = list(
                        session.scalars(
                            select(AutomationCase).where(
                                AutomationCase.dataset == self.dataset,
                                AutomationCase.target_id == target.id,
                                AutomationCase.status != "excluded",
                                AutomationCase.url.in_(
                                    [item[0]["url"] for item in supplements]
                                ),
                            )
                        )
                    )
                for support in support_cases:
                    if support.status == "collected":
                        continue
                    associated = supporting_bonds(self, target, support)
                    if associated:
                        self._result(
                            support.id,
                            "supporting",
                            "TERMS_SUPPORT_SOURCE",
                            {"supporting_bond_ids": associated},
                        )
                with Session(self.engine) as s, s.begin():
                    row = self._target(s, target.id, lock=True)
                    row.last_success_at, row.last_error = utcnow(), None
                    failure = s.scalar(
                        select(AutomationCase)
                        .where(
                            AutomationCase.dataset == self.dataset,
                            AutomationCase.identity
                            == digest([str(target.id), "discovery-failure"]),
                        )
                        .with_for_update()
                    )
                    if failure and failure.status != "excluded":
                        failure.status, failure.reason, failure.updated_at = (
                            "resolved",
                            "",
                            utcnow(),
                        )
            except AppError as error:
                code = error.code
                case = self._save_case(
                    digest([str(target.id), "discovery-failure"]),
                    target=target,
                    title=target.name,
                    details={"error_code": code},
                )
                self._result(case.id, "needs_data", code)
                with Session(self.engine) as s, s.begin():
                    self._target(s, target.id, lock=True).last_error = code
                errors.append({"target_id": str(target.id), "error_code": code})
                if code in {"DISCOVERY_REQUEST_BUDGET", "DISCOVERY_BYTES_BUDGET"}:
                    break
        if errors:
            raise AppError(
                "AUTOMATION_PARTIAL_FAILURE",
                "部分公司來源取得失敗；原始證據及案件已保存。",
                503,
                {"targets": errors},
            )
        return {
            "targets": len(targets),
            "collected": count,
            "http_requests": fetch.requests,
            "bytes": fetch.total_bytes,
        }

    def process_case(
        self,
        identifier,
        *,
        closing_documents=None,
        supplement_documents=None,
        fresh_source_check=False,
    ):
        with Session(self.engine) as s:
            case = self._case(s, identifier)
            if case.status == "excluded":
                raise AppError("CASE_EXCLUDED", "案件已人工排除。", 409)
            from bond_agent.automation.company_mapping import conflict_pending

            if conflict_pending(case):
                return self._result(case.id, "needs_data", "COMPANY_MAPPING_CONFLICT")
            target = self._target(s, case.target_id) if case.target_id else None
            if target and (not target.enabled or target.excluded):
                raise AppError("TARGET_EXCLUDED", "公司目標已停用或排除。", 409)
            attachments = []
            for attachment in case.attachments:
                try:
                    attached = s.get(RawFile, UUID(attachment["raw_id"]))
                except (KeyError, TypeError, ValueError) as error:
                    raise AppError("NOT_FOUND", "找不到適用原始證據。", 404) from error
                if not attached or attached.dataset != self.dataset:
                    raise AppError("NOT_FOUND", "找不到適用原始證據。", 404)
                attachments.append((attachment, attached))
            if not case.raw_record_id and not attachments:
                return self._result(case.id, "needs_data", "SOURCE_FILE_REQUIRED")
            # A previously failed fetch may have no primary raw. An uploaded
            # attachment is still a normal parser candidate; preserve the
            # original pointer and immutable receipt instead of rewriting it.
            raw = (
                s.get(RawFile, case.raw_record_id)
                if case.raw_record_id
                else attachments[0][1]
            )
            if not raw or raw.dataset != self.dataset:
                raise AppError("NOT_FOUND", "找不到適用原始證據。", 404)
            data = self.store.read(raw)
            saved_closings, saved_supplements = [], []
            if target and not closing_documents:
                for support in s.scalars(
                    select(AutomationCase).where(
                        AutomationCase.target_id == target.id,
                        AutomationCase.dataset == self.dataset,
                        AutomationCase.status == "supporting",
                    )
                ):
                    if support.raw_record_id:
                        proof_raw = s.get(RawFile, support.raw_record_id)
                        saved_closings.append(
                            (
                                support.details.get("filing", {}),
                                proof_raw,
                                self.store.read(proof_raw),
                            )
                        )
            if target and supplement_documents is None:
                from bond_agent.automation.supplements import FORMS

                for support in s.scalars(
                    select(AutomationCase).where(
                        AutomationCase.target_id == target.id,
                        AutomationCase.dataset == self.dataset,
                        AutomationCase.status != "excluded",
                        AutomationCase.id != case.id,
                        AutomationCase.details["filing"]["form"].astext.in_(FORMS),
                    )
                ):
                    if support.raw_record_id:
                        support_raw = s.get(RawFile, support.raw_record_id)
                        if support_raw and support_raw.dataset == self.dataset:
                            saved_supplements.append(
                                (support.details.get("filing", {}), support_raw, None)
                            )
        rows, parse_error = [], None
        for proposed_raw, proposed_data in [
            (raw, data),
            *((r, self.store.read(r)) for _, r in attachments),
        ]:
            try:
                proposed_rows = candidates(proposed_data, proposed_raw.media_type)
            except AppError as error:
                parse_error = error
                continue
            if proposed_rows and (
                not rows
                or all(
                    r["extraction_status"] == "complete_terms" for r in proposed_rows
                )
            ):
                rows, raw, data = proposed_rows, proposed_raw, proposed_data
        if not rows and parse_error:
            return self._result(case.id, "needs_data", parse_error.code)
        if not target:
            return self._result(
                case.id, "needs_data", "COMPANY_MAPPING_REQUIRED", {"candidates": rows}
            )
        if not rows:
            return self._result(case.id, "needs_data", "NO_SUPPORTED_TERMS_FOUND")
        proofs = list(closing_documents or saved_closings)
        proofs.extend((a, r, self.store.read(r)) for a, r in attachments)
        imported, failures = [], []
        for n, row in enumerate(rows):
            reason = ""
            if row["coupon_type"] != "fixed" or row["currency"] not in {"USD", "EUR"}:
                reason = "UNSUPPORTED_PRODUCT"
            elif row["extraction_status"] != "complete_terms":
                reason = "AMBIGUOUS_TERMS"
            elif row["issue_date"] > date.today().isoformat():
                reason = "FUTURE_ISSUANCE"
            elif not case.details.get("issuer_country"):
                reason = "ISSUER_COUNTRY_REQUIRED"
            proof = None
            if not reason:
                for filing, proof_raw, proof_data in proofs:
                    quote = closing_proof(row, proof_data, proof_raw.media_type)
                    if quote:
                        proof = (filing, proof_raw, proof_data, quote)
                        break
                if not proof:
                    reason = "ISSUANCE_EVIDENCE_REQUIRED"
            if reason:
                failures.append({"candidate": row, "reason": reason})
                continue
            try:
                from bond_agent.automation.supplements import enrich_row

                enriched, supplemental = enrich_row(
                    self,
                    target,
                    row,
                    supplement_documents
                    if supplement_documents is not None
                    else saved_supplements,
                    case.details["issuer_name"],
                )
                bond_id = self._collect(
                    target,
                    case,
                    raw,
                    data,
                    enriched,
                    n,
                    proof,
                    supplemental=supplemental,
                    fresh_source_check=fresh_source_check,
                )
                imported.append(bond_id)
            except AppError as error:
                failures.append(
                    {"candidate": row, "reason": error.code, "details": error.details}
                )
        if not imported and target:
            from bond_agent.automation.supplements import supporting_bonds

            associated = supporting_bonds(self, target, case)
            if associated:
                return self._result(
                    case.id,
                    "supporting",
                    "TERMS_SUPPORT_SOURCE",
                    {"supporting_bond_ids": associated},
                )
        return self._result(
            case.id,
            "needs_data" if failures else "collected",
            failures[0]["reason"] if failures else "",
            {"candidates": rows, "failures": failures, "imported_bond_ids": imported},
            imported[0] if len(imported) == 1 else None,
        )

    def _collect(
        self,
        target,
        case,
        raw,
        data,
        row,
        index,
        proof,
        *,
        supplemental=(),
        fresh_source_check=False,
    ):
        from bond_agent.automation.company_mapping import target_authority
        from bond_agent.automation.supplements import collection_authority

        with (
            collection_authority(self, target, case, supplemental) as bindings,
            target_authority(self, target),
        ):
            return self._collect_authorized(
                target,
                case,
                raw,
                data,
                row,
                index,
                proof,
                supplemental=supplemental,
                fresh_source_check=fresh_source_check,
                source_case_bindings=bindings,
            )

    def _collect_authorized(
        self,
        target,
        case,
        raw,
        data,
        row,
        index,
        proof,
        *,
        supplemental=(),
        fresh_source_check=False,
        source_case_bindings=None,
    ):
        from bond_agent.automation.company_mapping import conflict_pending

        with Session(self.engine) as session:
            current = self._case(session, case.id)
            if (
                conflict_pending(current)
                or current.target_id != target.id
                or any(
                    getattr(current, key) != getattr(case, key)
                    for key in ("raw_record_id", "attachments")
                )
                or any(
                    current.details.get(key) != case.details.get(key)
                    for key in (
                        "issuer_name",
                        "issuer_country",
                        "manual_company_mapping",
                    )
                )
            ):
                raise AppError(
                    "SOURCE_RECHECK_REQUIRED",
                    "原文或公司對照已變更，未使用舊處理結果；請重新處理已保存原文。",
                    409,
                )
        # Stable issuer/bond keys preserve existing manual records and exact values.
        ticker = (target.ticker.split("/")[0] or target.cik)[:12]
        code = (
            "SEC-"
            + ticker
            + "-"
            + row["currency"]
            + "-"
            + row["issue_date"].replace("-", "")
            + "-"
            + row["maturity_date"].replace("-", "")
            + "-"
            + row["coupon_rate_pct"]
        )
        isin = valid_isin(row.get("isin"))
        if isin:
            code = isin
        issuer_code = "SEC-CIK-" + target.cik
        issuer_name = case.details["issuer_name"]
        country = case.details["issuer_country"]
        with Session(self.engine) as s:
            issuer = s.scalar(
                select(Issuer).where(
                    Issuer.dataset == self.dataset, Issuer.code == issuer_code
                )
            )
            existing = None
            if issuer:
                if (
                    case.details.get("manual_company_mapping")
                    and country != issuer.country
                ):
                    raise AppError(
                        "COMPANY_MAPPING_CONFLICT",
                        "已收錄發行人國別與本次人工對照不同；未建立債券，也不覆寫發行人權威資料。",
                        409,
                    )
                issuer_name, country = issuer.name, issuer.country
                matches, same_dates = [], []
                for item in s.scalars(
                    select(Bond).where(
                        Bond.dataset == self.dataset, Bond.issuer_id == issuer.id
                    )
                ):
                    same = all(
                        str(item.facts.get(k)) == str(row[k])
                        for k in ("currency", "issue_date", "maturity_date")
                    )
                    if same:
                        same_dates.append(item)
                    if (
                        same
                        and item.facts.get("coupon_rate_pct") is not None
                        and Decimal(item.facts["coupon_rate_pct"])
                        == Decimal(row["coupon_rate_pct"])
                        and (
                            not isin
                            or not item.facts.get("isin")
                            or item.facts["isin"] == isin
                        )
                    ):
                        matches.append(item)
                if len(matches) > 1:
                    raise AppError(
                        "AMBIGUOUS_BOND_MAPPING",
                        "同發行人多券符合日期與票息，須補唯一識別證據。",
                        409,
                    )
                existing = matches[0] if matches else None
                if (
                    not existing
                    and same_dates
                    and (
                        not isin
                        or any(
                            item.facts.get("isin") in {None, isin}
                            for item in same_dates
                        )
                    )
                ):
                    raise AppError(
                        "FACT_CONFLICT",
                        "同發行人、幣別與完整日期的既有券票息不符；保留人工更正，不另建券。",
                        409,
                    )
            if existing:
                for k in ("currency", "issue_date", "maturity_date"):
                    if str(existing.facts.get(k)) != str(row[k]):
                        raise AppError(
                            "FACT_CONFLICT", "同券既有權威條款不符，保留人工核對。", 409
                        )
                bond_id = str(existing.id)
            else:
                bond_id = None
        ranking = closing_seniority(row, proof[2], proof[1].media_type)
        field_proofs = deepcopy(row.get("evidence", {}).get("fields", {}))
        if ranking:
            field_proofs["seniority"] = ranking
        from bond_agent.master_data.terms import disclosure_values

        disclosure = row.get("issuance_disclosures")
        if disclosure:
            field_proofs["issuance_disclosures"] = deepcopy(disclosure)
        verified_terms = {
            "currency": row["currency"],
            "isin": isin,
            "issue_market": "SEC-registered corporate notes",
            "issue_date": row["issue_date"],
            "maturity_date": row["maturity_date"],
            "coupon_type": "fixed",
            "coupon_rate_pct": row["coupon_rate_pct"],
            "payment_frequency": row.get("payment_frequency"),
            "day_count": row.get("day_count"),
            "seniority": ranking["value"] if ranking else row.get("seniority"),
            "callable": row.get("callable"),
            "guarantor": None,
        }
        if disclosure:
            verified_terms["issuance_disclosures"] = disclosure_values(
                disclosure, row["currency"]
            )
        enrichment = (
            self.rt.master.prepare_terms_enrichment(bond_id, verified_terms)
            if bond_id
            else None
        )
        recheck = enrichment["expected"] if enrichment else None
        if enrichment and enrichment["fields"] and not fresh_source_check:
            raise AppError(
                "SOURCE_RECHECK_REQUIRED",
                "舊NULL補值需本輪上游成功核對，cached重解析不延長有效期。",
                409,
            )
        if not bond_id:
            record = {
                "synthetic": False,
                "event_type": "terms",
                "sequence": 1,
                "effective_at": row["issue_date"] + "T00:00:00+00:00",
                "issuer_code": issuer_code,
                "issuer_name": issuer_name,
                "issuer_country": country,
                "bond_code": code,
                "isin": isin,
                "currency": row["currency"],
                "issue_market": "SEC-registered corporate notes",
                "issue_date": row["issue_date"],
                "maturity_date": row["maturity_date"],
                "coupon_type": "fixed",
                "coupon_rate_pct": row["coupon_rate_pct"],
                "payment_frequency": verified_terms["payment_frequency"],
                "day_count": verified_terms["day_count"],
                "seniority": verified_terms["seniority"],
                "callable": verified_terms["callable"],
                "guarantor": None,
                "source_evidence": {
                    "pricing_url": case.url,
                    "raw_sha256": raw.sha256,
                    **row["evidence"],
                    "closing_quote": proof[3],
                },
            }
            manual_mapping = case.details.get("manual_company_mapping")
            if manual_mapping:
                record["issuer_country_provenance"] = {
                    "source": "manual",
                    "case_id": str(case.id),
                    **{
                        key: manual_mapping[key]
                        for key in ("request_id", "actor_id", "reason", "confirmed_at")
                    },
                }
            from bond_agent.master_data.enrichment import (
                initial_disclosures,
                initial_fields,
            )

            if disclosure:
                record["issuance_disclosures"] = verified_terms["issuance_disclosures"]
                record["source_evidence"]["issuance_disclosures"] = initial_disclosures(
                    self.rt.master,
                    record,
                    raw,
                    disclosure,
                    [
                        (raw, case.url or None),
                        (proof[1], proof[0].get("url")),
                        *((r, f.get("url")) for f, r, _ in supplemental),
                    ],
                )

            record["source_evidence"]["fields"] = initial_fields(
                self.rt.master,
                record,
                raw,
                field_proofs,
                [
                    (raw, case.url or None),
                    (proof[1], proof[0].get("url")),
                    *((r, f.get("url")) for f, r, _ in supplemental),
                ],
            )
            bond_id = self.rt.master.apply(record, input_file=raw, input_index=index)[
                "id"
            ]
        evidence, equivalent_hashes = [], {}
        for source_raw, source_data, title, url, key, required in (
            (
                raw,
                data,
                case.title,
                case.url if raw.source == "sec" else None,
                "automation-pricing:" + str(case.id),
                True,
            ),
            (
                proof[1],
                proof[2],
                "Issuance closing evidence",
                proof[0].get("url") or None,
                "automation-closing:" + str(proof[1].id),
                False,
            ),
            *(
                (
                    support_raw,
                    support_data,
                    issuer_name + " prospectus supplement",
                    filing["url"],
                    "automation-supplement:" + digest([target.cik, filing["url"]]),
                    True,
                )
                for filing, support_raw, support_data in supplemental
            ),
        ):
            identity, cached = None, None
            if url:
                with Session(self.engine) as s:
                    previous = list(
                        s.scalars(
                            select(SourceDocument)
                            .where(
                                SourceDocument.dataset == self.dataset,
                                SourceDocument.bond_id == UUID(str(bond_id)),
                                SourceDocument.source_url == url,
                            )
                            .order_by(SourceDocument.revision.desc())
                        )
                    )
                    latest = {}
                    for item in previous:
                        latest.setdefault(item.source_key, item)
                for item in latest.values():
                    if (
                        self.rt.rag.policy(bond_id, item.source_key)["state"]
                        != "active"
                    ):
                        raise AppError(
                            "SOURCE_POLICY_REQUIRED",
                            "相同原文已有人工隔離／撤回政策，不另建來源繞過。",
                            409,
                        )
                if latest:
                    identity = next(iter(latest))
                    if (
                        latest[identity].content_hash == source_raw.sha256
                        and not fresh_source_check
                    ):
                        cached = latest[identity]
            checked_after = utcnow()
            doc = cached or self.rt.rag.register(
                bond_id,
                source_data,
                source_raw.media_type,
                title,
                "en",
                url,
                source_key=key if not identity else None,
                _source_identity=identity,
                required=required,
                origin="sec" if url else "manual",
            )
            if self.rt.rag.policy(bond_id, doc.source_key)["state"] != "active":
                raise AppError(
                    "SOURCE_POLICY_REQUIRED",
                    "原文受人工政策或解析隔離，不能自動解除。",
                    409,
                )
            pin = self._collection_evidence(
                doc, source_raw, source_data, bond_id, url, checked_after
            )
            evidence.append(pin)
            if url in (source_case_bindings or {}):
                dependent_fields = sorted(
                    field
                    for field in (
                        "payment_frequency",
                        "day_count",
                        "seniority",
                        "callable",
                    )
                    if isinstance(field_proofs.get(field), dict)
                    and field_proofs[field].get("raw_sha256") == source_raw.sha256
                )
                if dependent_fields:
                    self.rt.rag.require_financial_source(
                        bond_id,
                        doc.id,
                        doc.content_hash,
                        source_case_bindings[url],
                        source_raw.id,
                        dependent_fields,
                        proofs={
                            field: field_proofs[field] for field in dependent_fields
                        },
                    )
                    with Session(self.engine) as current:
                        doc = current.get(SourceDocument, doc.id)
            if doc.lifecycle != "active":
                raise AppError(
                    "SOURCE_POLICY_REQUIRED",
                    "原文尚未通過本輪適用性或解析檢查。",
                    409,
                )
            if doc.content_hash != source_raw.sha256:
                previous = equivalent_hashes.setdefault(
                    source_raw.sha256, doc.content_hash
                )
                if previous != doc.content_hash:
                    raise AppError(
                        "SOURCE_EQUIVALENCE_INVALID",
                        "相同收件對應不同原文證據，請管理者核對。",
                        409,
                    )
        if equivalent_hashes:

            def rebind(value):
                if isinstance(value, dict):
                    for key, item in value.items():
                        if key == "raw_sha256" and isinstance(item, str):
                            value[key] = equivalent_hashes.get(item, item)
                        else:
                            rebind(item)
                elif isinstance(value, list):
                    for item in value:
                        rebind(item)

            rebind(field_proofs)
        if enrichment and enrichment["fields"]:
            self.rt.master.enrich_terms(
                verified_terms, enrichment, raw, index, evidence, field_proofs
            )
        elif recheck and fresh_source_check:
            self.rt.master.confirm_terms_recheck(
                bond_id, verified_terms, recheck, evidence
            )
        indexing = self.rt.documents.request_index(bond_id)
        if indexing["status"] == "needs_data":
            raise AppError(
                "INDEX_DATA_REQUIRED",
                "原文已保存，但必要來源尚未符合完整索引條件。",
                409,
                {"bond_id": str(bond_id), "indexing": indexing},
            )
        if (
            indexing["status"] == "ready"
            and self.rt.settings.document_publication_mode == "automatic"
        ):
            self.rt.documents.request(bond_id)
        return str(bond_id)

    def _collection_evidence(self, doc, incoming, data, bond_id, url, checked_after):
        """Keep receipt identity separate from attested canonical source bytes."""
        if doc.content_hash == incoming.sha256:
            return {
                "source_document_id": str(doc.id),
                "raw_record_id": str(incoming.id),
            }
        from bond_agent.rag.sec_equivalence import POLICY, official_sec_url

        marker = getattr(doc, "checked_equivalence", None)
        expected = {
            "policy": POLICY,
            "source_document_id": str(doc.id),
            "dataset": self.dataset,
            "bond_id": str(bond_id),
            "source_key": doc.source_key,
            "old_raw_record_id": str(doc.raw_record_id),
            "old_content_hash": doc.content_hash,
            "observed_raw_sha256": incoming.sha256,
        }
        try:
            if (
                not isinstance(marker, dict)
                or any(marker.get(key) != value for key, value in expected.items())
                or not isinstance(marker.get("observed_raw_record_id"), str)
                or doc.dataset != self.dataset
                or incoming.dataset != self.dataset
                or str(doc.bond_id) != str(bond_id)
                or incoming.source != "sec"
                or doc.source_url != url
                or not official_sec_url(url)
            ):
                raise ValueError("equivalence scope")
            with Session(self.engine) as session, session.begin():
                stored = session.get(SourceDocument, doc.id)
                original = session.get(RawFile, doc.raw_record_id)
                observed = session.get(RawFile, UUID(marker["observed_raw_record_id"]))
                receipt = session.get(RawFile, incoming.id)
                attestation = session.scalar(
                    select(AuditEvent.id)
                    .where(
                        AuditEvent.dataset == self.dataset,
                        AuditEvent.actor_id == "system-sec-sync",
                        AuditEvent.action == "source_equivalence_checked",
                        AuditEvent.subject == str(doc.id),
                        AuditEvent.detail == marker,
                        AuditEvent.created_at >= checked_after,
                    )
                    .limit(1)
                )
                if (
                    not attestation
                    or not stored
                    or stored.dataset != self.dataset
                    or str(stored.bond_id) != str(bond_id)
                    or stored.source_key != doc.source_key
                    or stored.source_url != url
                    or stored.raw_record_id != doc.raw_record_id
                    or stored.content_hash != doc.content_hash
                    or stored.lifecycle != "active"
                    or not stored.checked_at
                    or stored.checked_at < checked_after
                    or not original
                    or not observed
                    or not receipt
                    or any(
                        raw.dataset != self.dataset or raw.source != "sec"
                        for raw in (original, observed, receipt)
                    )
                    or original.sha256 != doc.content_hash
                    or observed.sha256 != incoming.sha256
                    or receipt.sha256 != incoming.sha256
                    or original.media_type != observed.media_type
                    or receipt.media_type != observed.media_type
                    or self.store.read(observed) != data
                    or self.store.read(receipt) != data
                ):
                    raise ValueError("equivalence raw pins")
                self.store.read(original)
                session.add(
                    AuditEvent(
                        dataset=self.dataset,
                        actor_id="system-sec-discovery",
                        action="sec_equivalent_receipt_linked",
                        subject=str(doc.id),
                        detail={**marker, "input_raw_record_id": str(receipt.id)},
                    )
                )
        except (KeyError, ValueError, TypeError, OSError) as error:
            raise AppError(
                "SOURCE_EQUIVALENCE_INVALID",
                "原文等同核對標記或收件證據不符，未更新條款。",
                409,
            ) from error
        return {
            "source_document_id": str(doc.id),
            "raw_record_id": str(doc.raw_record_id),
        }

    def upload(
        self, data, media_type, filename, *, bond_id=None, case_id=None, target_id=None
    ):
        from bond_agent.rag.limits import MAX_RAW_BYTES, require_budget

        require_budget("raw_bytes", len(data), MAX_RAW_BYTES)
        if not data:
            raise AppError("EMPTY_DOCUMENT", "上傳檔案不可為空。", 422)
        if bond_id:
            self.rt.master.get(bond_id)
        with Session(self.engine) as s:
            original = self._case(s, case_id) if case_id else None
            if original and original.status == "excluded":
                raise AppError(
                    "CASE_EXCLUDED", "案件已人工排除，補件不解除此決定。", 409
                )
            target = (
                self._target(s, target_id or original.target_id)
                if target_id or (original and original.target_id)
                else None
            )
            if target and (not target.enabled or target.excluded):
                raise AppError("TARGET_EXCLUDED", "公司目標已停用或排除。", 409)
        from hashlib import sha256

        raw = self.store.save(
            self.dataset,
            "manual-upload",
            "upload:" + digest([filename, sha256(data).hexdigest()]),
            data,
            media_type,
            evidence_kind="original_file",
        )
        if original:
            from bond_agent.automation.company_mapping import lock_targets
            from bond_agent.automation.supplements import case_lock

            with case_lock(self.engine, self.dataset, [case_id]) as s:
                case = self._case(s, case_id, lock=True)
                if case.status == "excluded":
                    raise AppError(
                        "CASE_EXCLUDED", "案件已人工排除，補件不解除此決定。", 409
                    )
                lock_targets(s, self.dataset, [target_id or case.target_id])
                current_target = (
                    self._target(s, target_id or case.target_id)
                    if target_id or case.target_id
                    else None
                )
                if current_target and (
                    not current_target.enabled or current_target.excluded
                ):
                    raise AppError("TARGET_EXCLUDED", "公司目標已停用或排除。", 409)
                if target_id and case.target_id and case.target_id != target_id:
                    raise AppError(
                        "COMPANY_MAPPING_MISMATCH", "補件目標與原案件公司不符。", 409
                    )
                if target and not case.target_id:
                    case.target_id = target.id
                    case.details = {**case.details, "issuer_name": target.name}
                if not any(a["raw_id"] == str(raw.id) for a in case.attachments):
                    if len(case.attachments) >= 8:
                        raise AppError(
                            "ATTACHMENT_BUDGET",
                            "本案件最多八份補件；請另建適用來源。",
                            422,
                        )
                    case.attachments = [
                        *case.attachments,
                        {"raw_id": str(raw.id), "filename": filename},
                    ]
                case.updated_at = utcnow()
            identifier = case_id
        else:
            profile = {}
            if target:
                with Session(self.engine) as s:
                    index_case = s.scalar(
                        select(AutomationCase).where(
                            AutomationCase.dataset == self.dataset,
                            AutomationCase.target_id == target.id,
                            AutomationCase.identity
                            == digest([str(target.id), "company-index"]),
                        )
                    )
                    profile = index_case.details if index_case else {}
            case = self._save_case(
                digest(
                    ["upload", str(raw.id), str(target_id or ""), str(bond_id or "")]
                ),
                raw=raw,
                target=target,
                title=filename,
                filename=filename,
                details={
                    "issuer_name": profile.get(
                        "issuer_name", target.name if target else ""
                    ),
                    "issuer_country": profile.get("issuer_country"),
                },
            )
            identifier = case.id
        if bond_id:
            doc = self.rt.rag.register(
                bond_id,
                data,
                media_type,
                filename,
                "en",
                source_key="upload:" + str(identifier),
                origin="manual",
            )
            indexing = (
                self.rt.documents.request_index(bond_id)
                if doc.lifecycle == "active"
                else {"status": "needs_data"}
            )
            if (
                indexing["status"] == "ready"
                and self.rt.settings.document_publication_mode == "automatic"
            ):
                self.rt.documents.request(bond_id)
            return self._result(
                identifier,
                "collected" if doc.lifecycle == "active" else "needs_data",
                doc.parse_error.get("code", "") if doc.parse_error else "",
                {"indexing": indexing},
                bond_id,
            )
        return self.process_case(identifier)
