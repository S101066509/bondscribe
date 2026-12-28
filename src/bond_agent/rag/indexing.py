import json
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.generation.completeness import product_completeness
from bond_agent.ingestion.storage import RawStore
from bond_agent.models import (
    AuditEvent,
    AutomationCase,
    Bond,
    ChangeOutbox,
    Chunk,
    CompanyTarget,
    IndexManifest,
    Issuer,
    RawFile,
    SourceDocument,
    SourceOperation,
    SourcePolicy,
)
from bond_agent.rag.embeddings import E5Embeddings
from bond_agent.rag.limits import (
    MAX_CHUNKS,
    MAX_CITATION_JSON_BYTES,
    MAX_CITATIONS,
    MAX_CONTEXT_CHARS,
    MAX_PRODUCT_CITATION_JSON_BYTES,
    PACKED_CHUNKING_VERSION,
    excerpt,
    require_budget,
)
from bond_agent.rag.parsers import parse_document
from bond_agent.rag.policy import (
    ensure_policy_generation,
    expected_index_version,
    expected_versions,
    index_is_current,
    require_current_index,
    source_documents,
    version_entry,
)
from bond_agent.rag.sec_equivalence import POLICY as SEC_EQUIVALENCE_POLICY
from bond_agent.rag.sec_equivalence import equivalent_sec_html, official_sec_url

TERM_MAP = {
    "提前": "redemption",
    "贖回": "redemption",
    "順位": "senior unsecured",
    "擔保": "guarantee collateral",
    "風險": "risk",
    "評等原因": "credit rationale",
    "評等理由": "credit rationale",
    "稅": "tax",
    "利率": "interest",
    "法律": "governing law",
}


class RagIndex:
    def __init__(self, engine, settings):
        self.engine, self.settings, self.dataset = engine, settings, settings.data_mode
        self.embeddings = E5Embeddings(settings)
        self.store = RawStore(engine, settings.resolved_data_dir)

    def register(
        self,
        bond_id,
        data,
        media_type,
        title,
        language,
        source_url=None,
        *,
        source_key=None,
        required=None,
        _source_identity=None,
        origin=None,
        _financial_pending=None,
    ):
        identity = _source_identity or (
            digest(["key", source_key])
            if source_key
            else digest(["url", source_url])
            if source_url
            else digest(["title", title])
        )
        raw = self.store.save(
            self.dataset,
            origin or ("fixture" if self.dataset == "demo" else "sec"),
            str(bond_id),
            data,
            media_type,
        )
        error = {}
        chunking_policy = None
        try:
            pages = parse_document(data, media_type)
            chunking_policy = self.embeddings.plan(pages)["chunking_policy"]
        except AppError as failure:
            error = {"code": failure.code, "details": failure.details or {}}
        with Session(self.engine, expire_on_commit=False) as s, s.begin():
            bond = s.scalar(
                select(Bond)
                .where(Bond.id == UUID(str(bond_id)), Bond.dataset == self.dataset)
                .with_for_update()
            )
            if not bond:
                raise AppError("NOT_FOUND", "找不到債券。", 404)
            old = s.scalar(
                select(SourceDocument)
                .where(
                    SourceDocument.bond_id == bond.id,
                    SourceDocument.dataset == self.dataset,
                    SourceDocument.source_key == identity,
                )
                .order_by(SourceDocument.revision.desc())
                .limit(1)
            )
            if _source_identity and old is None:
                raise AppError(
                    "INVALID_SOURCE_IDENTITY", "來源對照不存在，請管理者確認。", 409
                )
            policy = self._policy(s, bond.id, identity, create=True)
            # Preserve an explicit trusted packed policy on future checks and
            # revisions. New complete automatic products also start packed;
            # existing same-byte legacy rows use the audited normal upgrade.
            issuer = s.get(Issuer, bond.issuer_id)
            new_revision = old is None or old.content_hash != raw.sha256
            prefer_packed = (
                old is not None and old.chunking_policy == PACKED_CHUNKING_VERSION
            ) or (
                new_revision
                and policy.state == "active"
                and self.settings.document_publication_mode == "automatic"
                and product_completeness(bond.facts, issuer.name if issuer else "")["complete"]
            )
            if not error and prefer_packed:
                try:
                    self.embeddings.split(pages, chunking_policy=PACKED_CHUNKING_VERSION)
                    chunking_policy = PACKED_CHUNKING_VERSION
                except AppError as failure:
                    error = {"code": failure.code, "details": failure.details or {}}
            if old and old.content_hash == raw.sha256:
                if (
                    not error
                    and old.lifecycle == "active"
                    and old.chunking_policy != chunking_policy
                ):
                    # A normal source check cannot silently change a profile and
                    # pretend its already committed index still matches.
                    error = {
                        "code": "SOURCE_CHUNKING_POLICY_CHANGED",
                        "details": {"requires_new_generation": True},
                    }
                if error and old.lifecycle == "active":
                    old.lifecycle = "quarantined"
                    old.parse_error = error
                    old.checked_at = None
                    bond.required_index_generation += 1
                elif old.lifecycle == "active":
                    old.checked_at = utcnow()
                return old
            if (
                origin == "sec"
                and old
                and old.lifecycle == policy.state == "active"
                and not error
                and not old.parse_error
                and old.source_url == source_url
                and old.title == title
                and old.language == language
                and official_sec_url(source_url)
                and "html" in media_type
            ):
                original = s.get(RawFile, old.raw_record_id)
                if (
                    original
                    and original.dataset == raw.dataset == self.dataset
                    and original.source == raw.source == "sec"
                    and original.sha256 == old.content_hash
                    and original.media_type == media_type
                ):
                    try:
                        original_data = self.store.read(original)
                        original_pages = parse_document(original_data, media_type)
                    except (AppError, OSError):
                        original_pages = None
                    if original_pages and equivalent_sec_html(
                        original_data, data, original_pages, pages
                    ):
                        marker = {
                            "policy": SEC_EQUIVALENCE_POLICY,
                            "source_document_id": str(old.id),
                            "dataset": self.dataset,
                            "bond_id": str(bond.id),
                            "source_key": identity,
                            "old_raw_record_id": str(original.id),
                            "old_content_hash": old.content_hash,
                            "observed_raw_record_id": str(raw.id),
                            "observed_raw_sha256": raw.sha256,
                        }
                        old.checked_at = utcnow()
                        old.checked_equivalence = marker
                        s.add(
                            AuditEvent(
                                dataset=self.dataset,
                                actor_id="system-sec-sync",
                                action="source_equivalence_checked",
                                subject=str(old.id),
                                detail=marker,
                            )
                        )
                        return old
            if not error and policy.state == "active":
                try:
                    self._preflight_aggregate(
                        s, bond.id, identity, pages, chunking_policy=chunking_policy
                    )
                except AppError as failure:
                    error = {"code": failure.code, "details": failure.details}
            revision = old.revision + 1 if old else 1
            if (
                not error
                and _financial_pending
                and old
                and old.required
                and policy.state == "active"
            ):
                error = {
                    "code": "SOURCE_APPLICABILITY_PENDING",
                    "details": dict(_financial_pending),
                }
            doc = SourceDocument(
                dataset=self.dataset,
                bond_id=bond.id,
                raw_record_id=raw.id,
                checked_at=None if error or policy.state != "active" else utcnow(),
                required=old.required
                if old
                else (
                    required
                    if required is not None
                    else not bool(
                        s.scalar(
                            select(SourceDocument.id)
                            .where(SourceDocument.bond_id == bond.id)
                            .limit(1)
                        )
                    )
                ),
                lifecycle=policy.state
                if policy.state != "active"
                else "quarantined"
                if error
                else "active",
                replacement_id=policy.replacement_id
                if policy.state == "replaced"
                else None,
                parse_error=error,
                chunking_policy=chunking_policy,
                content_hash=raw.sha256,
                source_key=identity,
                supersedes_id=old.id if old else None,
                revision=revision,
                title=title,
                language=language,
                source_url=source_url,
            )
            s.add(doc)
            s.flush()
            if policy.state == "active" and (
                doc.lifecycle == "active"
                or doc.required
                or (old and old.lifecycle == "active")
            ):
                bond.required_index_generation += 1
            if policy.state == "active":
                s.add(
                    ChangeOutbox(
                        dataset=self.dataset,
                        bond_id=bond.id,
                        event_type="document",
                        event_key=digest([str(doc.id), "registered"]),
                        payload={"document_id": str(doc.id)},
                    )
                )
            return doc

    def _policy(self, session, bond_id, key, create=False):
        policy = session.scalar(
            select(SourcePolicy).where(
                SourcePolicy.dataset == self.dataset,
                SourcePolicy.bond_id == bond_id,
                SourcePolicy.source_key == key,
            )
        )
        if policy is None and create:
            policy = SourcePolicy(
                dataset=self.dataset,
                bond_id=bond_id,
                source_key=key,
                state="active",
                revision=0,
                reason="",
            )
            session.add(policy)
            session.flush()
        return policy

    def require_financial_source(
        self,
        bond_id,
        document_id,
        expected_hash,
        case_id,
        observed_raw_id,
        fields,
        *,
        proofs=None,
    ):
        """Persist a checked current financial dependency; never restore source policy."""
        allowed = {"payment_frequency", "day_count", "seniority", "callable"}
        fields = sorted(set(fields))
        if not fields or not set(fields) <= allowed:
            raise AppError("SOURCE_FIELD_EVIDENCE_INVALID", "來源依賴欄位不合法。", 409)
        with Session(self.engine) as session, session.begin():
            bond = session.scalar(
                select(Bond)
                .where(
                    Bond.id == UUID(str(bond_id)),
                    Bond.dataset == self.dataset,
                )
                .with_for_update()
            )
            doc = session.scalar(
                select(SourceDocument)
                .where(
                    SourceDocument.id == UUID(str(document_id)),
                    SourceDocument.dataset == self.dataset,
                    SourceDocument.bond_id == UUID(str(bond_id)),
                )
                .with_for_update()
            )
            case = session.get(AutomationCase, UUID(str(case_id)))
            observed = session.get(RawFile, UUID(str(observed_raw_id)))
            if (
                not bond
                or not doc
                or not case
                or not observed
                or case.dataset != self.dataset
                or observed.dataset != self.dataset
                or observed.source != "sec"
                or case.raw_record_id != observed.id
                or case.status == "excluded"
                or case.url != doc.source_url
            ):
                raise AppError(
                    "SOURCE_POLICY_REQUIRED", "來源收件或授權對照已變更。", 409
                )
            pending = (
                doc.lifecycle == "quarantined"
                and doc.parse_error.get("code") == "SOURCE_APPLICABILITY_PENDING"
                and doc.parse_error.get("details")
                == {
                    "source_case_id": str(case.id),
                    "observed_raw_record_id": str(observed.id),
                }
                and observed.sha256 == doc.content_hash
            )
            target = (
                session.get(CompanyTarget, case.target_id) if case.target_id else None
            )
            issuer = session.get(Issuer, bond.issuer_id)
            latest = session.scalar(
                select(SourceDocument.id)
                .where(
                    SourceDocument.dataset == self.dataset,
                    SourceDocument.bond_id == bond.id,
                    SourceDocument.source_key == doc.source_key,
                )
                .order_by(SourceDocument.revision.desc())
                .limit(1)
            )
            policy = self._policy(session, bond.id, doc.source_key, create=True)
            if (
                not target
                or target.dataset != self.dataset
                or not target.enabled
                or target.excluded
                or not issuer
                or issuer.dataset != self.dataset
                or issuer.code != "SEC-CIK-" + target.cik
                or latest != doc.id
                or doc.content_hash != expected_hash
                or not (doc.lifecycle == "active" and not doc.parse_error or pending)
                or policy.state != "active"
            ):
                raise AppError(
                    "SOURCE_POLICY_REQUIRED",
                    "必要金融來源目前不可用，未解除政策。",
                    409,
                )
            if pending:
                from bond_agent.automation.extraction import supplement_fields

                original = session.get(RawFile, doc.raw_record_id)
                if not original or original.dataset != self.dataset:
                    raise AppError(
                        "SOURCE_FIELD_EVIDENCE_INVALID", "原文證據不符。", 409
                    )
                observation = supplement_fields(
                    bond.facts,
                    self.store.read(original),
                    original.media_type,
                    issuer_name=issuer.name,
                )
                if not isinstance(proofs, dict) or any(
                    field not in observation["fields"]
                    or (
                        bond.facts.get(field) is not None
                        and observation["fields"][field] != bond.facts[field]
                    )
                    or not isinstance(proofs.get(field), dict)
                    or any(
                        proofs[field].get(key)
                        != observation["evidence"][field].get(key)
                        for key in ("quote", "anchor", "raw_sha256")
                    )
                    for field in fields
                ):
                    raise AppError(
                        "SOURCE_FIELD_EVIDENCE_INVALID",
                        "尚未通過同券適用性及逐欄原文證據驗證。",
                        409,
                    )
            promoted = not doc.required
            operation = digest(
                [
                    self.dataset,
                    "source_financial_dependency",
                    str(case.id),
                    str(observed.id),
                    str(doc.id),
                    expected_hash,
                    fields,
                ]
            )
            detail = {
                "policy": "supplement-financial-dependency-1",
                "source_case_id": str(case.id),
                "observed_raw_record_id": str(observed.id),
                "source_document_id": str(doc.id),
                "bond_id": str(bond.id),
                "source_key": doc.source_key,
                "content_hash": expected_hash,
                "fields": fields,
                "required_promoted": promoted,
                "recovered_pending": pending,
            }
            session.execute(
                insert(AuditEvent)
                .values(
                    id=UUID(operation[:32]),
                    dataset=self.dataset,
                    actor_id="system-sec-discovery",
                    action="source_financial_dependency",
                    subject=str(doc.id),
                    detail=detail,
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            if pending:
                doc.lifecycle = "active"
                doc.parse_error = {}
                doc.checked_at = utcnow()
            if promoted or pending:
                doc.required = True
                bond.required_index_generation += 1
                session.execute(
                    insert(ChangeOutbox)
                    .values(
                        dataset=self.dataset,
                        bond_id=bond.id,
                        event_type="document",
                        event_key=digest([operation, "required_dependency"]),
                        payload={"document_id": str(doc.id)},
                    )
                    .on_conflict_do_nothing(index_elements=["dataset", "event_key"])
                )
            return detail

    def policy(self, bond_id, key, session=None):
        if session is None:
            with Session(self.engine) as current:
                return self.policy(bond_id, key, current)
        value = self._policy(session, UUID(str(bond_id)), key)
        return {
            "state": value.state if value else "active",
            "revision": value.revision if value else 0,
            "reason": value.reason if value else "",
            "replacement_id": str(value.replacement_id)
            if value and value.replacement_id
            else None,
        }

    def _preflight_aggregate(
        self, session, bond_id, identity, pages, *, chunking_policy=None
    ):
        existing = list(
            session.scalars(
                select(SourceDocument).where(
                    SourceDocument.bond_id == bond_id,
                    SourceDocument.dataset == self.dataset,
                    SourceDocument.source_key != identity,
                )
            )
        )
        # A broken required revision remains a blocker, but may itself
        # be repaired by registering a corrected same-key version.
        candidates = {}
        for item in sorted(existing, key=lambda d: d.revision, reverse=True):
            candidates.setdefault(item.source_key, item)
        active = [d for d in candidates.values() if d.lifecycle == "active"]
        require_budget("active_sources", len(active) + 1, 32)
        total_chars = sum(len(p["text"]) for p in pages)
        total_chunks = len(
            self.embeddings.split(pages, chunking_policy=chunking_policy)
        )
        for item in active:
            item_raw = session.get(RawFile, item.raw_record_id)
            parsed = parse_document(self.store.read(item_raw), item_raw.media_type)
            total_chars += sum(len(p["text"]) for p in parsed)
            total_chunks += len(
                self.embeddings.split(parsed, chunking_policy=item.chunking_policy)
            )
            require_budget("index_parsed_characters", total_chars, 500_000)
            require_budget("index_chunks", total_chunks, MAX_CHUNKS)

    def list_sources(self, bond_id):
        with Session(self.engine) as session:
            if not session.scalar(
                select(Bond.id).where(
                    Bond.id == UUID(str(bond_id)), Bond.dataset == self.dataset
                )
            ):
                raise AppError("NOT_FOUND", "找不到債券。", 404)
            return [
                self.source_view(d, session)
                for d in session.scalars(
                    select(SourceDocument)
                    .where(
                        SourceDocument.bond_id == UUID(str(bond_id)),
                        SourceDocument.dataset == self.dataset,
                    )
                    .order_by(SourceDocument.created_at)
                )
            ]

    def source_view(self, doc, session=None):
        policy = self.policy(doc.bond_id, doc.source_key, session)
        return {
            "management_policy": policy,
            "quarantine_origin": "manual"
            if policy["state"] != "active"
            else "parser"
            if doc.parse_error
            else None,
            "id": str(doc.id),
            "bond_id": str(doc.bond_id),
            "source_key": doc.source_key,
            "revision": doc.revision,
            "required": doc.required,
            "lifecycle": doc.lifecycle,
            "parse_error": doc.parse_error,
            "chunking_policy": doc.chunking_policy,
            "raw_record_id": str(doc.raw_record_id),
            "content_hash": doc.content_hash,
            "supersedes_id": str(doc.supersedes_id) if doc.supersedes_id else None,
            "replacement_id": str(doc.replacement_id) if doc.replacement_id else None,
            "title": doc.title,
            "checked_at": doc.checked_at.isoformat() if doc.checked_at else None,
            "created_at": doc.created_at.isoformat(),
        }

    def _verify_pending_applicability(self, session, bond, doc, raw, data):
        """Administrative activation cannot replace the financial source proof."""
        if doc.parse_error.get("code") != "SOURCE_APPLICABILITY_PENDING":
            return None
        from bond_agent.automation.extraction import supplement_fields

        try:
            details = doc.parse_error["details"]
            case = session.get(AutomationCase, UUID(details["source_case_id"]))
            observed = session.get(RawFile, UUID(details["observed_raw_record_id"]))
            target = (
                session.get(CompanyTarget, case.target_id)
                if case and case.target_id
                else None
            )
            issuer = session.get(Issuer, bond.issuer_id)
            valid = bool(
                case
                and observed
                and target
                and issuer
                and raw
                and case.dataset
                == observed.dataset
                == target.dataset
                == issuer.dataset
                == raw.dataset
                == self.dataset
                and case.status != "excluded"
                and case.raw_record_id == observed.id
                and case.url == doc.source_url
                and observed.source == raw.source == "sec"
                and observed.sha256 == raw.sha256 == doc.content_hash
                and issuer.code == "SEC-CIK-" + target.cik
            )
            if not valid:
                raise ValueError("pending source binding")
            fields = {
                field
                for item in session.scalars(
                    select(AuditEvent.detail).where(
                        AuditEvent.dataset == self.dataset,
                        AuditEvent.action == "source_financial_dependency",
                        AuditEvent.detail["source_case_id"].astext == str(case.id),
                        AuditEvent.detail["bond_id"].astext == str(bond.id),
                        AuditEvent.detail["source_key"].astext == doc.source_key,
                    )
                )
                for field in item.get("fields", [])
            }
            allowed = {"payment_frequency", "day_count", "seniority", "callable"}
            observation = supplement_fields(
                bond.facts, data, raw.media_type, issuer_name=issuer.name
            )
            if (
                not fields
                or not fields <= allowed
                or any(
                    field not in observation["fields"]
                    or (
                        bond.facts.get(field) is not None
                        and observation["fields"][field] != bond.facts[field]
                    )
                    or observation["evidence"][field].get("raw_sha256")
                    != doc.content_hash
                    for field in fields
                )
            ):
                raise ValueError("unconfirmed applicability")
            return {
                "source_case_id": str(case.id),
                "fields": sorted(fields),
                "content_hash": doc.content_hash,
            }
        except (KeyError, ValueError, TypeError, AttributeError) as error:
            raise AppError(
                "SOURCE_APPLICABILITY_PENDING",
                "完整原文仍未證實同券必要條款，不能直接啟用；請由正常來源更新取得可驗證版本。",
                409,
            ) from error

    def change_source(self, document_id, body, actor):
        if actor.role != "admin" or actor.dataset != self.dataset:
            raise AppError("FORBIDDEN", "只有此資料集管理者可變更來源政策。", 403)
        payload = body.model_dump(mode="json")
        fingerprint = digest([str(document_id), payload])
        with Session(self.engine) as session, session.begin():
            # One process PoC; transaction lock also serializes idempotency across bonds.
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": self.dataset + str(body.request_id)},
            )
            previous = session.scalar(
                select(SourceOperation).where(
                    SourceOperation.dataset == self.dataset,
                    SourceOperation.request_id == body.request_id,
                )
            )
            if previous:
                if previous.payload_hash != fingerprint:
                    raise AppError(
                        "IDEMPOTENCY_CONFLICT", "同一操作識別碼包含不同內容。", 409
                    )
                return previous.result
            doc = session.get(SourceDocument, UUID(str(document_id)))
            if not doc or doc.dataset != self.dataset:
                raise AppError("NOT_FOUND", "找不到來源。", 404)
            bond = session.scalar(
                select(Bond).where(Bond.id == doc.bond_id).with_for_update()
            )
            session.refresh(doc)
            latest = session.scalar(
                select(SourceDocument.id)
                .where(
                    SourceDocument.bond_id == doc.bond_id,
                    SourceDocument.source_key == doc.source_key,
                )
                .order_by(SourceDocument.revision.desc())
                .limit(1)
            )
            if doc.id != latest:
                raise AppError(
                    "SOURCE_SUPERSEDED", "請對最新來源版本進行管理操作。", 409
                )
            before = doc.lifecycle
            before_chunking_policy = doc.chunking_policy
            policy = self._policy(session, bond.id, doc.source_key, create=True)
            previous_policy = (policy.state, policy.replacement_id)
            replacement = None
            applicability = None
            if body.action == "replace_with":
                replacement = (
                    session.get(SourceDocument, body.replacement_document_id)
                    if body.replacement_document_id
                    else None
                )
                if (
                    not replacement
                    or replacement.id == doc.id
                    or replacement.dataset != self.dataset
                    or replacement.bond_id != bond.id
                    or replacement.lifecycle != "active"
                    or session.scalar(
                        select(SourceDocument.id)
                        .where(
                            SourceDocument.bond_id == bond.id,
                            SourceDocument.source_key == replacement.source_key,
                        )
                        .order_by(SourceDocument.revision.desc())
                        .limit(1)
                    )
                    != replacement.id
                ):
                    raise AppError(
                        "INVALID_REPLACEMENT",
                        "替代來源須為同券目前有效且已通過預檢的獨立來源。",
                        422,
                    )
                doc.lifecycle = "replaced"
                doc.replacement_id = replacement.id
            elif body.action == "activate":
                raw = session.get(RawFile, doc.raw_record_id)
                data = self.store.read(raw)
                applicability = self._verify_pending_applicability(
                    session, bond, doc, raw, data
                )
                pages = parse_document(data, raw.media_type)
                planned = self.embeddings.plan(pages)
                self._preflight_aggregate(
                    session,
                    bond.id,
                    doc.source_key,
                    pages,
                    chunking_policy=planned["chunking_policy"],
                )
                doc.chunking_policy = planned["chunking_policy"]
                doc.parse_error = {}
                doc.lifecycle = "active"
                doc.checked_at = utcnow()
                doc.replacement_id = None
            else:
                if body.action == "withdraw" and doc.required:
                    raise AppError(
                        "REPLACEMENT_REQUIRED",
                        "必要來源須先修正同來源新版，或明確指定有效替代對照。",
                        409,
                    )
                doc.lifecycle = (
                    "withdrawn" if body.action == "withdraw" else "quarantined"
                )
                doc.replacement_id = None
            policy.state = doc.lifecycle
            policy.replacement_id = doc.replacement_id
            policy.reason = body.reason
            policy.actor_id = actor.actor_id
            policy.revision += 1
            policy.updated_at = utcnow()
            if (
                before_chunking_policy != doc.chunking_policy
                or before != doc.lifecycle
                or previous_policy
                != (
                    policy.state,
                    policy.replacement_id,
                )
            ):
                bond.required_index_generation += 1
            result = self.source_view(doc, session)
            session.add(
                SourceOperation(
                    dataset=self.dataset,
                    request_id=body.request_id,
                    payload_hash=fingerprint,
                    result=result,
                )
            )
            session.add(
                AuditEvent(
                    dataset=self.dataset,
                    actor_id=actor.actor_id,
                    action="source_" + body.action,
                    subject=str(doc.id),
                    detail={
                        "request_id": str(body.request_id),
                        "reason": body.reason,
                        "before": before,
                        "after": doc.lifecycle,
                        "before_chunking_policy": before_chunking_policy,
                        "after_chunking_policy": doc.chunking_policy,
                        "financial_applicability": applicability,
                        "replacement_id": str(replacement.id) if replacement else None,
                    },
                )
            )
            return result

    def status(self, bond_id):
        with Session(self.engine) as s:
            b = s.scalar(
                select(Bond).where(
                    Bond.id == UUID(str(bond_id)), Bond.dataset == self.dataset
                )
            )
            if not b:
                raise AppError("NOT_FOUND", "找不到債券。", 404)
            return {
                "required": b.required_index_generation,
                "ready": b.ready_index_generation,
            }

    def build(self, bond_id):
        with Session(self.engine, expire_on_commit=False) as s, s.begin():
            b = s.scalar(
                select(Bond)
                .where(Bond.id == UUID(str(bond_id)), Bond.dataset == self.dataset)
                .with_for_update()
            )
            if not b:
                raise AppError("NOT_FOUND", "找不到債券。", 404)
            documents = source_documents(s, b)
            if not documents:
                raise AppError("NEEDS_DATA", "尚無適用來源文件。", 409)
            if index_is_current(s, b, self.settings, documents=documents):
                return
            required = ensure_policy_generation(s, b, self.settings, documents)
            inputs = [
                (
                    doc,
                    s.get(RawFile, doc.raw_record_id),
                    expected_index_version(
                        doc.content_hash,
                        self.settings,
                        chunking_policy=doc.chunking_policy,
                    ),
                )
                for doc in documents
            ]
        require_budget("active_sources", len(inputs), 32)
        staged = []
        parsed_characters = 0
        for doc, raw, version in inputs:
            pages = parse_document(self.store.read(raw), raw.media_type)
            parsed_characters += sum(len(page["text"]) for page in pages)
            require_budget("index_parsed_characters", parsed_characters, 500_000)
            parts = self.embeddings.split(pages, chunking_policy=doc.chunking_policy)
            vectors = self.embeddings.embed_documents([part["text"] for part in parts])
            require_budget(
                "index_chunks",
                sum(len(item[2]) for item in staged) + len(parts),
                MAX_CHUNKS,
            )
            staged.append((doc, version, parts, vectors))
        with Session(self.engine) as s, s.begin():
            b = s.scalar(
                select(Bond)
                .where(Bond.id == UUID(str(bond_id)), Bond.dataset == self.dataset)
                .with_for_update()
            )
            if b.required_index_generation != required:
                raise AppError("INDEX_CHANGED", "索引來源已有更新，請重試。", 409)
            staged_versions = sorted(
                [
                    version_entry(doc, self.settings, index_version=version)
                    for doc, version, _parts, _vectors in staged
                ],
                key=lambda item: item["id"],
            )
            if (
                expected_versions(source_documents(s, b), self.settings)
                != staged_versions
            ):
                raise AppError(
                    "INDEX_CHANGED", "索引來源或解析政策已更新，請重試。", 409
                )
            versions = []
            for doc, version, parts, vectors in staged:
                for ordinal, (part, vector) in enumerate(
                    zip(parts, vectors, strict=True)
                ):
                    s.execute(
                        insert(Chunk)
                        .values(
                            dataset=self.dataset,
                            bond_id=b.id,
                            source_document_id=doc.id,
                            index_version=version,
                            ordinal=ordinal,
                            text=part["text"],
                            parent_text=part["parent_text"],
                            anchor=part["anchor"],
                            text_hash=digest(part["text"]),
                            embedding=vector,
                            model_revision=self.embeddings.revision,
                        )
                        .on_conflict_do_nothing(
                            index_elements=[
                                "source_document_id",
                                "index_version",
                                "ordinal",
                            ]
                        )
                    )
                versions.append(
                    version_entry(doc, self.settings, index_version=version)
                )
                current = s.get(SourceDocument, doc.id)
                current.status, current.index_version = "ready", version
            s.execute(
                insert(IndexManifest)
                .values(
                    dataset=self.dataset,
                    bond_id=b.id,
                    generation=required,
                    versions=versions,
                    model_revision=self.embeddings.revision,
                )
                .on_conflict_do_nothing(
                    index_elements=["dataset", "bond_id", "generation"]
                )
            )
            b.ready_index_generation = required
            s.execute(
                insert(ChangeOutbox)
                .values(
                    dataset=self.dataset,
                    bond_id=b.id,
                    event_type="index_ready",
                    event_key=digest([str(b.id), required, "index_ready"]),
                    payload={},
                )
                .on_conflict_do_nothing(index_elements=["dataset", "event_key"])
            )

    def versions(self, bond_id):
        with Session(self.engine) as s:
            b = s.scalar(
                select(Bond).where(
                    Bond.id == UUID(str(bond_id)), Bond.dataset == self.dataset
                )
            )
            if (
                not b
                or b.required_index_generation != b.ready_index_generation
                or not b.ready_index_generation
            ):
                raise AppError("INDEX_NOT_READY", "來源索引尚未就緒。", 409)
            manifest = s.scalar(
                select(IndexManifest).where(
                    IndexManifest.bond_id == b.id,
                    IndexManifest.dataset == self.dataset,
                    IndexManifest.generation == b.ready_index_generation,
                )
            )
            require_current_index(s, b, self.settings, manifest=manifest)
            return manifest.versions

    def product_contexts(self, bond_id):
        """All current indexed contexts in source order, with no top-k loss."""
        versions = self.versions(bond_id)
        with Session(self.engine) as session:
            return product_contexts_from_manifest(session, bond_id, self.dataset, versions)

    def search(self, bond_id, question, limit=5):
        if not 1 <= limit <= MAX_CITATIONS:
            raise AppError("INVALID_SEARCH_LIMIT", "引用數量超過本版範圍。", 422)
        versions = self.versions(bond_id)
        query = self.embeddings.embed_query(question)
        with Session(self.engine) as s:
            scope = [
                Chunk.dataset == self.dataset,
                Chunk.bond_id == UUID(str(bond_id)),
                or_(
                    *[
                        and_(
                            Chunk.source_document_id == UUID(v["id"]),
                            Chunk.index_version == v["index_version"],
                        )
                        for v in versions
                    ]
                ),
            ]
            vector = list(
                s.scalars(
                    select(Chunk)
                    .where(*scope)
                    .order_by(Chunk.embedding.cosine_distance(query))
                    .limit(8)
                )
            )
            english = (
                " ".join(v for k, v in TERM_MAP.items() if k in question) or question
            )
            tsquery = func.websearch_to_tsquery("english", english)
            rank = func.ts_rank_cd(func.to_tsvector("english", Chunk.text), tsquery)
            lexical = list(
                s.scalars(
                    select(Chunk)
                    .where(
                        *scope,
                        func.to_tsvector("english", Chunk.text).op("@@")(tsquery),
                    )
                    .order_by(rank.desc())
                    .limit(8)
                )
            )
            scores = {}
            objects = {}
            for group in [vector, lexical]:
                for i, c in enumerate(group, 1):
                    scores[c.id] = scores.get(c.id, 0) + 1 / (60 + i)
                    objects[c.id] = c
            ids = sorted(scores, key=lambda i: scores[i], reverse=True)[:limit]
            result = [
                self._view(
                    objects[i],
                    s.get(SourceDocument, objects[i].source_document_id),
                    scores[i],
                )
                for i in ids
            ]
            require_budget(
                "citation_json_bytes",
                len(json.dumps(result, ensure_ascii=False).encode()),
                MAX_CITATION_JSON_BYTES,
            )
            return result

    @staticmethod
    def _view(c, doc, score=0):
        require_budget("citation_text_characters", len(c.text), MAX_CONTEXT_CHARS)
        return {
            "id": str(c.id),
            "chunk_id": str(c.id),
            "bond_id": str(c.bond_id),
            "dataset": c.dataset,
            "source_document_id": str(doc.id),
            "source_revision": doc.revision,
            "title": doc.title,
            "text": c.text,
            "parent_text": excerpt(c.parent_text, c.text),
            "context_excerpt": True,
            "excerpt_notice": "引用為有界節錄，完整內容請展開原文。",
            "page_or_anchor": c.anchor,
            "source_url": doc.source_url,
            "language": doc.language,
            "score": score,
            "created_at": doc.created_at.isoformat(),
            "content_hash": doc.content_hash,
        }

    def source(self, chunk_id):
        with Session(self.engine) as s:
            c = s.scalar(
                select(Chunk).where(
                    Chunk.id == UUID(str(chunk_id)), Chunk.dataset == self.dataset
                )
            )
            if not c:
                raise AppError("NOT_FOUND", "找不到此來源。", 404)
            return self._view(c, s.get(SourceDocument, c.source_document_id))


def product_contexts_from_manifest(session, bond_id, dataset, versions):
    """Read full contexts from an already checked manifest in the same snapshot."""
    if not versions:
        raise AppError("INDEX_NOT_READY", "完整原文索引尚未就緒。", 409)
    identifier = UUID(str(bond_id))
    rows = list(session.scalars(select(Chunk).where(
        Chunk.dataset == dataset, Chunk.bond_id == identifier,
        or_(*[and_(Chunk.source_document_id == UUID(version["id"]), Chunk.index_version == version["index_version"]) for version in versions]),
    ).order_by(Chunk.source_document_id, Chunk.ordinal)))
    require_budget("product_chunks", len(rows), MAX_CHUNKS)
    result, seen = [], set()
    for chunk in rows:
        source = session.get(SourceDocument, chunk.source_document_id)
        if source is None or source.dataset != dataset or source.bond_id != identifier:
            raise AppError("UNKNOWN_CITATION", "原文索引不屬於所選券與資料集。", 422)
        context = chunk.parent_text or chunk.text
        require_budget("product_context_characters", len(context), MAX_CONTEXT_CHARS)
        key = (str(source.id), source.revision, chunk.anchor, digest(context))
        if key in seen:
            continue
        seen.add(key)
        item = RagIndex._view(chunk, source)
        item["text"], item["chunk_text"] = context, chunk.text
        item.pop("parent_text", None)
        item["context_excerpt"] = False
        result.append(item)
    require_budget("product_citation_json_bytes", len(json.dumps(result, ensure_ascii=False).encode()), MAX_PRODUCT_CITATION_JSON_BYTES)
    return result
