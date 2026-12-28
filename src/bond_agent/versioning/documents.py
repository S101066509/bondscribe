"""Document pool; dependency checks remain authoritative before notifications run."""

import re
from datetime import timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.contracts import DependencyManifest, GenerationIdentity, digest, utcnow
from bond_agent.errors import AppError
from bond_agent.freshness import (
    CORE_GROUPS,
    fresh_checks,
    group_checks,
    original_precision,
    source_check,
)
from bond_agent.generation.completeness import product_completeness
from bond_agent.generation.identity import model_config_hash
from bond_agent.generation.source_contexts import (
    FULL_CONTEXT_INDEX_PROFILE,
    require_full_contexts,
    upgrade_full_contexts,
)
from bond_agent.ingestion.storage import safe_path
from bond_agent.master_data.evidence import references as fact_references
from bond_agent.models import (
    AuditEvent,
    AutoPublication,
    Bond,
    ChangeOutbox,
    FactSnapshot,
    GeneratedDocument,
    IndexManifest,
    Issuer,
    Job,
    RawFile,
    RebuildRequest,
    ReviewRecord,
    SourceDocument,
)
from bond_agent.platform.operations import operational_reason
from bond_agent.rag.limits import PACKED_CHUNKING_VERSION
from bond_agent.rag.policy import (
    ensure_policy_generation,
    expected_index_version,
    index_is_current,
    require_current_index,
)

AUTOMATIC_TEMPLATE_ID = "bond-product-factsheet"
AUTOMATIC_TEMPLATE_VERSION = "10"


class DocumentService:
    def __init__(self, engine, settings):
        self.engine, self.settings, self.dataset = engine, settings, settings.data_mode

    def lock_bond(self, s, bond_id):
        # Same lock order as master-data updates: issuer then sorted bonds.
        b = s.scalar(
            select(Bond).where(
                Bond.id == UUID(str(bond_id)), Bond.dataset == self.dataset
            )
        )
        if not b:
            raise AppError("NOT_FOUND", "找不到債券。", 404)
        s.scalar(select(Issuer).where(Issuer.id == b.issuer_id).with_for_update())
        s.expire(b)
        return s.scalar(
            select(Bond)
            .where(Bond.id == b.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    def completeness(self, bond, session):
        issuer = session.get(Issuer, bond.issuer_id)
        return product_completeness(bond.facts, issuer.name if issuer else "")

    def manifest(self, bond_id, s=None, publication_mode=None):
        mode = publication_mode or self.settings.document_publication_mode
        if s is None:
            with Session(self.engine) as session:
                return self.manifest(bond_id, session, mode)
        b = s.scalar(
            select(Bond).where(
                Bond.id == UUID(str(bond_id)), Bond.dataset == self.dataset
            )
        )
        if not b:
            raise AppError("NOT_FOUND", "找不到債券。", 404)
        if (
            not b.required_index_generation
            or b.required_index_generation != b.ready_index_generation
        ):
            raise AppError("INDEX_NOT_READY", "適用來源索引尚未就緒。", 409)
        idx = s.scalar(
            select(IndexManifest).where(
                IndexManifest.bond_id == b.id,
                IndexManifest.generation == b.ready_index_generation,
                IndexManifest.dataset == self.dataset,
            )
        )
        if not idx:
            raise AppError("INDEX_NOT_READY", "索引清單尚未就緒。", 409)
        require_current_index(s, b, self.settings, manifest=idx)
        if mode == "automatic":
            require_full_contexts(s, b, self.settings)
        market = self.market_reference(b, s) if mode == "automatic" else None
        return DependencyManifest(
            bond_id=b.id,
            dataset=self.dataset,
            terms_revision=b.terms_revision,
            issue_ratings_revision=b.issue_ratings_revision,
            issuer_ratings_revision=b.issuer_ratings_revision,
            source_document_versions=idx.versions,
            index_generation=b.required_index_generation,
            template_id=AUTOMATIC_TEMPLATE_ID
            if mode == "automatic"
            else "fixed-rate-internal",
            template_version=AUTOMATIC_TEMPLATE_VERSION if mode == "automatic" else "2",
            market_snapshot_id=market["snapshot_id"] if market else None,
        ).model_dump(mode="json")

    def is_current(self, doc, s, *, allow_withdrawn=False):
        if doc.status == "withdrawn" and not allow_withdrawn:
            return False
        try:
            mode = self.document_mode(doc)
            if mode == "automatic" and not self.completeness(s.get(Bond, doc.bond_id), s)["complete"]:
                return False
            manifest = self.manifest(doc.bond_id, s, mode)
            if digest(manifest) != doc.manifest_hash:
                return False
            if doc.status == "published" or doc.validation.get("passed"):
                from bond_agent.retrieval.grounding import document_validation_current
                from bond_agent.review.service import DOCUMENT_VALIDATOR

                bond = s.get(Bond, doc.bond_id)
                snapshot = {
                    "id": str(bond.id),
                    "dataset": bond.dataset,
                    "bond_code": bond.code,
                    "facts": bond.facts,
                    "terms_revision": bond.terms_revision,
                    "fact_references": fact_references(s, bond, s.get(Issuer, bond.issuer_id)),
                }
                if doc.validation.get(
                    "validator_version"
                ) != DOCUMENT_VALIDATOR or not document_validation_current(
                    doc.validation,
                    snapshot,
                    len(doc.content.get("sections", [])),
                    allow_mock=bond.dataset == "demo"
                    and doc.model.get("mode") == "mock",
                ):
                    return False
                if mode == "automatic":
                    from bond_agent.generation.omission_units import (
                        require_full_omission_proofs,
                    )
                    from bond_agent.generation.policies import FULL_PRODUCT_PROFILE
                    from bond_agent.rag.indexing import product_contexts_from_manifest
                    from bond_agent.retrieval.grounding import selected_subject

                    if doc.content.get("report_profile") == FULL_PRODUCT_PROFILE:
                        from bond_agent.generation.coverage_correction import (
                            require_coverage_traces,
                        )

                        current_sources = product_contexts_from_manifest(s, bond.id, bond.dataset, manifest["source_document_versions"])
                        from bond_agent.generation.number_inventory import (
                            build_inventory,
                        )
                        from bond_agent.review.service import bind_section

                        inventory = {item["ref"]: item for item in build_inventory(current_sources)}
                        for section in doc.content.get("sections", []):
                            if any("inventory_profile" not in item for item in section.get("source_numbers", [])):
                                return False
                            if bind_section(section, doc.content["facts"], evidence=current_sources, full_product=True, inventory=inventory)["text"] != section["text"]:
                                return False
                        require_full_omission_proofs(doc.content, current_sources, selected_subject(snapshot))
                        require_coverage_traces(doc.content, current_sources, selected_subject(snapshot), doc.manifest_hash, doc.model.get("config_hash"), inventory=inventory)
            if mode == "automatic" and manifest["market_snapshot_id"]:
                bond = s.get(Bond, doc.bond_id)
                reference = self.market_reference(bond, s)
                if (
                    digest(doc.content.get("facts", {}).get("market"))
                    != reference["fact_content_hash"]
                ):
                    return False
                if not any(
                    all(citation.get(key) == value for key, value in reference.items())
                    for citation in doc.content.get("fact_citations", [])
                ):
                    return False
            return True
        except AppError:
            return False

    def market_reference(self, bond, session):
        """Resolve a quote's immutable content and source, including safe legacy links."""
        market = bond.facts.get("market")
        provenance = bond.provenance.get("market", {})
        if not market and not provenance:
            return None
        try:
            reference = fact_references(
                session, bond, session.get(Issuer, bond.issuer_id)
            ).get("market")
            raw = (
                session.get(RawFile, UUID(reference["raw_record_id"]))
                if reference
                else None
            )
            valid = (
                bool(market)
                and reference is not None
                and raw is not None
                and reference["fact_content_hash"] == digest(market)
                and all(
                    provenance[key] == expected
                    for key, expected in (
                        ("raw_record_id", reference["raw_record_id"]),
                        ("content_hash", reference["fact_content_hash"]),
                        ("source", raw.source),
                        ("revision", reference["source_revision"]),
                    )
                    if key in provenance
                )
            )
        except (ValueError, TypeError, KeyError) as error:
            raise AppError(
                "FACT_VERSION_UNCONFIRMED", "行情與不可變原始來源快照不符。", 409
            ) from error
        if not valid:
            raise AppError(
                "FACT_VERSION_UNCONFIRMED", "行情與不可變原始來源快照不符。", 409
            )
        return reference

    @staticmethod
    def document_mode(doc):
        return (
            "automatic"
            if doc.manifest.get("template_id") == "bond-product-factsheet"
            else "manual"
        )

    def required_groups(self, bond, session, publication_mode=None):
        if (publication_mode or self.settings.document_publication_mode) != "automatic":
            return [*CORE_GROUPS, "sources"]
        issuer = session.get(Issuer, bond.issuer_id)
        result = ["terms", "sources"]
        for group, subject, current, revision, sequence, checked in [
            (
                "issue_rating",
                bond.id,
                bond.facts.get("issue_rating", {}),
                bond.issue_ratings_revision,
                bond.sequences.get("issue_rating", 0),
                bond.checked_at_by_group.get("issue_rating"),
            ),
            (
                "issuer_rating",
                issuer.id,
                issuer.rating,
                issuer.rating_revision,
                issuer.rating_sequence,
                issuer.rating_checked_at,
            ),
        ]:
            observed = session.scalar(
                select(FactSnapshot.id)
                .where(
                    FactSnapshot.dataset == self.dataset,
                    FactSnapshot.subject_id == subject,
                    FactSnapshot.group_name == group,
                )
                .limit(1)
            )
            never_obtained = (
                not current
                and revision == 0
                and not sequence
                and not checked
                and not bond.provenance.get(group)
                and observed is None
            )
            if not never_obtained:
                result.append(group)
        if bond.facts.get("market") or bond.provenance.get("market"):
            result.append("market")
        return result

    def fresh(self, b, session=None, publication_mode=None):
        if session is None:
            with Session(self.engine) as current_session:
                return self.fresh(b, current_session, publication_mode)
        mode = publication_mode or self.settings.document_publication_mode
        if mode == "automatic" and not self.completeness(b, session)["complete"]:
            return False
        if not original_precision(session, b):
            return False
        checks = group_checks(b, session.get(Issuer, b.issuer_id))
        checks["sources"] = source_check(session, b.id, self.dataset)
        groups = self.required_groups(b, session, publication_mode)
        if mode == "automatic":
            try:
                self.market_reference(b, session)
            except AppError:
                return False
            issuer = session.get(Issuer, b.issuer_id)
            for group in ("issue_rating", "issuer_rating"):
                value = (
                    issuer.rating
                    if group == "issuer_rating"
                    else b.facts.get(group, {})
                )
                if group in groups and not (
                    value.get("rating") or value.get("status") == "withdrawn"
                ):
                    return False
            if not getattr(self.settings, "report_terms_expire_after_freshness", False):
                # Delisting is explicitly controlled by admin; static bond terms
                # remain valid once verified unless replaced or withdrawn.
                for group in groups:
                    if not checks.get(group):
                        return False
                volatile = [g for g in groups if g == "market"]
                return (
                    fresh_checks(checks, volatile, self.settings.source_freshness_seconds)
                    if volatile
                    else True
                )
        return fresh_checks(checks, groups, self.settings.source_freshness_seconds)

    @staticmethod
    def _needs(message, groups, **details):
        return {
            "status": "needs_data",
            "message": message,
            "missing_groups": list(groups),
            "next_steps": [message],
            **details,
        }

    def request_index(self, bond_id, session=None):
        from bond_agent.rag.sources import applicable

        if session is None:
            with Session(self.engine) as current, current.begin():
                b = self.lock_bond(current, bond_id)
                return self.request_index(b.id, current)
        b = self.lock_bond(session, bond_id)
        docs = list(
            session.scalars(
                select(SourceDocument).where(
                    SourceDocument.dataset == self.dataset,
                    SourceDocument.bond_id == b.id,
                )
            )
        )
        try:
            active = applicable(docs)
        except AppError:
            return self._needs(
                "必要來源目前無法使用，請管理者修正來源或替代對照，再重建索引。",
                ["sources"],
            )
        if not active:
            return self._needs(
                "尚無適用原文，請管理者匯入文件並確認債券對照。", ["sources"]
            )
        if index_is_current(session, b, self.settings, documents=active):
            return {"status": "ready", "message": "目前來源及解析政策已建立索引。"}
        ensure_policy_generation(session, b, self.settings, active)
        key = f"reindex:{b.id}:{b.required_index_generation}"
        session.execute(
            insert(Job)
            .values(
                dataset=self.dataset,
                kind="reindex",
                dedupe_key=key,
                payload={"bond_id": str(b.id)},
            )
            .on_conflict_do_nothing(index_elements=["dataset", "dedupe_key"])
        )
        job = session.scalar(
            select(Job).where(Job.dataset == self.dataset, Job.dedupe_key == key)
        )
        if job.status not in {"queued", "running"}:
            return self._needs(
                "索引工作已結束但來源仍未就緒，請管理者檢查錯誤、修正來源後重建。",
                ["sources"],
                job_id=str(job.id),
                job_kind="reindex",
                job_status=job.status,
                error_code=job.result.get("error_code"),
            )
        return {
            "status": "pending",
            "job_id": str(job.id),
            "job_kind": "reindex",
            "job_status": job.status,
            "message": "已安排目前來源的索引工作，完成後請重新查詢。",
        }

    def request_refresh(self, bond_id, session=None, required_groups=None):
        from bond_agent.ingestion.scheduling import SourceScheduler, sec_targets
        from bond_agent.rag.sources import applicable

        groups = list(required_groups or (*CORE_GROUPS, "sources"))
        if session is None:
            with Session(self.engine) as current, current.begin():
                b = self.lock_bond(current, bond_id)
                return self.request_refresh(b.id, current, groups)
        b = session.get(Bond, UUID(str(bond_id)))
        checks = group_checks(b, session.get(Issuer, b.issuer_id))
        checks["sources"] = source_check(session, b.id, self.dataset)
        missing = [
            g
            for g in groups
            if not fresh_checks(checks, [g], self.settings.source_freshness_seconds)
        ]
        if not missing:
            return {
                "status": "ready",
                "intent": "refresh",
                "message": "目前所需資料已核對，請重新查詢。",
                "checked_groups": groups,
            }
        if "sources" in missing:
            documents = list(
                session.scalars(
                    select(SourceDocument).where(
                        SourceDocument.dataset == self.dataset,
                        SourceDocument.bond_id == b.id,
                    )
                )
            )
            try:
                active = applicable(documents)
            except AppError:
                return self._needs(
                    "必要原文被隔離或缺少有效替代，請管理者處理來源狀態並重建索引。",
                    missing,
                )
        if self.dataset == "live":
            unsupported = [g for g in missing if g != "sources"]
            if unsupported:
                return self._needs(
                    "主資料或評等尚無自動接入器，請管理者補入原始資料或完成人工核對／修正。",
                    missing,
                    unsupported_groups=unsupported,
                )
            targets = sec_targets(session, self.dataset)
            eligible = {
                t["source_identity"] for t in targets if t["bond_id"] == str(b.id)
            }
            stale = [
                d
                for d in active
                if not fresh_checks(
                    {"sources": d.checked_at},
                    ["sources"],
                    self.settings.source_freshness_seconds,
                )
            ]
            if not stale or any(d.source_key not in eligible for d in stale):
                return self._needs(
                    "適用原文尚無可自動核對的SEC對照，請管理者匯入／確認原文並明確重新核對。",
                    missing,
                )
        source = "fixture" if self.dataset == "demo" else "sec"
        revisions = {
            "terms": b.terms_revision,
            "issue_rating": b.issue_ratings_revision,
            "issuer_rating": session.get(Issuer, b.issuer_id).rating_revision,
            "sources": b.required_index_generation,
            "market": digest(b.facts.get("market", {})),
        }
        keys = [
            digest([self.dataset, str(b.id), g, checks.get(g), revisions.get(g)])
            for g in missing
        ]
        try:
            job = SourceScheduler(self.engine, self.settings).request(
                source, trigger="demand", freshness_keys=keys
            )
        except AppError as error:
            return self._needs(
                error.message, missing, error_code=error.code, **error.details
            )
        common = {
            "job_id": str(job.id),
            "job_kind": "sync",
            "job_status": job.status,
            "missing_groups": missing,
            "checked_groups": job.result.get("checked_by_bond", {}).get(str(b.id), []),
        }
        if job.status not in {"queued", "running"}:
            return self._needs(
                "來源核對工作已結束，但所需資料仍未核對完成。請管理者查看工作結果、補齊資料或明確重新核對後再查詢。",
                missing,
                **{k: v for k, v in common.items() if k != "missing_groups"},
                error_code=job.result.get("error_code") or "UPDATE_INCOMPLETE",
            )
        return {
            "status": "pending",
            **common,
            "stage": job.stage,
            "next_allowed_at": job.next_run_at.isoformat(),
            "message": "已安排可執行的來源核對工作，完成後請重新查詢；來源額度與手動更新共用。",
        }

    def identity(self, manifest, **values):
        return GenerationIdentity(
            **manifest,
            publication_mode="automatic"
            if manifest["template_id"] == "bond-product-factsheet"
            else "manual",
            llm_mode=self.settings.llm_mode,
            model_config_hash=model_config_hash(self.settings),
            **values,
        )

    def _enqueue(self, s, identity, manifest, replaces=None, recovery=None):
        payload = {
            "bond_id": str(identity.bond_id),
            "manifest": manifest,
            "manifest_hash": digest(manifest),
            "generation_key": identity.generation_key,
            "content_key": identity.content_key,
            "rebuild_seq": identity.rebuild_seq,
            "replaces_document_id": str(replaces) if replaces else None,
            "llm_mode": self.settings.llm_mode,
            "model_config_hash": identity.model_config_hash,
        }
        if identity.publication_mode == "automatic":
            payload["publication_mode"] = "automatic"
        if recovery:
            payload["recovery"] = recovery
        key = "document:" + identity.generation_key
        s.execute(
            insert(Job)
            .values(
                dataset=self.dataset, kind="document", dedupe_key=key, payload=payload
            )
            .on_conflict_do_nothing(index_elements=["dataset", "dedupe_key"])
        )
        j = s.scalar(
            select(Job).where(Job.dataset == self.dataset, Job.dedupe_key == key)
        )
        return {"status": "pending", "job_id": str(j.id), "stage": j.stage}

    def request(self, bond_id):
        if self.dataset == "live" and self.settings.llm_mode == "mock":
            raise AppError("MOCK_NOT_ALLOWED", "正式資料產稿必須使用實際模型。", 409)
        with Session(self.engine) as s, s.begin():
            b = self.lock_bond(s, bond_id)
            completeness = self.completeness(b, s)
            if self.settings.document_publication_mode == "automatic" and not completeness["complete"]:
                return self._needs(
                    "核心資料尚未齊全，請補充原文或補齊：" + "、".join(completeness["missing_labels"]),
                    ["terms"], error_code="INCOMPLETE_PRODUCT", **completeness,
                )
            if not original_precision(s, b):
                return {
                    "status": "needs_data",
                    "requires_reimport": True,
                    "message": "舊票息證據無法確認原始精度，請重新匯入原始資料。",
                }
            if self.settings.document_publication_mode == "automatic":
                try:
                    self.market_reference(b, s)
                except AppError as error:
                    return self._needs(
                        "行情無法對應不可變原始來源，請管理者重新匯入或更正。",
                        ["market"],
                        error_code=error.code,
                        requires_reimport=True,
                    )
                required = self.required_groups(b, s)
                issuer = s.get(Issuer, b.issuer_id)
                missing_ratings = [
                    group
                    for group, value in (
                        ("issue_rating", b.facts.get("issue_rating", {})),
                        ("issuer_rating", issuer.rating),
                    )
                    if group in required
                    and not (value.get("rating") or value.get("status") == "withdrawn")
                ]
                if missing_ratings:
                    return self._needs(
                        "曾取得的信用評等缺少可確認的目前值，請管理者重新核對或更正。",
                        missing_ratings,
                        error_code="FACT_VERSION_UNCONFIRMED",
                    )
            if not self.fresh(b, s):
                return self.request_refresh(b.id, s, self.required_groups(b, s))
            if (
                self.settings.document_publication_mode == "automatic"
                and upgrade_full_contexts(s, b, self.settings)
            ):
                result = self.request_index(b.id, s)
                result["message"] = "已保存原文，系統重新索引完整段落後將自動產稿。"
                return result
            try:
                m = self.manifest(b.id, s)
            except AppError as error:
                if error.code == "INDEX_NOT_READY":
                    return self.request_index(b.id, s)
                raise
            identity = self.identity(m)
            published = s.scalar(
                select(GeneratedDocument)
                .where(
                    GeneratedDocument.dataset == self.dataset,
                    GeneratedDocument.bond_id == b.id,
                    GeneratedDocument.content_key == identity.content_key,
                    GeneratedDocument.status == "published",
                )
                .order_by(GeneratedDocument.created_at.desc())
                .limit(1)
            )
            if published and self.is_current(published, s):
                return {
                    "status": "ready",
                    "document_id": str(published.id),
                    "cache_hit": True,
                }
            jobs = list(
                s.scalars(
                    select(Job).where(
                        Job.dataset == self.dataset,
                        Job.kind == "document",
                        Job.payload["content_key"].astext == identity.content_key,
                    )
                )
            )
            if jobs:
                j = max(jobs, key=lambda x: x.payload["rebuild_seq"])
                doc = s.scalar(
                    select(GeneratedDocument).where(GeneratedDocument.job_id == j.id)
                )
                if doc and doc.status == "rejected":
                    raise AppError(
                        "DOCUMENT_REJECTED",
                        "最新草稿已退回，請管理者重新產稿。",
                        409,
                        {"document_id": str(doc.id)},
                    )
                if doc and doc.status == "withdrawn":
                    raise AppError(
                        "DOCUMENT_WITHDRAWN",
                        "此說明書已撤回，請管理者核對後明確重新產稿。",
                        409,
                        {"document_id": str(doc.id)},
                    )
                if j.status == "failed":
                    raise AppError(
                        "GENERATION_FAILED",
                        "產稿失敗，請管理者檢查任務。",
                        409,
                        {
                            "job_id": str(j.id),
                            "retryable": j.result.get("retryable", False),
                        },
                    )
                return {
                    "status": "pending",
                    "job_id": str(j.id),
                    "stage": j.stage,
                    "document_id": str(doc.id) if doc else None,
                }
            return self._enqueue(s, identity, m)

    def publish(self, document_id, body, actor):
        from bond_agent.versioning.publication_management import publish

        return publish(self, document_id, body, actor)

    def withdraw(self, document_id, body, actor):
        """Atomically revoke one published report without rewriting its evidence."""
        if actor.role != "admin" or actor.dataset != self.dataset:
            raise AppError("FORBIDDEN", "需要管理權限。", 403)
        values = body.model_dump(mode="json") if hasattr(body, "model_dump") else body
        if not isinstance(values, dict):
            raise AppError("INVALID_WITHDRAWAL", "撤回請求格式不符。", 422)
        reason = operational_reason(values.get("reason"), maximum=1000).strip()
        try:
            request_id = UUID(str(values["request_id"]))
            identifier = UUID(str(document_id))
            hashes = [
                values[key]
                for key in ("expected_manifest_hash", "expected_content_hash")
            ]
            if any(
                not isinstance(value, str)
                or not re.fullmatch(r"[a-fA-F0-9]{64}", value)
                for value in hashes
            ):
                raise ValueError("hash")
        except (KeyError, ValueError, TypeError) as error:
            raise AppError(
                "INVALID_WITHDRAWAL", "撤回識別或版本hash格式不符。", 422
            ) from error
        manifest_hash, content_hash = (value.lower() for value in hashes)
        payload_hash = digest(
            [str(identifier), manifest_hash, content_hash, reason, actor.actor_id]
        )

        def replay(event):
            if (
                event.dataset != self.dataset
                or event.actor_id != actor.actor_id
                or event.action != "document_withdrawn"
                or event.subject != str(identifier)
                or event.detail.get("payload_hash") != payload_hash
            ):
                raise AppError("IDEMPOTENCY_CONFLICT", "相同請求識別的內容不同。", 409)
            return event.detail["result"]

        with Session(self.engine) as session, session.begin():
            doc = session.scalar(
                select(GeneratedDocument).where(
                    GeneratedDocument.id == identifier,
                    GeneratedDocument.dataset == self.dataset,
                )
            )
            if doc is None:
                raise AppError("NOT_FOUND", "找不到文件。", 404)
            self.lock_bond(session, doc.bond_id)
            doc = session.scalar(
                select(GeneratedDocument)
                .where(GeneratedDocument.id == identifier)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            previous = session.get(AuditEvent, request_id)
            if previous is not None:
                return replay(previous)
            if (doc.manifest_hash, doc.content_hash) != (manifest_hash, content_hash):
                raise AppError(
                    "CONTENT_MISMATCH", "畫面內容或版本不符，請重新整理。", 409
                )
            if doc.status == "withdrawn":
                raise AppError("DOCUMENT_WITHDRAWN", "此說明書已撤回。", 409)
            if (
                doc.status not in {"published", "superseded"}
                or not doc.published_refs
                or not doc.published_at
            ):
                raise AppError(
                    "DOCUMENT_NOT_PUBLISHED", "僅能撤回已發布的說明書。", 409
                )
            result = {
                "id": str(doc.id),
                "status": "withdrawn",
                "request_id": str(request_id),
                "withdrawn_at": utcnow().isoformat(),
            }
            inserted = session.scalar(
                insert(AuditEvent)
                .values(
                    id=request_id,
                    dataset=self.dataset,
                    actor_id=actor.actor_id,
                    action="document_withdrawn",
                    subject=str(doc.id),
                    detail={
                        "payload_hash": payload_hash,
                        "expected_manifest_hash": manifest_hash,
                        "expected_content_hash": content_hash,
                        "reason": reason,
                        "result": result,
                    },
                )
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(AuditEvent.id)
            )
            if inserted is None:
                return replay(session.get(AuditEvent, request_id))
            doc.status = "withdrawn"
            return result

    def rebuild(self, document_id, request_id, expected_hash, reason, actor):
        if actor.role not in {"admin", "reviewer"} or actor.dataset != self.dataset:
            raise AppError("FORBIDDEN", "需要覆核權限。", 403)
        reason = operational_reason(reason)
        payload_hash = digest([str(document_id), expected_hash, reason])
        with Session(self.engine) as s, s.begin():
            doc = s.scalar(
                select(GeneratedDocument).where(
                    GeneratedDocument.id == UUID(str(document_id)),
                    GeneratedDocument.dataset == self.dataset,
                )
            )
            if not doc:
                raise AppError("NOT_FOUND", "找不到文件。", 404)
            b = self.lock_bond(s, doc.bond_id)
            old = s.scalar(
                select(RebuildRequest).where(
                    RebuildRequest.dataset == self.dataset,
                    RebuildRequest.bond_id == b.id,
                    RebuildRequest.request_id == UUID(str(request_id)),
                )
            )
            if old:
                if old.payload_hash != payload_hash:
                    raise AppError(
                        "IDEMPOTENCY_CONFLICT", "相同請求識別的內容不同。", 409
                    )
                return {
                    "status": "pending",
                    "job_id": str(old.job_id),
                    "stage": "等待處理",
                }
            if doc.manifest_hash != expected_hash:
                raise AppError("STALE_DRAFT", "畫面版本已變更，請重新整理。", 409)
            m = self.manifest(b.id, s)
            base = self.identity(m)
            jobs = list(
                s.scalars(
                    select(Job).where(
                        Job.dataset == self.dataset,
                        Job.kind == "document",
                        Job.payload["content_key"].astext == base.content_key,
                    )
                )
            )
            seq = max([j.payload["rebuild_seq"] for j in jobs] + [0]) + 1
            result = self._enqueue(
                s,
                self.identity(m, rebuild_seq=seq),
                m,
                doc.id,
            )
            s.add(
                RebuildRequest(
                    dataset=self.dataset,
                    bond_id=b.id,
                    document_id=doc.id,
                    request_id=UUID(str(request_id)),
                    payload_hash=payload_hash,
                    job_id=UUID(result["job_id"]),
                    actor_id=actor.actor_id,
                    reason=reason,
                )
            )
            return result

    def rebuild_failed_job(self, job_id, request_id, expected_hash, reason, actor):
        if actor.role != "admin" or actor.dataset != self.dataset:
            raise AppError("FORBIDDEN", "需要管理權限。", 403)
        reason = operational_reason(reason)
        identity_hash = digest([str(job_id), expected_hash, reason, actor.actor_id])
        with Session(self.engine) as session, session.begin():
            old = session.scalar(
                select(Job).where(
                    Job.id == UUID(str(job_id)), Job.dataset == self.dataset
                )
            )
            if not old or old.kind != "document":
                raise AppError("NOT_FOUND", "找不到產稿工作。", 404)
            bond = self.lock_bond(session, old.payload["bond_id"])
            replay = session.scalar(
                select(Job).where(
                    Job.dataset == self.dataset,
                    Job.payload["recovery"]["source_job_id"].astext == str(old.id),
                    Job.payload["recovery"]["request_id"].astext == str(request_id),
                )
            )
            if replay:
                if replay.payload["recovery"]["payload_hash"] != identity_hash:
                    raise AppError(
                        "IDEMPOTENCY_CONFLICT", "相同重新產稿識別的內容不同。", 409
                    )
                return {
                    "status": "pending",
                    "job_id": str(replay.id),
                    "stage": replay.stage,
                }
            if old.status != "failed" or session.scalar(
                select(GeneratedDocument.id).where(GeneratedDocument.job_id == old.id)
            ):
                raise AppError(
                    "REBUILD_REQUIRED",
                    "此操作只適用尚無草稿的失敗工作；既有草稿請由文件重新產稿。",
                    409,
                )
            if old.payload["manifest_hash"] != expected_hash:
                raise AppError("STALE_DRAFT", "工作版本不符。", 409)
            if not self.fresh(bond, session):
                raise AppError("STALE_DRAFT", "請先更新來源。", 409)
            manifest = self.manifest(bond.id, session)
            base = self.identity(manifest)
            jobs = list(
                session.scalars(
                    select(Job).where(
                        Job.dataset == self.dataset,
                        Job.kind == "document",
                        Job.payload["content_key"].astext == base.content_key,
                    )
                )
            )
            sequence = max([job.payload["rebuild_seq"] for job in jobs] + [0]) + 1
            return self._enqueue(
                session,
                self.identity(manifest, rebuild_seq=sequence),
                manifest,
                recovery={
                    "source_job_id": str(old.id),
                    "request_id": str(request_id),
                    "payload_hash": identity_hash,
                    "actor_id": actor.actor_id,
                    "reason": reason,
                },
            )

    def detail(self, document_id):
        from bond_agent.versioning.publication_management import publishable

        with Session(self.engine) as s:
            d = s.scalar(
                select(GeneratedDocument).where(
                    GeneratedDocument.id == UUID(str(document_id)),
                    GeneratedDocument.dataset == self.dataset,
                )
            )
            if not d:
                raise AppError("NOT_FOUND", "找不到文件。", 404)
            b = s.get(Bond, d.bond_id)
            decision = __import__(
                "bond_agent.models", fromlist=["ReviewRecord"]
            ).ReviewRecord
            r = s.scalar(select(decision).where(decision.document_id == d.id))
            current = self.is_current(d, s)
            fresh = self.fresh(b, s, self.document_mode(d))
            automatic = s.scalar(
                select(AutoPublication).where(AutoPublication.document_id == d.id)
            )
            reason = (
                "withdrawn"
                if d.status == "withdrawn"
                else "version_changed"
                if not current
                else "original_input_required"
                if not original_precision(s, b)
                else "source_unavailable"
                if source_check(s, b.id, self.dataset) is None
                else "check_expired"
                if not fresh
                else None
            )
            return {
                "freshness_reason": reason,
                "completeness": self.completeness(b, s),
                "id": str(d.id),
                "bond_id": str(d.bond_id),
                "bond_code": b.code,
                "job_id": str(d.job_id),
                "status": d.status,
                "publishable": publishable(self, d, s),
                "freshness": "fresh" if current and fresh else "stale",
                "manifest": d.manifest,
                "manifest_hash": d.manifest_hash,
                "content_hash": d.content_hash,
                "content": d.content,
                "validation": d.validation,
                "model": d.model,
                "rebuild_seq": d.rebuild_seq,
                "created_at": d.created_at,
                "published_at": d.published_at,
                "decision": {
                    "action": r.action,
                    "comment": r.comment,
                    "reviewer_id": r.reviewer_id,
                }
                if r
                else None,
                "publication": {
                    "kind": "automatic",
                    "id": str(automatic.id),
                    "applied_at": automatic.applied_at,
                    "validator_version": automatic.validator_version,
                }
                if automatic
                else ({"kind": "manual", "applied_at": r.applied_at} if r else None),
                "withdrawal": self._withdrawal(d, s),
                "downloadable": d.status == "published" and current and fresh,
            }

    def _withdrawal(self, doc, session):
        if doc.status != "withdrawn":
            return None
        event = session.scalar(
            select(AuditEvent)
            .where(
                AuditEvent.dataset == self.dataset,
                AuditEvent.action == "document_withdrawn",
                AuditEvent.subject == str(doc.id),
            )
            .order_by(AuditEvent.created_at.desc())
            .limit(1)
        )
        if event is None:
            return None
        return {
            "request_id": str(event.id),
            "reason": event.detail["reason"],
            "actor_id": event.actor_id,
            "withdrawn_at": event.detail["result"]["withdrawn_at"],
        }

    def list(self):
        from bond_agent.versioning.inventory import operational_document_ids

        with Session(self.engine) as s:
            ids = operational_document_ids(self, s)
        return [
            {
                k: v
                for k, v in self.detail(i).items()
                if k not in {"content", "manifest", "validation"}
            }
            for i in ids
        ]

    def retire_legacy_reviews(self):
        if self.settings.document_publication_mode != "automatic":
            return
        retired = False
        with Session(self.engine) as session, session.begin():
            pairs = list(
                session.execute(
                    select(Job.id, GeneratedDocument.id, GeneratedDocument.bond_id)
                    .join(GeneratedDocument, GeneratedDocument.job_id == Job.id)
                    .where(Job.dataset == self.dataset, Job.status == "waiting_review")
                )
            )
            for job_id, document_id, bond_id in pairs:
                self.lock_bond(session, bond_id)
                doc = session.scalar(
                    select(GeneratedDocument)
                    .where(GeneratedDocument.id == document_id)
                    .with_for_update()
                )
                job = session.scalar(
                    select(Job).where(Job.id == job_id).with_for_update()
                )
                if (
                    job.status != "waiting_review"
                    or job.payload.get("publication_mode") == "automatic"
                ):
                    continue
                if session.scalar(
                    select(ReviewRecord.id).where(ReviewRecord.document_id == doc.id)
                ):
                    continue
                job.status, job.stage = "superseded", "改採自動產品說明書流程"
                doc.status = "superseded"
                session.add(
                    AuditEvent(
                        dataset=self.dataset,
                        actor_id="system:workflow-migration",
                        action="legacy_review_retired",
                        subject=str(job.id),
                        detail={"document_id": str(doc.id)},
                    )
                )
                # Preserve the replacement intent atomically with retirement.
                # Reconciliation may be interrupted or wait for a metadata-only
                # source recheck; neither can lose the new automatic workflow.
                session.execute(
                    insert(ChangeOutbox)
                    .values(
                        dataset=self.dataset,
                        bond_id=bond_id,
                        event_type="workflow_migration",
                        event_key=digest(
                            [self.dataset, "legacy_review_retired", str(job.id)]
                        ),
                        payload={
                            "source_job_id": str(job.id),
                            "document_id": str(doc.id),
                            "publication_mode": "automatic",
                        },
                    )
                    .on_conflict_do_nothing(index_elements=["dataset", "event_key"])
                )
                retired = True
        if retired:
            self.consume_changes()

    def reconcile_products(self, limit=5):
        """Persist one policy event per ready bond; unseen rows provide rotation.

        The event survives a crash before consume_changes. Already queued,
        completed or deterministically failed current identities stay deduped.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5:
            raise AppError("INVALID_RECONCILE_LIMIT", "產品核對批次數量須為1至5。", 422)
        if self.settings.document_publication_mode != "automatic":
            return 0
        policy = digest(
            [
                AUTOMATIC_TEMPLATE_ID,
                AUTOMATIC_TEMPLATE_VERSION,
                self.settings.llm_mode,
                model_config_hash(self.settings),
                # A fixed sentinel fingerprints the shared index policy only.
                expected_index_version("product-policy", self.settings),
                FULL_CONTEXT_INDEX_PROFILE,
                expected_index_version(
                    "product-policy", self.settings,
                    chunking_policy=PACKED_CHUNKING_VERSION,
                ),
            ]
        )
        with Session(self.engine) as session, session.begin():
            seen = (
                select(ChangeOutbox.id)
                .where(
                    ChangeOutbox.dataset == self.dataset,
                    ChangeOutbox.bond_id == Bond.id,
                    ChangeOutbox.event_type == "product_policy_changed",
                    ChangeOutbox.payload["policy"].astext == policy,
                )
                .exists()
            )
            bonds = list(
                session.scalars(
                    select(Bond)
                    .where(
                        Bond.dataset == self.dataset,
                        Bond.ready_index_generation > 0,
                        Bond.required_index_generation == Bond.ready_index_generation,
                        ~seen,
                    )
                    .order_by(Bond.issuer_id, Bond.id)
                    .limit(limit)
                )
            )
            for bond in bonds:
                self.lock_bond(session, bond.id)
                session.execute(
                    insert(ChangeOutbox)
                    .values(
                        dataset=self.dataset,
                        bond_id=bond.id,
                        event_type="product_policy_changed",
                        event_key=digest(
                            ["product_policy", self.dataset, str(bond.id), policy]
                        ),
                        payload={
                            "policy": policy,
                            "template_id": AUTOMATIC_TEMPLATE_ID,
                            "template_version": AUTOMATIC_TEMPLATE_VERSION,
                        },
                    )
                    .on_conflict_do_nothing(index_elements=["dataset", "event_key"])
                )
            return len(bonds)

    def consume_changes(self):
        regenerate = set()
        automatic = self.settings.document_publication_mode == "automatic"
        with Session(self.engine) as s, s.begin():
            events = list(
                s.scalars(
                    select(ChangeOutbox)
                    .where(
                        ChangeOutbox.dataset == self.dataset,
                        ChangeOutbox.processed_at.is_(None),
                        or_(
                            ChangeOutbox.payload["_next_reconcile_at"].astext.is_(None),
                            ChangeOutbox.payload["_next_reconcile_at"].astext
                            <= utcnow().isoformat(),
                        ),
                    )
                    .order_by(ChangeOutbox.created_at)
                    .with_for_update(skip_locked=True)
                    .limit(100)
                )
            )
            # Match publication/master-data lock order before document writes
            # can autoflush; acquire a multi-bond batch in one fixed order.
            bonds = list(
                s.scalars(
                    select(Bond)
                    .where(
                        Bond.dataset == self.dataset,
                        Bond.id.in_({event.bond_id for event in events}),
                    )
                    .order_by(Bond.issuer_id, Bond.id)
                )
            )
            for bond in bonds:
                self.lock_bond(s, bond.id)

            def defer_bond(bond_id):
                for pending in events:
                    if pending.bond_id == bond_id:
                        pending.processed_at = None
                        pending.payload = {
                            **pending.payload,
                            "_next_reconcile_at": (
                                utcnow() + timedelta(seconds=30)
                            ).isoformat(),
                        }

            for event in events:
                docs = list(
                    s.scalars(
                        select(GeneratedDocument).where(
                            GeneratedDocument.dataset == self.dataset,
                            GeneratedDocument.bond_id == event.bond_id,
                        )
                    )
                )
                for d in docs:
                    if not self.is_current(d, s):
                        if d.status in {
                            "published",
                            "review_required",
                            "validated",
                            "draft",
                        }:
                            d.status = "superseded"
                        s.execute(
                            update(Job)
                            .where(
                                Job.id == d.job_id,
                                Job.status.in_(
                                    ["queued", "waiting_data", "waiting_review"]
                                ),
                            )
                            .values(status="superseded", stage="已有新版")
                        )
                        regenerate.add((d.bond_id, self.document_mode(d)))
                # If indexing is pending leave event unacknowledged, so a crash cannot lose regeneration.
                b = s.get(Bond, event.bond_id)
                if automatic:
                    if not self.completeness(b, s)["complete"]:
                        defer_bond(b.id)
                        continue
                    try:
                        upgrade_full_contexts(s, b, self.settings)
                    except AppError:
                        defer_bond(b.id)
                        continue
                try:
                    require_current_index(s, b, self.settings)
                except AppError as error:
                    if error.code != "INDEX_NOT_READY":
                        raise
                    self.request_index(b.id, s)
                    defer_bond(b.id)
                    continue
                ready = bool(
                    b.required_index_generation
                    and b.required_index_generation == b.ready_index_generation
                )
                if automatic:
                    if ready and self.fresh(b, s, "automatic"):
                        regenerate.add((b.id, "automatic"))
                    else:
                        defer_bond(b.id)
                        continue
                if b.required_index_generation == b.ready_index_generation:
                    event.processed_at = utcnow()
            for bid, mode in sorted(regenerate, key=str):
                b = self.lock_bond(s, bid)
                if (
                    not b.required_index_generation
                    or b.required_index_generation != b.ready_index_generation
                ):
                    defer_bond(bid)
                    self.request_index(bid, s)
                    continue
                if automatic and mode == "manual":
                    mode = "automatic"
                if mode == "automatic" and not self.fresh(b, s, mode):
                    defer_bond(bid)
                    continue
                try:
                    m = self.manifest(bid, s, mode)
                except AppError as error:
                    # One bond's policy/data exception must not acknowledge its
                    # regeneration or roll back unrelated ready bonds.
                    defer_bond(bid)
                    if error.code == "INDEX_NOT_READY":
                        self.request_index(bid, s)
                    continue
                self._enqueue(s, self.identity(m), m)

    def download(self, document_id, format, historical=False):
        if format not in {"md", "html", "docx"}:
            raise AppError("INVALID_FORMAT", "不支援的文件格式。", 422)
        with Session(self.engine) as s:
            d = s.scalar(
                select(GeneratedDocument).where(
                    GeneratedDocument.id == UUID(str(document_id)),
                    GeneratedDocument.dataset == self.dataset,
                )
            )
            if not d or not d.published_refs:
                raise AppError("NOT_PUBLISHED", "此文件尚未發布。", 409)
            if not historical and (
                d.status != "published"
                or not self.is_current(d, s)
                or not self.fresh(s.get(Bond, d.bond_id), s, self.document_mode(d))
            ):
                raise AppError(
                    "DOCUMENT_STALE", "此文件已過期，請等待新版或使用歷史匯出。", 409
                )
            ref = d.published_refs.get(format)
            if not ref:
                raise AppError("ARTIFACT_MISSING", "正式檔案尚未就緒。", 409)
            path = safe_path(self.settings.resolved_data_dir, ref["path"])
            if (
                not path.is_file()
                or sha256(path.read_bytes()).hexdigest() != ref["sha256"]
            ):
                raise AppError("ARTIFACT_CORRUPTED", "正式檔案校驗失敗。", 409)
            if historical:
                from bond_agent.generation.render import render_artifacts

                refs = render_artifacts(
                    self.settings,
                    d,
                    "history/" + str(uuid4()),
                    "歷史版本・非目前有效文件",
                    utcnow(),
                )
                path = safe_path(self.settings.resolved_data_dir, refs[format]["path"])
            return path
