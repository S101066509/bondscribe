"""Source schedules and job creation share a locked, durable database transaction."""

import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import String, cast, select
from sqlalchemy.orm import Session

from bond_agent.contracts import DTO, utcnow
from bond_agent.errors import AppError
from bond_agent.ingestion.policy import (
    MAX_RUNS_PER_HOUR,
    MIN_INTERVAL_MINUTES,
    consume,
    next_allowed,
    recent_starts,
    require_allowed,
)
from bond_agent.models import (
    CompanyTarget,
    Job,
    RawFile,
    SourceConfig,
    SourceDocument,
    SourcePolicy,
    SourceRun,
)


class ScheduleUpdate(DTO):
    mode: Literal["manual", "interval", "daily"] = "daily"
    interval_minutes: int = Field(default=20, ge=20, le=10080)
    daily_time: str = Field(default="00:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    timezone: Literal["Asia/Taipei", "UTC"] = "Asia/Taipei"


def next_due(rule, now):
    if rule.mode == "manual":
        return None
    if rule.mode == "interval":
        return now + timedelta(minutes=rule.interval_minutes)
    local = now.astimezone(ZoneInfo(rule.timezone))
    hour, minute = map(int, rule.daily_time.split(":"))
    due = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if due <= local:
        due += timedelta(days=1)
    return due.astimezone(UTC)


def sec_targets(session, dataset):
    """Only previously imported SEC documents, never infer a bond from a company."""
    from bond_agent.ingestion.sec import SecEdgarProvider

    targets = {}
    excluded_ciks = {
        target.cik.lstrip("0").zfill(10)
        for target in session.scalars(
            select(CompanyTarget).where(
                CompanyTarget.dataset == dataset,
                (CompanyTarget.enabled.is_(False) | CompanyTarget.excluded.is_(True)),
            )
        )
    }
    policies = {
        (str(p.bond_id), p.source_key): p.state
        for p in session.scalars(
            select(SourcePolicy).where(SourcePolicy.dataset == dataset)
        )
    }
    rows = session.scalars(
        select(SourceDocument)
        .join(RawFile, SourceDocument.raw_record_id == RawFile.id)
        .where(
            SourceDocument.dataset == dataset,
            RawFile.dataset == dataset,
            RawFile.source == "sec",
        )
        .order_by(SourceDocument.revision.desc())
    )
    latest = {}
    for doc in rows:
        latest.setdefault((str(doc.bond_id), doc.source_key), doc)
    for key, doc in latest.items():
        if policies.get(key, "active") != "active" or doc.lifecycle in {
            "withdrawn",
            "replaced",
        }:
            continue
        if not doc.source_url:
            continue
        try:
            SecEdgarProvider.check_url(doc.source_url)
        except (AppError, ValueError):
            continue
        cik = re.fullmatch(
            r"/Archives/edgar/data/([0-9]{1,10})/.+", urlsplit(doc.source_url).path
        )
        if cik and cik[1].lstrip("0").zfill(10) in excluded_ciks:
            continue
        key = (str(doc.bond_id), doc.source_url)
        targets.setdefault(
            key,
            {
                "bond_id": str(doc.bond_id),
                "url": doc.source_url,
                "title": doc.title,
                "source_identity": doc.source_key,
            },
        )
    return list(targets.values())


class SourceScheduler:
    def __init__(self, engine, settings):
        self.engine, self.settings, self.dataset = engine, settings, settings.data_mode
        self._initialized = False

    def initialize(self, now=None):
        if self._initialized:
            return
        from bond_agent.ingestion.config import ensure_sources

        now = now or utcnow()
        ensure_sources(self.engine, self.dataset)
        with Session(self.engine) as s, s.begin():
            for row in s.scalars(
                select(SourceConfig)
                .where(SourceConfig.dataset == self.dataset)
                .with_for_update()
            ):
                if not row.schedule.get("policy_version"):
                    state = row.schedule or {}
                    values = {
                        k: state[k] for k in ScheduleUpdate.model_fields if k in state
                    }
                    if (
                        state.get("mode") == "interval"
                        and state.get("interval_minutes", 5) < MIN_INTERVAL_MINUTES
                    ):
                        values.update(
                            mode="daily", daily_time="00:00", timezone="Asia/Taipei"
                        )
                    values["interval_minutes"] = max(
                        MIN_INTERVAL_MINUTES,
                        values.get("interval_minutes", MIN_INTERVAL_MINUTES),
                    )
                    rule = ScheduleUpdate(**values)
                    self._supersede(s, row)
                    due = next_due(rule, now)
                    row.schedule = {
                        **state,
                        **rule.model_dump(),
                        "revision": state.get("revision", 0) + 1,
                        "policy_version": 1,
                        "next_run_at": due.isoformat() if due else None,
                    }
                    if not row.request_state:
                        times = list(
                            s.scalars(
                                select(SourceRun.created_at)
                                .where(
                                    SourceRun.dataset == self.dataset,
                                    SourceRun.source_id == row.source_id,
                                    SourceRun.created_at > now - timedelta(hours=1),
                                )
                                .order_by(SourceRun.created_at.desc())
                                .limit(MAX_RUNS_PER_HOUR)
                            )
                        )
                        row.request_state = {
                            "starts": [stamp.isoformat() for stamp in sorted(times)]
                        }
        self._initialized = True

    def _row(self, s, source_id):
        row = s.scalar(
            select(SourceConfig)
            .where(
                SourceConfig.dataset == self.dataset,
                SourceConfig.source_id == source_id,
            )
            .with_for_update()
        )
        if not row:
            raise AppError("NOT_FOUND", "找不到資料來源。", 404)
        return row

    def blocked(self, s, row):
        if row.source_id == "licensed":
            return (
                "ADAPTER_REQUIRED",
                "尚未指定供應商及完成接入器，取得單位授權與 API 規格後才能更新。",
            )
        if row.source_id == "fixture" and self.dataset != "demo":
            return "DEMO_ONLY", "示範來源只在 demo 資料集更新。"
        if not row.enabled:
            return "SOURCE_DISABLED", "請先完成來源設定並啟用。"
        if row.source_id == "sec":
            if self.dataset != "live":
                return "LIVE_ONLY", "SEC 真實文件須在 live 資料集接入。"
            from bond_agent.ingestion.sec import SecEdgarProvider

            try:
                SecEdgarProvider({**row.config, "enabled": row.enabled})
            except AppError as error:
                return error.code, error.message
            from bond_agent.automation.service import enabled_targets

            if not sec_targets(s, self.dataset) and not enabled_targets(
                s, self.dataset
            ):
                return (
                    "SOURCE_MAPPING_REQUIRED",
                    "尚未設定追蹤公司；請加入公司目標，或補入已確認適用的SEC文件。",
                )
        return None

    def _view(self, s, row):
        from bond_agent.ingestion.config import source_view

        blocked = self.blocked(s, row)
        state = row.schedule or {}
        now = utcnow()
        allowed_at = self.allowed_at(row, now, trigger="manual")
        limited = allowed_at > now
        scheduled_allowed_at = self.allowed_at(row, now, trigger="scheduled")
        scheduled_limited = scheduled_allowed_at > now
        next_run = state.get("next_run_at")
        if next_run and scheduled_limited:
            next_run = max(datetime.fromisoformat(next_run), scheduled_allowed_at).isoformat()
        period = (
            86400
            if state.get("mode") == "daily"
            else state.get("interval_minutes", 5) * 60
            if state.get("mode") == "interval"
            else None
        )
        freshness_warning = (
            "更新間隔超過目前資料有效期；兩次更新之間可能顯示資料逾期，請縮短間隔或確認資料適用政策。"
            if period and period > self.settings.source_freshness_seconds
            else None
        )
        job = (
            s.get(Job, UUID(state["last_job_id"])) if state.get("last_job_id") else None
        )
        last_job = None
        if job and job.dataset == self.dataset:
            last_job = {
                "id": str(job.id),
                "status": job.status,
                "stage": job.stage,
                "updated_at": job.updated_at,
                "error_code": job.result.get("error_code"),
            }
        return {
            **source_view(row),
            "freshness_warning": freshness_warning,
            "request_policy": {
                "min_interval_seconds": self.settings.source_manual_min_interval_seconds,
                "min_interval_minutes": self.settings.source_manual_min_interval_seconds / 60,
                "max_runs_per_hour": self.settings.source_manual_max_runs_per_hour,
                "runs_in_last_hour": len(recent_starts(self._request_state(row, "manual"), now)),
                "next_allowed_at": allowed_at.isoformat() if limited else None,
                "can_request": not blocked and not limited,
            },
            "scheduled_request_policy": {
                "min_interval_minutes": MIN_INTERVAL_MINUTES,
                "max_runs_per_hour": MAX_RUNS_PER_HOUR,
                "runs_in_last_hour": len(recent_starts(row.request_state, now)),
                "next_allowed_at": scheduled_allowed_at.isoformat() if scheduled_limited else None,
                "can_request": not blocked and not scheduled_limited,
            },
            "schedule": {
                **state,
                "next_run_at": None if blocked else next_run,
            },
            "can_update": not blocked,
            "update_blocked_reason": blocked[1] if blocked else None,
            "last_job": last_job,
            "update_scope": "重新核對已匯入且已確認對照的 SEC 文件；不會自動發現新申報、行情或評等。"
            if row.source_id == "sec"
            else None,
        }

    def views(self):
        self.initialize()
        with Session(self.engine) as s:
            return [
                self._view(s, r)
                for r in s.scalars(
                    select(SourceConfig)
                    .where(SourceConfig.dataset == self.dataset)
                    .order_by(SourceConfig.source_id)
                )
            ]

    def configure(self, source_id, rule, now=None):
        now = now or utcnow()
        self.initialize(now)
        with Session(self.engine) as s, s.begin():
            row = self._row(s, source_id)
            blocked = self.blocked(s, row)
            if rule.mode != "manual" and blocked:
                raise AppError(*blocked, 409)
            self._supersede(s, row)
            due = next_due(rule, now)
            row.schedule = {
                **row.schedule,
                **rule.model_dump(),
                "revision": row.schedule.get("revision", 0) + 1,
                "next_run_at": due.isoformat() if due else None,
            }
            s.flush()
            return self._view(s, row)

    def _supersede(self, s, row):
        for job in s.scalars(
            select(Job)
            .where(
                Job.dataset == self.dataset,
                Job.kind == "sync",
                Job.status == "queued",
                Job.payload["source"].astext == row.source_id,
                Job.payload["trigger"].astext.in_(["scheduled", "bootstrap"]),
            )
            .with_for_update()
        ):
            job.status, job.stage = "superseded", "排程已變更"
            job.updated_at = utcnow()

    @staticmethod
    def _request_state(row, trigger):
        return (row.request_state or {}).get("manual", {}) if trigger == "manual" else (row.request_state or {})

    def _request_limits(self, trigger):
        if trigger == "manual":
            return {"min_interval_seconds": self.settings.source_manual_min_interval_seconds, "max_runs_per_hour": self.settings.source_manual_max_runs_per_hour}
        return {"min_interval_seconds": MIN_INTERVAL_MINUTES * 60, "max_runs_per_hour": MAX_RUNS_PER_HOUR}

    def allowed_at(self, row, now, *, trigger):
        return next_allowed(self._request_state(row, trigger), now, **self._request_limits(trigger))

    def _enqueue(self, s, row, trigger, now):
        existing = s.scalar(
            select(Job)
            .where(
                Job.dataset == self.dataset,
                Job.kind == "sync",
                Job.status.in_(["queued", "running"]),
                Job.payload["source"].astext == row.source_id,
            )
            .order_by(Job.created_at)
            .limit(1)
            .with_for_update()
        )
        if existing:
            if trigger == "manual" and existing.status == "queued":
                require_allowed(self._request_state(row, trigger), now, **self._request_limits(trigger))
                existing.payload = {**existing.payload, "trigger": "manual"}
                existing.next_run_at, existing.stage = now, "等待處理"
            return existing
        allowed_at = self.allowed_at(row, now, trigger=trigger)
        if trigger not in {"demand", "bootstrap"}:
            require_allowed(self._request_state(row, trigger), now, **self._request_limits(trigger))
        job = Job(
            dataset=self.dataset,
            kind="sync",
            dedupe_key=f"source:{row.source_id}:{uuid4()}",
            payload={
                "source": row.source_id,
                "event": "recheck" if row.source_id == "fixture" else "seed_v1",
                "trigger": trigger,
                "schedule_revision": row.schedule["revision"],
            },
            next_run_at=max(now, allowed_at),
            stage="等待來源更新額度" if allowed_at > now else "等待處理",
        )
        s.add(job)
        s.flush()
        return job

    def request(self, source_id, now=None, *, trigger="manual", freshness_keys=None):
        now = now or utcnow()
        self.initialize(now)
        with Session(self.engine, expire_on_commit=False) as s, s.begin():
            row = self._row(s, source_id)
            blocked = self.blocked(s, row)
            if blocked:
                raise AppError(*blocked, 409)
            active = s.scalar(
                select(Job)
                .where(
                    Job.dataset == self.dataset,
                    Job.kind == "sync",
                    Job.status.in_(["queued", "running"]),
                    Job.payload["source"].astext == source_id,
                )
                .limit(1)
            )
            if freshness_keys and not active:
                previous = s.scalar(
                    select(Job)
                    .where(
                        Job.dataset == self.dataset,
                        Job.kind == "sync",
                        Job.payload["source"].astext == source_id,
                        Job.payload["freshness_keys"].contains(freshness_keys),
                    )
                    .order_by(Job.created_at.desc())
                    .limit(1)
                )
                if previous:
                    return previous
            job = self._enqueue(s, row, trigger, now)
            if freshness_keys:
                job.payload = {
                    **job.payload,
                    "freshness_keys": sorted(
                        set(job.payload.get("freshness_keys", [])) | set(freshness_keys)
                    ),
                }
            row.schedule = {**row.schedule, "last_job_id": str(job.id)}
            return job

    def _bootstrap(self, s, row, now):
        """Record first enqueue only; running rounds already own their target snapshot."""
        if row.source_id != "sec":
            return None
        targets = list(
            s.scalars(
                select(CompanyTarget)
                .where(
                    CompanyTarget.dataset == self.dataset,
                    CompanyTarget.enabled.is_(True),
                    CompanyTarget.excluded.is_(False),
                    CompanyTarget.last_success_at.is_(None),
                    CompanyTarget.last_attempt_at.is_(None),
                    CompanyTarget.last_job_id.is_(None),
                    ~select(Job.id)
                    .where(
                        Job.dataset == self.dataset,
                        Job.kind == "automation",
                        Job.payload["target_id"].astext
                        == cast(CompanyTarget.id, String),
                    )
                    .exists(),
                )
                .order_by(CompanyTarget.id)
                # Admin target actions lock target before updating source config;
                # never wait in the opposite order while holding the config lock.
                .with_for_update(skip_locked=True)
            )
        )
        if not targets:
            return None
        active_id = s.scalar(
            select(Job.id)
            .where(
                Job.dataset == self.dataset,
                Job.kind == "sync",
                Job.status.in_(["queued", "running"]),
                Job.payload["source"].astext == "sec",
            )
            .order_by(Job.created_at)
            .limit(1)
        )
        if active_id:
            job = s.scalar(
                select(Job)
                .where(Job.id == active_id, Job.status == "queued")
                .with_for_update(skip_locked=True)
            )
            if job is None:
                return None
            if job.payload.get("trigger") in {"scheduled", "bootstrap"} and (
                job.payload.get("schedule_revision") != row.schedule.get("revision")
            ):
                # A running old revision can return to queued after configure's
                # queued-only retirement. Do not bind a new target to that retry.
                job.status, job.stage = "superseded", "排程已變更"
                job.updated_at = now
                job = self._enqueue(s, row, "bootstrap", now)
        else:
            job = self._enqueue(s, row, "bootstrap", now)
        for target in targets:
            target.last_job_id = job.id
        row.schedule = {**row.schedule, "last_job_id": str(job.id)}
        return job

    def tick(self, now=None):
        now = now or utcnow()
        self.initialize(now)
        enqueued = []
        with Session(self.engine) as s, s.begin():
            for row in s.scalars(
                select(SourceConfig)
                .where(SourceConfig.dataset == self.dataset)
                .with_for_update(skip_locked=True)
            ):
                if row.schedule.get("mode") not in {
                    "daily",
                    "interval",
                } or self.blocked(s, row):
                    continue
                bootstrap = self._bootstrap(s, row, now)
                if bootstrap:
                    enqueued.append(bootstrap.id)
                state = row.schedule
                if not state.get("next_run_at"):
                    continue
                if datetime.fromisoformat(state["next_run_at"]) > now:
                    continue
                allowed_at = next_allowed(row.request_state, now)
                if allowed_at > now:
                    row.schedule = {**state, "next_run_at": allowed_at.isoformat()}
                    continue
                job = self._enqueue(s, row, "scheduled", now)
                due = next_due(
                    ScheduleUpdate(
                        **{k: state[k] for k in ScheduleUpdate.model_fields}
                    ),
                    now,
                )
                row.schedule = {
                    **state,
                    "next_run_at": due.isoformat(),
                    "last_job_id": str(job.id),
                }
                if job.id not in enqueued:
                    enqueued.append(job.id)
        return enqueued

    def admit(self, source_id, now=None, *, trigger="scheduled"):
        """Reserve a round before work, including retries and direct import jobs."""
        now = now or utcnow()
        self.initialize(now)
        with Session(self.engine) as s, s.begin():
            row = self._row(s, source_id)
            if not row.enabled:
                raise AppError("SOURCE_DISABLED", "資料來源尚未啟用。", 409)
            consumed = consume(self._request_state(row, trigger), now, **self._request_limits(trigger))
            row.request_state = {**(row.request_state or {}), "manual": consumed} if trigger == "manual" else {**(row.request_state or {}), **consumed}

    def job_allowed(self, job):
        self.initialize()
        with Session(self.engine) as s:
            row = self._row(s, job.payload["source"])
            if self.blocked(s, row):
                return False
            return job.payload.get("trigger") not in {"scheduled", "bootstrap"} or (
                row.schedule.get("mode") != "manual"
                and row.schedule.get("revision") == job.payload.get("schedule_revision")
            )
