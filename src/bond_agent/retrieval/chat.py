"""Cancellable SSE with completed-turn persistence and per-account history."""

import asyncio
import threading
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from anyio import CancelScope
from fastapi import Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from bond_agent.auth import actor_for
from bond_agent.contracts import (
    CatalogFilters,
    ChatRequest,
    QueryRequest,
    canonical,
    digest,
    utcnow,
)
from bond_agent.errors import AppError
from bond_agent.generation.public_products import (
    PublicProducts,
    public_surface,
    unavailable_result,
)
from bond_agent.ingestion.storage import RawStore
from bond_agent.models import ChatTurn, Conversation, RawFile, SourceDocument
from bond_agent.retrieval.grounding import is_verified_result
from bond_agent.retrieval.query import QueryService


class QueryPermits:
    """One process, shared by both endpoints; check and reserve without an await."""

    def __init__(self, max_concurrency=8):
        if max_concurrency < 1:
            raise ValueError("query concurrency must be positive")
        self.max_concurrency = max_concurrency
        self.active = set()
        self.lock = threading.Lock()

    def acquire(self, actor_id):
        with self.lock:
            if actor_id in self.active or len(self.active) >= self.max_concurrency:
                raise AppError("BUSY", "目前正在處理其他問題，請稍後重試。", 429)
            self.active.add(actor_id)

    def release(self, actor_id):
        with self.lock:
            self.active.discard(actor_id)


async def blocking(function, *args):
    # A cancelled request cannot release capacity while its sync model/DB call
    # is still running, nor leave a late-created streaming turn behind.
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            try:
                await task
            except Exception:  # noqa: BLE001 - caller is cancelled; do not expose inputs
                __import__("logging").getLogger(__name__).debug(
                    "cancelled_query_call_finished_with_error"
                )
        raise


class LeasedStream(StreamingResponse):
    def __init__(self, *args, cleanup, **kwargs):
        super().__init__(*args, **kwargs)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await self.cleanup()


class ChatHistory:
    def __init__(self, engine, *, public_products=None, result_validator=None):
        self.engine = engine
        self.products = public_products
        self.result_validator = result_validator

    @staticmethod
    def _owned(session, cid, actor, *, lock=False, active=False, allow_deleted=False):
        query = select(Conversation).where(
            Conversation.id == cid,
            Conversation.dataset == actor.dataset,
            Conversation.actor_id == actor.actor_id,
        )
        row = session.scalar(query.with_for_update() if lock else query)
        if not row or (row.deleted_at and not allow_deleted):
            raise AppError("NOT_FOUND", "找不到此對話。", 404)
        if active and row.archived_at:
            raise AppError(
                "CONVERSATION_ARCHIVED", "這筆對話已封存，請先還原再繼續提問。", 409
            )
        return row

    @staticmethod
    def _state(row):
        return {
            "id": str(row.id),
            "archived": row.archived_at is not None,
            "archived_at": row.archived_at,
            "deleted": row.deleted_at is not None,
            "deleted_at": row.deleted_at,
        }

    def archive(self, cid, actor, archived):
        with Session(self.engine) as session, session.begin():
            row = self._owned(session, cid, actor, lock=True)
            if archived and not row.archived_at:
                row.archived_at = utcnow()
            elif not archived:
                row.archived_at = None
            if archived:
                self._cancel_streams(session, row.id)
            return self._state(row)

    def delete(self, cid, actor):
        with Session(self.engine) as session, session.begin():
            row = self._owned(session, cid, actor, lock=True, allow_deleted=True)
            if not row.deleted_at:
                row.deleted_at = utcnow()
            self._cancel_streams(session, row.id)
            return self._state(row)

    @staticmethod
    def _cancel_streams(session, cid):
        session.execute(
            update(ChatTurn)
            .where(ChatTurn.conversation_id == cid, ChatTurn.status == "streaming")
            .values(status="cancelled", updated_at=utcnow())
        )

    def begin(self, body, actor):
        payload = body.model_dump(mode="json")
        # Default behavior is the pre-existing contract, so its request identity
        # must remain replayable after this additive option is introduced.
        if payload["use_conversation_subject"]:
            payload.pop("use_conversation_subject")
        for key, default in (("intent", "auto"), ("catalog_filters", None), ("fields", [])):
            if payload.get(key) == default:
                payload.pop(key, None)
        hashed = digest(payload)
        try:
            with Session(self.engine, expire_on_commit=False) as s, s.begin():
                old = s.scalar(
                    select(ChatTurn)
                    .where(
                        ChatTurn.dataset == actor.dataset,
                        ChatTurn.actor_id == actor.actor_id,
                        ChatTurn.request_id == body.request_id,
                    )
                )
                if old:
                    # Every writer locks conversation before turn: archive/delete
                    # and late stream completion must share the same ordering.
                    self._owned(s, old.conversation_id, actor, lock=True, active=True)
                    s.refresh(old, with_for_update=True)
                    if old.payload_hash != hashed:
                        raise AppError(
                            "IDEMPOTENCY_CONFLICT", "相同問題識別的內容不同。", 409
                        )
                    if old.status == "complete":
                        if not is_verified_result(old.result):
                            raise AppError(
                                "ANSWER_REVALIDATION_REQUIRED",
                                "這則舊回覆尚未通過新版來源驗證，請重新提問。",
                                409,
                            )
                        return old, True
                    if (
                        old.status == "streaming"
                        and old.updated_at > utcnow() - timedelta(minutes=3)
                    ):
                        raise AppError("STREAM_IN_PROGRESS", "此問題仍在處理中。", 409)
                    old.status = "streaming"
                    old.updated_at = utcnow()
                    return old, False
                if body.conversation_id:
                    c = self._owned(
                        s, body.conversation_id, actor, lock=True, active=True
                    )
                else:
                    c = Conversation(
                        dataset=actor.dataset,
                        actor_id=actor.actor_id,
                        title=body.message[:60],
                    )
                    s.add(c)
                    s.flush()
                turn = ChatTurn(
                    dataset=actor.dataset,
                    actor_id=actor.actor_id,
                    request_id=body.request_id,
                    conversation_id=c.id,
                    payload_hash=hashed,
                    question=body.message,
                )
                s.add(turn)
                s.flush()
                return turn, False
        except IntegrityError as e:
            raise AppError(
                "STREAM_IN_PROGRESS", "此問題已由另一個請求處理。", 409
            ) from e

    def finish(self, turn, result):
        with Session(self.engine) as s, s.begin():
            from bond_agent.contracts import ActorContext

            self._owned(
                s,
                turn.conversation_id,
                ActorContext(actor_id=turn.actor_id, dataset=turn.dataset, role="viewer"),
                lock=True,
                active=True,
            )
            s.execute(
                update(ChatTurn)
                .where(ChatTurn.id == turn.id, ChatTurn.status == "streaming")
                .values(status="complete", result=result, updated_at=utcnow())
            )

    def cancel(self, turn):
        with Session(self.engine) as s, s.begin():
            s.execute(
                update(ChatTurn)
                .where(ChatTurn.id == turn.id, ChatTurn.status == "streaming")
                .values(status="cancelled", updated_at=utcnow())
            )

    def list(self, actor, archived=False):
        with Session(self.engine) as s:
            return [
                {
                    "id": str(c.id),
                    "title": c.title,
                    "created_at": c.created_at,
                    "archived": c.archived_at is not None,
                    "archived_at": c.archived_at,
                }
                for c in s.scalars(
                    select(Conversation)
                    .where(
                        Conversation.dataset == actor.dataset,
                        Conversation.actor_id == actor.actor_id,
                        Conversation.deleted_at.is_(None),
                        Conversation.archived_at.is_not(None)
                        if archived
                        else Conversation.archived_at.is_(None),
                        select(ChatTurn.id)
                        .where(
                            ChatTurn.conversation_id == Conversation.id,
                            ChatTurn.status == "complete",
                        )
                        .exists(),
                    )
                    .order_by(Conversation.created_at.desc())
                    .limit(100)
                )
            ]

    def context(self, cid, actor):
        """Use the owned subject/topic, never an old answer as financial evidence."""
        with Session(self.engine) as s:
            self._owned(s, cid, actor, active=True)
            turns = s.scalars(
                select(ChatTurn)
                .where(
                    ChatTurn.conversation_id == cid,
                    ChatTurn.dataset == actor.dataset,
                    ChatTurn.actor_id == actor.actor_id,
                    ChatTurn.status == "complete",
                )
                .order_by(ChatTurn.created_at.desc())
                .limit(10)
            )
            for turn in turns:
                result = turn.result
                intent = result.get("intent")
                if intent == "discover" and result.get("catalog_guard"):
                    return {
                        "intent": "discover",
                        "catalog_filters": result.get("catalog_filters", {}),
                        "resolved_question": "探索資料庫收錄的債券",
                    }
                if (
                    result.get("bond_id")
                    and result.get("status") == "ready"
                    and intent in {"fact", "clause", "overview"}
                    and is_verified_result(result)
                ):
                    return {
                        "bond_id": result["bond_id"],
                        "intent": intent,
                        "requested_fields": result.get("requested_fields", []),
                        "resolved_question": result.get(
                            "resolved_question", turn.question
                        ),
                    }
        return {}

    def detail(self, cid, actor):
        with Session(self.engine) as s:
            c = self._owned(s, cid, actor)
            turns = list(
                s.scalars(
                    select(ChatTurn)
                    .where(
                        ChatTurn.conversation_id == c.id, ChatTurn.status == "complete"
                    )
                    .order_by(ChatTurn.created_at)
                )
            )
            messages = []
            for t in turns:
                verified = is_verified_result(t.result)
                if t.result.get("intent") in {"document", "discover"} and t.result.get("status") in {"ready", "needs_selection"}:
                    try:
                        if self.result_validator is None:
                            raise AppError("ANSWER_REVALIDATION_REQUIRED", "文件連結需重新核對。", 409)
                        self.result_validator(t.result)
                    except AppError:
                        verified = False
                result = (
                    t.result
                    if verified
                    else {
                        "intent": t.result.get("intent"),
                        "bond_id": t.result.get("bond_id"),
                        "status": "verification_required",
                        "answer": "這則舊回覆尚未通過新版來源驗證，請重新提問。",
                        "citations": [],
                        "incomplete": True,
                        "error": "舊回覆未經新版來源驗證，不作為完成答案或後續問題依據。",
                    }
                )
                if self.products:
                    if result.get("intent") == "discover":
                        ids = {str(identifier) for identifier in self.products.bond_ids()}
                        candidates = result.get("candidates", [])
                        if any(item.get("id") not in ids for item in candidates):
                            result = {"intent": "discover", "status": "needs_selection", "answer": "這份歷史產品清單已更新，請重新查詢可用產品。", "candidates": [], "citations": []}
                    elif result.get("bond_id") or result.get("document_id"):
                        try:
                            self.products.require(result.get("bond_id"), document_id=result.get("document_id"))
                        except AppError:
                            result = unavailable_result(result.get("bond_id"))
                messages.extend(
                    [
                        {"role": "user", "content": t.question},
                        {
                            "role": "assistant",
                            "content": result.get("answer", ""),
                            **result,
                        },
                    ]
                )
            return {
                "id": str(c.id),
                "title": c.title,
                "messages": messages,
                "archived": c.archived_at is not None,
                "archived_at": c.archived_at,
            }


class ArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    archived: StrictBool


def install_chat(app):
    q = QueryService(app.state.engine, app.state.settings)
    public_q = QueryService(app.state.engine, app.state.settings, public_only=True)
    history = ChatHistory(app.state.engine, result_validator=q.revalidate)
    public_history = ChatHistory(app.state.engine, public_products=PublicProducts(app.state.engine, app.state.settings), result_validator=public_q.revalidate)
    app.state.query = q
    app.state.public_query = public_q
    permits = QueryPermits(max_concurrency=app.state.settings.query_max_concurrency)
    app.state.query_permits = permits

    @app.get("/api/bond-catalog")
    def bond_catalog(
        request: Request,
        issuer: str = Query(default="", max_length=120),
        currency: Literal["USD", "EUR", "TWD", "GBP", "CAD", "JPY"] | None = None,
        maturity_from: date | None = None,
        maturity_to: date | None = None,
        coupon_min: Decimal | None = None,
        coupon_max: Decimal | None = None,
        page: int = Query(default=1, ge=1, le=5000),
    ):
        actor_for(request)
        try:
            filters = CatalogFilters(
                issuer=issuer,
                currency=currency,
                maturity_from=maturity_from,
                maturity_to=maturity_to,
                coupon_min=coupon_min,
                coupon_max=coupon_max,
            )
        except ValidationError as error:
            raise AppError(
                "INVALID_FILTERS", "請確認篩選條件、到期日與票息範圍。", 422
            ) from error
        return (public_q if public_surface(request) else q).catalog.result(filters, page=page, limit=20)

    @app.get("/api/conversations")
    def conversations(request: Request, archived: bool = False):
        return history.list(actor_for(request), archived=archived)

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: UUID, request: Request):
        return (public_history if public_surface(request) else history).detail(conversation_id, actor_for(request))

    @app.put("/api/conversations/{conversation_id}/archive")
    def archive_conversation(conversation_id: UUID, body: ArchiveRequest, request: Request):
        return history.archive(conversation_id, actor_for(request), body.archived)

    @app.delete("/api/conversations/{conversation_id}")
    def delete_conversation(conversation_id: UUID, request: Request):
        return history.delete(conversation_id, actor_for(request))

    @app.get("/api/sources/{chunk_id}")
    def source(chunk_id: UUID, request: Request):
        actor_for(request)
        return q.rag.source(chunk_id)

    @app.get("/api/source-documents/{document_id}")
    def full_source(document_id: UUID, request: Request):
        actor = actor_for(request)
        with Session(app.state.engine) as s:
            doc = s.scalar(
                select(SourceDocument).where(
                    SourceDocument.id == document_id,
                    SourceDocument.dataset == actor.dataset,
                )
            )
            if not doc:
                raise AppError("NOT_FOUND", "找不到來源文件。", 404)
            raw = s.get(RawFile, doc.raw_record_id)
        from bond_agent.rag.parsers import parse_document

        data = RawStore(app.state.engine, app.state.settings.resolved_data_dir).read(
            raw
        )
        return {
            "title": doc.title,
            "content_hash": doc.content_hash,
            "pages": parse_document(data, raw.media_type),
        }

    @app.get("/api/fact-sources/{bond_id}")
    def legacy_fact_source(bond_id: UUID, request: Request):
        actor_for(request)
        q.master.get(bond_id)
        raise AppError(
            "FACT_VERSION_UNCONFIRMED",
            "舊引用未固定來源版本，無法確認當時證據；請重新查詢目前資料。",
            409,
        )

    @app.get("/api/fact-sources/{bond_id}/snapshots/{snapshot_id}")
    def fact_source(
        bond_id: UUID,
        snapshot_id: UUID,
        request: Request,
        group: Literal["terms", "issue_rating", "issuer_rating", "market"],
    ):
        from bond_agent.master_data.evidence import source

        actor_for(request)
        with Session(app.state.engine) as session:
            return source(session, app.state.settings, bond_id, snapshot_id, group)

    @app.get("/api/fact-sources/{bond_id}/snapshots/{snapshot_id}/original")
    def fact_original(
        bond_id: UUID,
        snapshot_id: UUID,
        request: Request,
        group: Literal["terms", "issue_rating", "issuer_rating", "market"],
    ):
        from bond_agent.master_data.evidence import source

        actor_for(request)
        with Session(app.state.engine) as session:
            pinned = source(session, app.state.settings, bond_id, snapshot_id, group)
            raw = session.get(RawFile, UUID(pinned["raw_record_id"]))
            if raw.evidence_kind not in {"original_record", "record_projection"}:
                raise AppError(
                    "ORIGINAL_INPUT_REQUIRED",
                    "舊紀錄未保存真正原始輸入，請管理者重新匯入。",
                    409,
                )
            if raw.input_raw_record_id:
                raw = session.get(RawFile, raw.input_raw_record_id)
            if not raw or raw.dataset != app.state.settings.data_mode:
                raise AppError("NOT_FOUND", "找不到原始匯入檔。", 404)
            data = RawStore(
                app.state.engine, app.state.settings.resolved_data_dir
            ).read(raw)
            return Response(
                data,
                media_type="application/octet-stream",
                headers={
                    "Content-Disposition": 'attachment; filename="'
                    + str(snapshot_id)
                    + '.json"',
                    "X-Content-SHA256": raw.sha256,
                },
            )

    @app.post("/api/query")
    async def query(body: QueryRequest, request: Request):
        actor = actor_for(request)
        query_service = public_q if public_surface(request) else q
        permits.acquire(actor.actor_id)
        try:
            result = await blocking(query_service.prepare, body, actor)
            if result.get("use_model"):
                answer = ""
                async for part in query_service.deltas(result):
                    answer += part
            else:
                answer = result.get("answer", "")
            return await blocking(query_service.finalize, result, answer)
        finally:
            permits.release(actor.actor_id)

    @app.post("/api/chat/stream")
    async def stream(body: ChatRequest, request: Request):
        actor = actor_for(request)
        query_service = public_q if public_surface(request) else q
        permits.acquire(actor.actor_id)
        created = []
        complete = False

        def begin():
            value = history.begin(body, actor)
            created.append(value[0])
            return value

        async def cleanup():
            try:
                if created and not complete:
                    await blocking(history.cancel, created[0])
            finally:
                permits.release(actor.actor_id)

        try:
            turn, replay = await blocking(begin)
        except BaseException:
            with CancelScope(shield=True):
                await cleanup()
            raise

        async def events():
            nonlocal complete

            def event(kind, payload):
                return (
                    "event: "
                    + kind
                    + "\ndata: "
                    + canonical({"event": kind, **payload})
                    + "\n\n"
                )

            try:
                if replay:
                    await blocking(query_service.revalidate, turn.result)
                    yield event(
                        "done",
                        {
                            **turn.result,
                            "conversation_id": str(turn.conversation_id),
                            "replayed": True,
                        },
                    )
                    complete = True
                    return
                yield event(
                    "status",
                    {
                        "stage": "理解問題並核對資料與來源",
                        "conversation_id": str(turn.conversation_id),
                    },
                )
                context = await blocking(history.context, turn.conversation_id, actor)
                result = await blocking(
                    query_service.prepare,
                    QueryRequest(
                        request_id=body.request_id,
                        bond_id=body.bond_id,
                        question=body.message,
                        use_conversation_subject=body.use_conversation_subject,
                        intent=body.intent,
                        catalog_filters=body.catalog_filters,
                        fields=body.fields,
                    ),
                    actor,
                    context,
                )
                yield event("sources", {"citations": result.get("citations", [])})
                answer = ""
                if result.get("use_model"):
                    yield event("status", {"stage": "生成回覆・完成前尚未驗證"})
                    async for part in query_service.deltas(result):
                        if await request.is_disconnected():
                            return
                        answer += part
                        yield event("delta", {"text": part})
                else:
                    answer = result.get("answer", "")
                    yield event("delta", {"text": answer})
                if result.get("use_model"):
                    yield event("status", {"stage": "核對敘述與原文・尚未完成"})
                final = await blocking(query_service.finalize, result, answer)
                final = {
                    **final,
                    "conversation_id": str(turn.conversation_id),
                    "request_id": str(body.request_id),
                }
                if await request.is_disconnected():
                    return
                await blocking(history.finish, turn, final)
                complete = True
                yield event("done", final)
            except AppError as e:
                yield event(
                    "error",
                    {"code": e.code, "message": e.message, "discard_answer": True},
                )
            except Exception:  # noqa: BLE001 - stream errors must not expose model/network input
                yield event(
                    "error",
                    {
                        "code": "STREAM_FAILED",
                        "message": "回覆中斷，請重新提問。",
                        "discard_answer": True,
                    },
                )

        return LeasedStream(
            events(),
            cleanup=cleanup,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )
