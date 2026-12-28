from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.contracts import utcnow
from bond_agent.errors import AppError
from bond_agent.models import GeneratedDocument, Job, ReviewRecord


def wake_review_jobs(session, dataset, job_id=None):
    """Repair durable decisions without taking a live worker's execution lease."""
    decided = (
        select(GeneratedDocument.job_id)
        .join(ReviewRecord, ReviewRecord.document_id == GeneratedDocument.id)
        .where(GeneratedDocument.dataset == dataset, ReviewRecord.dataset == dataset)
    )
    statement = update(Job).where(
        Job.dataset == dataset, Job.status == "waiting_review", Job.id.in_(decided)
    )
    if job_id is not None:
        statement = statement.where(Job.id == job_id)
    return session.execute(
        statement.values(
            status="queued",
            stage="套用覆核決定",
            next_run_at=utcnow(),
            updated_at=utcnow(),
        )
    ).rowcount


class JobQueue:
    def __init__(self, engine, dataset):
        self.engine, self.dataset = engine, dataset

    def enqueue(self, kind, payload, dedupe_key):
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            statement = insert(Job).values(
                dataset=self.dataset, kind=kind, payload=payload, dedupe_key=dedupe_key
            )
            session.execute(
                statement.on_conflict_do_nothing(
                    index_elements=["dataset", "dedupe_key"]
                )
            )
            return session.scalar(
                select(Job).where(
                    Job.dataset == self.dataset, Job.dedupe_key == dedupe_key
                )
            )

    def get(self, job_id):
        with Session(self.engine) as session:
            job = session.scalar(
                select(Job).where(
                    Job.id == UUID(str(job_id)), Job.dataset == self.dataset
                )
            )
            if job is None:
                raise AppError("NOT_FOUND", "找不到工作。", 404)
            return job

    def claim(self, worker_id):
        now = utcnow()
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            job = session.scalar(
                select(Job)
                .where(
                    Job.dataset == self.dataset,
                    or_(
                        and_(Job.status == "queued", Job.next_run_at <= now),
                        and_(Job.status == "running", Job.lease_until < now),
                    ),
                )
                .order_by(Job.created_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if job is None:
                return None
            job.status = "running"
            job.stage = "處理中"
            job.attempts += 1
            job.lease_token = uuid4()
            job.lease_until = now + timedelta(seconds=120)
            job.worker_id = worker_id
            job.updated_at = now
            job.checkpoint_thread_id = job.checkpoint_thread_id or str(job.id)
            return job

    def heartbeat(self, job_id, lease_token):
        with Session(self.engine) as session, session.begin():
            result = session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.dataset == self.dataset,
                    Job.status == "running",
                    Job.lease_token == lease_token,
                    Job.lease_until > utcnow(),
                )
                .values(lease_until=utcnow() + timedelta(seconds=120))
            )
            return result.rowcount == 1

    def finish(self, job_id, lease_token, status, result):
        if status not in {
            "succeeded",
            "failed",
            "waiting_data",
            "waiting_review",
            "superseded",
        }:
            raise ValueError(status)
        with Session(self.engine) as session, session.begin():
            changed = session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.dataset == self.dataset,
                    Job.status == "running",
                    Job.lease_token == lease_token,
                    Job.lease_until > utcnow(),
                )
                .values(
                    status=status,
                    result=result,
                    stage={
                        "waiting_review": "等待覆核",
                        "waiting_data": "等待資料",
                        "succeeded": "已完成",
                        "superseded": "已有新版",
                    }.get(status, "處理失敗"),
                    lease_token=None,
                    lease_until=None,
                    updated_at=utcnow(),
                )
            )
            if changed.rowcount != 1:
                raise AppError("LEASE_LOST", "工作執行權已更新。", 409)
            if status == "waiting_review":
                wake_review_jobs(session, self.dataset, job_id)

    def reconcile_reviews(self):
        with Session(self.engine) as session, session.begin():
            return wake_review_jobs(session, self.dataset)

    def defer_source(self, job_id, lease_token, seconds):
        """Waiting for budget is not a failed network attempt; retain lease fencing."""
        now = utcnow()
        due = now + timedelta(seconds=max(1, int(seconds)))
        with Session(self.engine) as session, session.begin():
            changed = session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.dataset == self.dataset,
                    Job.status == "running",
                    Job.lease_token == lease_token,
                    Job.lease_until > now,
                )
                .values(
                    status="queued",
                    stage="等待來源更新額度",
                    next_run_at=due,
                    attempts=Job.attempts - 1,
                    lease_token=None,
                    lease_until=None,
                    updated_at=now,
                    result={
                        "error_code": "SOURCE_RATE_LIMITED",
                        "next_allowed_at": due.isoformat(),
                    },
                )
            )
            if changed.rowcount != 1:
                raise AppError("LEASE_LOST", "工作執行權已更新。", 409)

    def fail(self, job_id, lease_token, code, retry=True, retry_after=None):
        retryable = code in {
            "NETWORK_ERROR",
            "TIMEOUT",
            "SOURCE_UNAVAILABLE",
            "MODEL_UNAVAILABLE",
            "DB_TRANSIENT_ERROR",
            "JOB_MODEL_CONFIG_MISMATCH",
            "JOB_MODEL_MODE_MISMATCH",
        }
        job = self.get(job_id)
        if retry and retryable and job.attempts < 3:
            with Session(self.engine) as session, session.begin():
                changed = session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.dataset == self.dataset,
                        Job.status == "running",
                        Job.lease_token == lease_token,
                        Job.lease_until > utcnow(),
                    )
                    .values(
                        status="queued",
                        stage="稍後重試",
                        next_run_at=utcnow()
                        + timedelta(seconds=max(2**job.attempts, retry_after or 0)),
                        lease_token=None,
                        lease_until=None,
                        result={"error_code": code, "retryable": True},
                    )
                )
                if changed.rowcount != 1:
                    raise AppError("LEASE_LOST", "工作執行權已更新。", 409)
        else:
            self.finish(
                job_id,
                lease_token,
                "failed",
                {"error_code": code, "retryable": retryable},
            )

    def resume(self, job_id):
        with Session(self.engine) as session, session.begin():
            session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.dataset == self.dataset,
                    Job.status.in_(["waiting_data", "waiting_review"]),
                )
                .values(
                    status="queued",
                    next_run_at=utcnow(),
                    lease_token=None,
                    lease_until=None,
                )
            )

    def retry(self, job_id):
        job = self.get(job_id)
        if job.status != "failed" or not job.result.get("retryable"):
            raise AppError("REBUILD_REQUIRED", "此工作需要修正資料或重新產稿。", 409)
        with Session(self.engine) as session, session.begin():
            session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.dataset == self.dataset,
                    Job.status == "failed",
                )
                .values(status="queued", next_run_at=utcnow())
            )
