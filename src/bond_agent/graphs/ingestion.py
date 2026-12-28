"""Sequential ingestion graph; the cursor advances only after a complete batch."""

from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy import select
from sqlalchemy.orm import Session

from bond_agent.contracts import utcnow
from bond_agent.errors import AppError
from bond_agent.ingestion.config import ensure_sources
from bond_agent.ingestion.fixture import FixtureProvider
from bond_agent.models import SourceConfig, SourceRun


class SyncState(TypedDict, total=False):
    event: str
    records: list
    bonds: list
    complete: bool
    cursor: str
    count: int
    report: dict


def sync_demo(runtime, event):
    if runtime.settings.data_mode != "demo":
        raise AppError("DEMO_ONLY", "正式資料集不可重播示範事件。", 409)
    ensure_sources(runtime.engine, "demo")
    with Session(runtime.engine) as s, s.begin():
        row = s.scalar(
            select(SourceConfig).where(
                SourceConfig.dataset == "demo", SourceConfig.source_id == "fixture"
            )
        )
        row.last_attempt_at = utcnow()
    run = SourceRun(
        dataset="demo",
        source_id="fixture",
        event=event,
        status="running",
        index_status="pending",
        details={},
    )
    with Session(runtime.engine, expire_on_commit=False) as s, s.begin():
        s.add(run)

    def fetch(state):
        provider = FixtureProvider()
        batch = (
            provider.recheck(runtime.engine, runtime.settings)
            if state["event"] == "recheck"
            else provider.fetch_changes(state["event"])
        )
        return {
            "records": batch.records,
            "complete": batch.complete,
            "cursor": batch.next_cursor,
        }

    def normalize(state):
        return {"bonds": [runtime.master.apply(r)["id"] for r in state["records"]]}

    def invalidate(state):
        runtime.documents.consume_changes()
        return {}

    def index(state):
        from bond_agent.contracts import digest
        from bond_agent.freshness import CORE_GROUPS, fresh_checks, source_check
        from bond_agent.models import SourceDocument

        unique = {
            bid: r for r, bid in zip(state["records"], state["bonds"], strict=True)
        }
        checked, missing = {}, {}
        for bid, r in unique.items():
            key = digest(["title", r["bond_code"] + " Synthetic final terms"])
            with Session(runtime.engine) as session:
                exists = session.scalar(
                    select(SourceDocument.id)
                    .where(
                        SourceDocument.bond_id == bid, SourceDocument.source_key == key
                    )
                    .limit(1)
                )
            if (
                state["event"] == "recheck"
                or r.get("event_type", "seed") == "document"
                or not exists
            ):
                runtime.rag.register(
                    bid,
                    r["source_text"].encode(),
                    "text/plain",
                    r["bond_code"] + " Synthetic final terms",
                    r["source_language"],
                )
            runtime.rag.build(bid)
            bond = runtime.master.get(bid)
            checks = dict(bond["checked_at_by_group"])
            with Session(runtime.engine) as session:
                checks["sources"] = source_check(
                    session, __import__("uuid").UUID(bid), "demo"
                )
            groups = [*CORE_GROUPS, "market", "sources"]
            checked[bid] = [
                g
                for g in groups
                if fresh_checks(checks, [g], runtime.settings.source_freshness_seconds)
            ]
            remaining = [g for g in groups if g not in checked[bid]]
            if remaining:
                missing[bid] = remaining
        runtime.documents.consume_changes()
        report = {
            "count": len(unique),
            "event": state["event"],
            "checked_by_bond": checked,
            "missing_by_bond": missing,
            "status": "partial" if missing else "complete",
            "next_step": "請管理者補齊仍缺群組後重新查詢。"
            if missing
            else "資料已核對，可重新查詢；文件仍需產稿與人工覆核。",
        }
        return {"count": len(unique), "report": report}

    graph = StateGraph(SyncState)
    for name, fn in [
        ("fetch_source", fetch),
        ("commit_facts_and_events", normalize),
        ("invalidate_documents", invalidate),
        ("index_documents", index),
    ]:
        graph.add_node(name, fn)
    graph.add_edge(START, "fetch_source")
    graph.add_edge("fetch_source", "commit_facts_and_events")
    graph.add_edge("commit_facts_and_events", "invalidate_documents")
    graph.add_edge("invalidate_documents", "index_documents")
    graph.add_edge("index_documents", END)
    try:
        result = graph.compile().invoke({"event": event})
        if not result["complete"]:
            raise AppError(
                "SOURCE_INCOMPLETE", "資料批次尚未完整，未更新 cursor。", 503
            )
        with Session(runtime.engine) as s, s.begin():
            row = s.scalar(
                select(SourceConfig).where(
                    SourceConfig.dataset == "demo", SourceConfig.source_id == "fixture"
                )
            )
            row.cursor = result["cursor"]
            row.last_success_at = utcnow()
            row.last_error = None
            record = s.get(SourceRun, run.id)
            record.status = "succeeded"
            record.index_status = "ready"
            record.details = result["report"]
        return result["report"]
    except Exception as e:
        with Session(runtime.engine) as s, s.begin():
            row = s.scalar(
                select(SourceConfig).where(
                    SourceConfig.dataset == "demo", SourceConfig.source_id == "fixture"
                )
            )
            row.last_error = e.code if isinstance(e, AppError) else "SYNC_FAILED"
            record = s.get(SourceRun, run.id)
            record.status = "failed"
            record.details = {"error_code": row.last_error}
        raise
