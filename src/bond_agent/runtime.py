"""Application services shared by the API and one durable background worker."""

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.orm import Session

from bond_agent.contracts import utcnow
from bond_agent.errors import AppError
from bond_agent.generation.identity import assert_execution
from bond_agent.generation.model import ModelGateway
from bond_agent.master_data.service import MasterData
from bond_agent.models import (
    AutoPublication,
    GeneratedDocument,
    ReviewRecord,
    SourceConfig,
    SourceRun,
)
from bond_agent.platform.jobs import JobQueue
from bond_agent.rag.indexing import RagIndex
from bond_agent.review.service import ReviewService
from bond_agent.versioning.documents import DocumentService


class Runtime:
    def __init__(self, engine, settings):
        self.engine, self.settings = engine, settings
        self.master = MasterData(engine, settings)
        self.rag = RagIndex(engine, settings)
        self.documents = DocumentService(engine, settings)
        self.review = ReviewService(engine, settings)
        from bond_agent.generation.publication import AutomaticPublicationService

        self.publication = AutomaticPublicationService(engine, settings)
        self.model = ModelGateway(settings)
        self.queue = JobQueue(engine, settings.data_mode)
        from bond_agent.ingestion.scheduling import SourceScheduler

        self.source_scheduler = SourceScheduler(engine, settings)
        from bond_agent.automation.service import AutomationService

        self.automation = AutomationService(self)
        from bond_agent.generation.report_search import ReportSearch

        self.reports = ReportSearch(engine, settings)

    def sync_demo(self, event="seed_v1"):
        from bond_agent.graphs.ingestion import sync_demo

        return sync_demo(self, event)

    def schedule(self):
        self.queue.reconcile_reviews()
        self.documents.retire_legacy_reviews()
        self.documents.reconcile_products(limit=5)
        self.documents.consume_changes()
        self.reports.reconcile(limit=10)
        self.source_scheduler.tick()

    def handle_job(self, job):
        if job.kind == "automation":
            from bond_agent.models import CompanyTarget

            with Session(self.engine) as session:
                target = session.get(CompanyTarget, job.payload["target_id"])
                if (
                    not target
                    or target.dataset != self.settings.data_mode
                    or not target.enabled
                    or target.excluded
                ):
                    return "superseded", {"reason": "公司目標已停用或排除"}
            return "succeeded", self._run_sec(
                lambda provider: self.automation.discover(
                    provider, job.payload["target_id"], job_id=job.id
                ),
                "company_discovery",
                trigger=job.payload.get("trigger", "manual"),
            )
        if job.kind == "automation_case":
            return "succeeded", self.automation.process_case(job.payload["case_id"])
        if job.kind == "sync":
            if job.payload.get("trigger") and not self.source_scheduler.job_allowed(
                job
            ):
                return "superseded", {"reason": "來源停用或排程已變更"}
            if job.payload.get("source") == "fixture":
                self.source_scheduler.admit("fixture", trigger=job.payload.get("trigger", "manual"))
                return "succeeded", self.sync_demo(job.payload.get("event", "seed_v1"))
            if job.payload.get("source") == "sec":
                return "succeeded", self.sync_sec(job_id=job.id, trigger=job.payload.get("trigger", "manual"))
            raise AppError(
                "SOURCE_DISABLED", "尚未配置可更新此債券主資料的授權來源。", 409
            )
        if job.kind == "sec":
            return "succeeded", self.ingest_sec(job.payload)
        if job.kind == "reindex":
            self.rag.build(job.payload["bond_id"])
            self.documents.consume_changes()
            return "succeeded", {"bond_id": job.payload["bond_id"]}
        if job.kind != "document":
            raise AppError("UNKNOWN_JOB", "未知工作類型。", 422)
        from bond_agent.graphs.document import build_document_graph

        try:
            with PostgresSaver.from_conn_string(self.settings.psycopg_dsn) as saver:
                graph = (
                    build_document_graph(self, saver, lease_token=job.lease_token)
                    if job.payload.get("publication_mode") == "automatic"
                    else build_document_graph(self, saver)
                )
                config = {"configurable": {"thread_id": str(job.id)}}
                state = graph.get_state(config)
                interrupts = [i for task in state.tasks for i in task.interrupts]
                with Session(self.engine) as session:
                    automatic = session.scalar(
                        select(GeneratedDocument)
                        .join(
                            AutoPublication,
                            AutoPublication.document_id == GeneratedDocument.id,
                        )
                        .where(
                            GeneratedDocument.job_id == job.id,
                            GeneratedDocument.dataset == self.settings.data_mode,
                            AutoPublication.applied_at.is_not(None),
                        )
                    )
                    if automatic:
                        status = self.publication.publish(automatic.id, job.lease_token)
                        return "succeeded", {
                            "document_id": str(automatic.id),
                            "status": status,
                        }
                    completed = session.scalar(
                        select(GeneratedDocument)
                        .join(
                            ReviewRecord,
                            ReviewRecord.document_id == GeneratedDocument.id,
                        )
                        .where(
                            GeneratedDocument.job_id == job.id,
                            GeneratedDocument.dataset == self.settings.data_mode,
                            ReviewRecord.applied_at.is_not(None),
                        )
                    )
                    if completed:
                        return "succeeded", {
                            "document_id": str(completed.id),
                            "status": completed.status,
                        }
                if not state.created_at or state.next or interrupts:
                    assert_execution(job, self.settings, self.model.settings)
                if not state.created_at:
                    result = graph.invoke({"job_id": str(job.id)}, config)
                elif interrupts:
                    kind = interrupts[0].value.get("kind")
                    if kind != "review":
                        raise AppError("CHECKPOINT_INVALID", "不支援的中斷種類。", 409)
                    with Session(self.engine) as session:
                        doc = session.scalar(
                            select(GeneratedDocument).where(
                                GeneratedDocument.job_id == job.id,
                                GeneratedDocument.dataset == self.settings.data_mode,
                            )
                        )
                        if not doc:
                            raise AppError(
                                "CHECKPOINT_INVALID", "覆核草稿不存在。", 409
                            )
                        decision = session.scalar(
                            select(ReviewRecord).where(
                                ReviewRecord.document_id == doc.id
                            )
                        )
                    if not decision:
                        return "waiting_review", {"document_id": str(doc.id)}
                    result = graph.invoke(
                        Command(resume={"decision_id": str(decision.id)}), config
                    )
                elif state.next:
                    # Resume the saved normal node; no human decision is required.
                    result = graph.invoke(None, config)
                else:
                    # A terminal checkpoint may outlive a crashed queue.finish.
                    result = state.values
                    if not result.get("document_id") or result.get("status") not in {
                        "published",
                        "rejected",
                        "superseded",
                    }:
                        raise AppError("CHECKPOINT_INVALID", "完成狀態不完整。", 409)
                if result.get("__interrupt__"):
                    return "waiting_review", {"document_id": result["document_id"]}
                return "succeeded", {
                    "document_id": result["document_id"],
                    "status": result.get("status"),
                }
        except AppError as e:
            if e.code == "STALE_DRAFT":
                self.documents.consume_changes()
                return "superseded", {"error_code": e.code}
            raise

    def ingest_sec(self, payload):
        return self._run_sec(
            lambda provider: self._ingest_sec_document(payload, provider), "import", trigger=payload.get("trigger", "manual")
        )

    def sync_sec(self, job_id=None, *, trigger="manual"):
        from bond_agent.ingestion.scheduling import sec_targets

        with Session(self.engine) as s:
            targets = sec_targets(s, self.settings.data_mode)
        from bond_agent.automation.service import enabled_targets

        with Session(self.engine) as session:
            have_targets = enabled_targets(session, self.settings.data_mode)
        if not targets and not have_targets:
            raise AppError(
                "SOURCE_MAPPING_REQUIRED", "尚無已確認的 SEC 債券文件對照。", 409
            )

        def refresh(provider):
            discovered = (
                self.automation.discover(provider, job_id=job_id)
                if have_targets
                else {"targets": 0, "collected": 0}
            )
            results = [
                self._ingest_sec_document(target, provider) for target in targets
            ]
            return {
                "checked": len(results),
                "indexed": sum(bool(r.get("indexed")) for r in results),
                "discovery": discovered,
            }

        return self._run_sec(refresh, "refresh", trigger=trigger)

    def _run_sec(self, operation, event, *, trigger="manual"):
        from bond_agent.ingestion.sec import SecEdgarProvider

        with Session(self.engine) as s:
            config = s.scalar(
                select(SourceConfig).where(
                    SourceConfig.dataset == self.settings.data_mode,
                    SourceConfig.source_id == "sec",
                )
            )
            values = {**config.config, "enabled": config.enabled} if config else {}
        provider = SecEdgarProvider(values)
        if self.settings.data_mode != "live":
            raise AppError("LIVE_ONLY", "SEC 真實文件只可接入 live 資料集。", 409)
        self.source_scheduler.admit("sec", trigger=trigger)
        with Session(self.engine, expire_on_commit=False) as s, s.begin():
            s.get(SourceConfig, config.id).last_attempt_at = utcnow()
            run = SourceRun(
                dataset="live",
                source_id="sec",
                event=event,
                status="running",
                index_status="pending",
            )
            s.add(run)
        try:
            result = operation(provider)
        except Exception as error:
            code = error.code if isinstance(error, AppError) else "SYNC_FAILED"
            with Session(self.engine) as s, s.begin():
                s.get(SourceConfig, config.id).last_error = code
                record = s.get(SourceRun, run.id)
                record.status, record.details = "failed", {"error_code": code}
            raise
        with Session(self.engine) as s, s.begin():
            c = s.get(SourceConfig, config.id)
            c.last_success_at, c.last_error = utcnow(), None
            record = s.get(SourceRun, run.id)
            record.status, record.index_status, record.details = (
                "succeeded",
                "ready",
                result,
            )
        return result

    def _ingest_sec_document(self, payload, provider):
        bond = self.master.get(payload["bond_id"])
        data, meta = provider.fetch_url(payload["url"])
        if not data:
            return {"not_modified": True}
        doc = self.rag.register(
            bond["id"],
            data,
            meta["content_type"],
            payload.get("title", "SEC filing"),
            "en",
            meta["url"],
            _source_identity=payload.get("source_identity"),
        )
        policy = self.rag.policy(bond["id"], doc.source_key)
        if policy["state"] != "active":
            return {
                "document_id": str(doc.id),
                "indexed": False,
                "status": "managed_source_skipped",
                "management_state": policy["state"],
                "next_step": "請管理者明確恢復或修正替代對照；一般同步不解除人工決定。",
            }
        if doc.lifecycle != "active":
            raise AppError(
                doc.parse_error.get("code", "SOURCE_QUARANTINED"),
                "來源未通過預檢，原檔與錯誤已保存，請管理者處理。",
                422,
                {"document_id": str(doc.id)},
            )
        self.rag.build(bond["id"])
        self.documents.consume_changes()
        return {"document_id": str(doc.id), "indexed": True}
