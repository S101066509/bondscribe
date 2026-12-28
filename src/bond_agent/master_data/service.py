"""Exact facts, independent credit levels and immutable history."""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.contracts import canonical as canonical_json
from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.freshness import CORE_GROUPS, fresh_checks, group_checks
from bond_agent.ingestion.storage import RawStore
from bond_agent.master_data.decimals import decimal_text
from bond_agent.master_data.evidence import references
from bond_agent.master_data.terms import TERMS, canonical_disclosures, terms_payload
from bond_agent.models import (
    AnswerCache,
    AuditEvent,
    Bond,
    ChangeOutbox,
    FactSnapshot,
    Issuer,
    RawFile,
)


def normalize(record):
    r = dict(record)
    try:
        r["coupon_rate_pct"] = decimal_text(r["coupon_rate_pct"], 0, 100)
        if r["currency"] not in {"USD", "EUR", "TWD"}:
            raise ValueError("currency")
        if date.fromisoformat(r["maturity_date"]) <= date.fromisoformat(
            r["issue_date"]
        ):
            raise ValueError("dates")
        if not r["bond_code"] or not r["issuer_code"] or not r["issuer_name"]:
            raise ValueError("identity")
        if not datetime.fromisoformat(r["effective_at"]).tzinfo:
            raise ValueError("timezone")
        if "market" in r:
            market = dict(r["market"])
            price = Decimal(market["price_per_100"])
            as_of = datetime.fromisoformat(market["as_of"])
            if (
                not price.is_finite()
                or price < 0
                or not as_of.tzinfo
                or market["currency"] != r["currency"]
            ):
                raise ValueError("market")
            market["price_per_100"] = decimal_text(market["price_per_100"], 0)
            market["as_of"] = as_of.astimezone(UTC).isoformat()
            if market.get("yield_pct") is not None:
                value = Decimal(market["yield_pct"])
                if not value.is_finite():
                    raise ValueError("yield")
                market["yield_pct"] = decimal_text(market["yield_pct"])
            r["market"] = market
        for k in TERMS:
            r[k]
        if "issuance_disclosures" in r:
            r["issuance_disclosures"] = canonical_disclosures(
                r["issuance_disclosures"], r["currency"]
            )
    except (KeyError, ValueError, InvalidOperation, TypeError) as e:
        raise AppError(
            "INVALID_FACT", "主資料缺欄位、數值單位或日期不合法。", 422
        ) from e
    return r


class MasterData:
    def __init__(self, engine, settings):
        self.engine, self.settings, self.dataset = engine, settings, settings.data_mode
        self.store = RawStore(engine, settings.resolved_data_dir)

    def import_json(self, data):
        import json

        from bond_agent.rag.limits import MAX_RAW_BYTES, require_budget

        require_budget("raw_bytes", len(data), MAX_RAW_BYTES)
        original = self.store.save(
            self.dataset,
            "master-input-file",
            "master-json",
            data,
            "application/json",
            evidence_kind="original_file",
        )
        try:
            records = json.loads(data, parse_float=Decimal)
        except (ValueError, UnicodeError) as error:
            raise AppError("INVALID_FACT", "匯入JSON不合法。", 422) from error
        records = records if isinstance(records, list) else [records]
        return [
            self.apply(record, input_file=original, input_index=i)
            for i, record in enumerate(records)
        ]

    def create(self, body, actor):
        from bond_agent.master_data.creation import create

        return create(self, body, actor)

    def prepare_terms_recheck(self, bond_id, verified_terms):
        from bond_agent.master_data.rechecking import prepare

        return prepare(self, bond_id, verified_terms)

    def confirm_terms_recheck(self, bond_id, verified_terms, expected, evidence):
        from bond_agent.master_data.rechecking import confirm

        return confirm(self, bond_id, verified_terms, expected, evidence)

    def prepare_terms_enrichment(self, bond_id, verified_terms):
        from bond_agent.master_data.enrichment import prepare

        return prepare(self, bond_id, verified_terms)

    def enrich_terms(
        self, verified_terms, context, input_file, input_index, evidence, fields
    ):
        from bond_agent.master_data.enrichment import apply

        return apply(
            self, verified_terms, context, input_file, input_index, evidence, fields
        )

    def apply(
        self,
        record,
        *,
        input_file=None,
        input_index=None,
        manual_context=None,
        creation_context=None,
        enrichment_context=None,
    ):
        if not isinstance(record, dict):
            raise AppError("INVALID_FACT", "主資料必須為物件。", 422)
        if self.dataset == "live" and record.get("synthetic"):
            raise AppError("DATASET_MISMATCH", "正式資料集不可匯入合成資料。", 409)
        external = (
            str(record.get("bond_code", "unknown"))
            + ":input-v2"
            + (":" + str(input_file.id) + ":" + str(input_index) if input_file else "")
        )
        raw = self.store.save(
            self.dataset,
            "manual"
            if manual_context or creation_context
            else "fixture"
            if record.get("synthetic")
            else "import",
            external,
            canonical_json(record).encode(),
            "application/json",
            evidence_kind="record_projection" if input_file else "original_record",
            input_raw_record_id=input_file.id if input_file else None,
            input_record_index=input_index,
        )
        r = normalize(record)
        sequence = int(r.get("sequence", 1))
        effective = datetime.fromisoformat(r["effective_at"])
        with Session(self.engine, expire_on_commit=False) as s, s.begin():
            operation = creation_context or manual_context
            action = "bond_created" if creation_context else "fact_corrected"
            if operation:
                from bond_agent.master_data.creation import previous_result

                s.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                    {"key": self.dataset + operation["request_id"]},
                )
                previous = previous_result(s, self.dataset, operation, action)
                if previous is not None:
                    operation["result"] = previous
                    return previous
            # All writers take issuer then bonds ordered by UUID, including publication.
            if creation_context and creation_context["issuer_id"] is not None:
                issuer = s.scalar(
                    select(Issuer)
                    .where(
                        Issuer.id == creation_context["issuer_id"],
                        Issuer.dataset == self.dataset,
                    )
                    .with_for_update()
                )
                if issuer is None:
                    raise AppError("NOT_FOUND", "找不到發行人。", 404)
                if (issuer.code, issuer.name, issuer.country) != (
                    r["issuer_code"],
                    r["issuer_name"],
                    r["issuer_country"],
                ):
                    raise AppError(
                        "ISSUER_CHANGED", "發行人資料已變更，請重新選擇。", 409
                    )
            else:
                inserted_issuer = s.scalar(
                    insert(Issuer)
                    .values(
                        dataset=self.dataset,
                        code=r["issuer_code"],
                        name=r["issuer_name"],
                        country=r["issuer_country"],
                        rating={},
                        rating_revision=0,
                        rating_sequence=0,
                    )
                    .on_conflict_do_nothing(index_elements=["dataset", "code"])
                    .returning(Issuer.id)
                )
                if creation_context and inserted_issuer is None:
                    raise AppError(
                        "ISSUER_EXISTS", "發行人代號已存在，請選擇既有發行人。", 409
                    )
                issuer = s.scalar(
                    select(Issuer)
                    .where(
                        Issuer.dataset == self.dataset, Issuer.code == r["issuer_code"]
                    )
                    .with_for_update()
                )
            country_provenance = r.get("issuer_country_provenance", {})
            if (
                isinstance(country_provenance, dict)
                and country_provenance.get("source") == "manual"
                and issuer.country != r["issuer_country"]
            ):
                raise AppError(
                    "COMPANY_MAPPING_CONFLICT",
                    "發行人權威國別已變更，與本次人工對照不同；未建立或覆寫債券資料。",
                    409,
                )
            inserted_bond = s.scalar(
                insert(Bond)
                .values(
                    dataset=self.dataset,
                    code=r["bond_code"],
                    issuer_id=issuer.id,
                    facts={},
                    terms_revision=0,
                    issue_ratings_revision=0,
                    issuer_ratings_revision=issuer.rating_revision,
                    sequences={},
                    provenance={},
                    required_index_generation=0,
                    ready_index_generation=0,
                )
                .on_conflict_do_nothing(index_elements=["dataset", "code"])
                .returning(Bond.id)
            )
            if creation_context and inserted_bond is None:
                raise AppError(
                    "BOND_EXISTS", "債券代號已存在；修改既有資料請使用更正操作。", 409
                )
            affected = list(
                s.scalars(
                    select(Bond)
                    .where(Bond.dataset == self.dataset, Bond.issuer_id == issuer.id)
                    .order_by(Bond.id)
                    .with_for_update()
                )
            )
            bond = next(b for b in affected if b.code == r["bond_code"])
            if enrichment_context:
                from bond_agent.master_data.enrichment import validate

                if not validate(self, s, bond, issuer, r, enrichment_context):
                    return self.get(bond.id, s)
            if manual_context:
                group = manual_context["group"]
                revision = (
                    issuer.rating_revision
                    if group == "issuer_rating"
                    else int(bond.provenance.get("market", {}).get("revision", 0))
                    if group == "market"
                    else getattr(
                        bond,
                        "terms_revision"
                        if group == "terms"
                        else "issue_ratings_revision",
                    )
                )
                current_sequence = (
                    issuer.rating_sequence
                    if group == "issuer_rating"
                    else bond.sequences.get(group, 0)
                )
                if (
                    revision != manual_context["expected_revision"]
                    or current_sequence != manual_context["expected_sequence"]
                ):
                    raise AppError(
                        "STALE_FACT", "資料版本已變更，請重新核對後提交。", 409
                    )
            event = r.get("event_type", "seed")
            groups = (
                ["terms", "issue_rating", "issuer_rating"]
                if event == "seed"
                else [event]
                if event in {"terms", "issue_rating", "issuer_rating"}
                else []
            )
            for group in groups:
                subject = issuer if group == "issuer_rating" else bond
                content = terms_payload(r) if group == "terms" else dict(r[group])
                before = (
                    terms_payload(bond.facts)
                    if group == "terms"
                    else issuer.rating
                    if group == "issuer_rating"
                    else bond.facts.get(group, {})
                )
                rev = (
                    issuer.rating_revision
                    if group == "issuer_rating"
                    else getattr(
                        bond,
                        "terms_revision"
                        if group == "terms"
                        else "issue_ratings_revision",
                    )
                )
                seq = (
                    issuer.rating_sequence
                    if group == "issuer_rating"
                    else bond.sequences.get(group, 0)
                )
                if group == "terms" and before.get("coupon_rate_pct") is not None:
                    before = {
                        **before,
                        "coupon_rate_pct": decimal_text(
                            before["coupon_rate_pct"], 0, 100
                        ),
                    }
                changed = content != before and sequence >= seq
                conflict = (
                    content != before
                    and sequence == seq
                    and seq > 0
                    and not r.get("corrected_event_id")
                    and not enrichment_context
                )
                if conflict:
                    raise AppError(
                        "FACT_CONFLICT", "相同來源次序包含不同內容，需人工核對。", 409
                    )
                if (
                    group == "terms"
                    and "issuance_disclosures" in before
                    and "issuance_disclosures" not in content
                    and sequence >= seq
                ):
                    raise AppError(
                        "TERMS_EXTENSION_REQUIRED",
                        "舊投影缺少已知歷史披露，未覆寫；請使用完整原文核對或管理更正。",
                        409,
                    )
                content_hash = digest(content)
                shared = (
                    s.scalar(
                        select(FactSnapshot).where(
                            FactSnapshot.dataset == self.dataset,
                            FactSnapshot.subject_id == subject.id,
                            FactSnapshot.group_name == group,
                            FactSnapshot.content_hash == content_hash,
                            FactSnapshot.sequence == sequence,
                        )
                    )
                    if group == "issuer_rating"
                    else None
                )
                if not shared:
                    s.execute(
                        insert(FactSnapshot)
                        .values(
                            dataset=self.dataset,
                            subject_id=subject.id,
                            group_name=group,
                            revision=rev + int(changed),
                            sequence=sequence,
                            content_hash=content_hash,
                            content=content,
                            raw_record_id=raw.id,
                            effective_at=effective,
                        )
                        .on_conflict_do_nothing(
                            index_elements=[
                                "dataset",
                                "subject_id",
                                "group_name",
                                "raw_record_id",
                            ]
                        )
                    )
                # Observation order is independent of content revision.
                if sequence >= seq:
                    if group == "issuer_rating":
                        issuer.rating_sequence = sequence
                        issuer.rating_checked_at = utcnow()
                    else:
                        bond.sequences = {**bond.sequences, group: sequence}
                        bond.checked_at_by_group = {
                            **bond.checked_at_by_group,
                            group: utcnow().isoformat(),
                        }
                if sequence >= seq:
                    observation = shared or s.scalar(
                        select(FactSnapshot).where(
                            FactSnapshot.dataset == self.dataset,
                            FactSnapshot.subject_id == subject.id,
                            FactSnapshot.group_name == group,
                            FactSnapshot.raw_record_id == raw.id,
                        )
                    )
                    for target in affected if group == "issuer_rating" else [bond]:
                        target.provenance = {
                            **target.provenance,
                            group: {
                                "source": raw.source,
                                "raw_record_id": str(raw.id),
                                "snapshot_id": str(observation.id),
                                "raw_sha256": raw.sha256,
                                "effective_at": r["effective_at"],
                                "source_published_at": r["effective_at"],
                            },
                        }
                if not changed:
                    continue
                if group == "issuer_rating":
                    issuer.rating = content
                    issuer.rating_revision = rev + 1
                    issuer.rating_sequence = sequence
                else:
                    bond.facts = (
                        {**bond.facts, **content}
                        if group == "terms"
                        else {**bond.facts, group: content}
                    )
                    setattr(
                        bond,
                        "terms_revision"
                        if group == "terms"
                        else "issue_ratings_revision",
                        rev + 1,
                    )
                    bond.sequences = {**bond.sequences, group: sequence}
                for target in affected if group == "issuer_rating" else [bond]:
                    target.provenance = {
                        **target.provenance,
                        group: {
                            "snapshot_id": str(observation.id),
                            "raw_sha256": raw.sha256,
                            "source": raw.source,
                            "raw_record_id": str(raw.id),
                            "effective_at": r["effective_at"],
                            "source_published_at": r["effective_at"],
                        },
                    }
                    if group == "issuer_rating":
                        target.issuer_ratings_revision = rev + 1
                    key = digest(
                        [self.dataset, str(subject.id), group, rev + 1, content_hash]
                    )
                    s.execute(
                        insert(ChangeOutbox)
                        .values(
                            dataset=self.dataset,
                            event_key=digest([key, str(target.id)]),
                            bond_id=target.id,
                            event_type=group,
                            payload={
                                "old_revision": rev,
                                "new_revision": rev + 1,
                                "raw_record_id": str(raw.id),
                            },
                        )
                        .on_conflict_do_nothing(index_elements=["dataset", "event_key"])
                    )
            # A newly discovered bond can share an already-known issuer rating.
            issuer_snapshot = s.scalar(
                select(FactSnapshot)
                .where(
                    FactSnapshot.dataset == self.dataset,
                    FactSnapshot.subject_id == issuer.id,
                    FactSnapshot.group_name == "issuer_rating",
                    FactSnapshot.content_hash == digest(issuer.rating),
                    FactSnapshot.revision == issuer.rating_revision,
                )
                .order_by(FactSnapshot.sequence.desc(), FactSnapshot.observed_at.desc())
                .limit(1)
            )
            if issuer_snapshot:
                for target in affected:
                    target.provenance = {
                        **target.provenance,
                        "issuer_rating": {
                            "snapshot_id": str(issuer_snapshot.id),
                            "raw_sha256": s.get(
                                RawFile, issuer_snapshot.raw_record_id
                            ).sha256,
                            "source": s.get(
                                RawFile, issuer_snapshot.raw_record_id
                            ).source,
                            "raw_record_id": str(issuer_snapshot.raw_record_id),
                            "effective_at": issuer_snapshot.effective_at.isoformat(),
                            "source_published_at": issuer_snapshot.effective_at.isoformat(),
                        },
                    }
            # Never replace current provenance with a late record.
            if sequence >= max(bond.sequences.values(), default=0):
                bond.provenance = {
                    **bond.provenance,
                    "source": raw.source,
                    "raw_record_id": str(raw.id),
                    "effective_at": r["effective_at"],
                    "source_published_at": r["effective_at"],
                }
            if (
                "market" in r
                and event in {"seed", "market"}
                and self._apply_market(
                    s,
                    bond,
                    r["market"],
                    raw,
                    sequence,
                    effective,
                    r.get("market_corrects_snapshot_id"),
                )
            ):
                bond.checked_at_by_group = {
                    **bond.checked_at_by_group,
                    "market": utcnow().isoformat(),
                }
            for target in affected:
                checks = group_checks(target, issuer)
                target.last_checked_at = (
                    min(datetime.fromisoformat(checks[g]) for g in CORE_GROUPS)
                    if all(checks.get(g) for g in CORE_GROUPS)
                    else None
                )
            s.flush()
            bond_id = bond.id
            if operation:
                group = "terms" if creation_context else manual_context["group"]
                snapshot = s.scalar(
                    select(FactSnapshot).where(
                        FactSnapshot.dataset == self.dataset,
                        FactSnapshot.subject_id
                        == (issuer.id if group == "issuer_rating" else bond.id),
                        FactSnapshot.group_name == group,
                        FactSnapshot.raw_record_id == raw.id,
                    )
                )
                if snapshot is None:
                    raise AppError("INVALID_CORRECTION", "更正未形成有效快照。", 409)
                result = {
                    "status": "created" if creation_context else "applied",
                    "bond_id": str(bond.id),
                    "snapshot_id": str(snapshot.id),
                    "revision": snapshot.revision,
                    "group": group,
                    "source": "manual",
                }
                if creation_context:
                    result.update(
                        issuer_id=str(issuer.id),
                        next_steps=[
                            "債券主資料已建立；請匯入適用原文，完成索引及自動檢核後提供產品說明書。"
                        ],
                    )
                s.add(
                    AuditEvent(
                        dataset=self.dataset,
                        actor_id=operation["actor"].actor_id,
                        action=action,
                        subject=operation["request_id"],
                        detail={
                            "payload_hash": operation["payload_hash"],
                            "reason": operation["reason"],
                            "result": result,
                        },
                    )
                )
                operation["result"] = result
        return self.get(bond_id)

    def _apply_market(
        self, session, bond, market, raw, sequence, effective, correction_id=None
    ):
        current = bond.facts.get("market", {})
        previous = bond.provenance.get("market", {})
        as_of = datetime.fromisoformat(market["as_of"])
        old_time = datetime.fromisoformat(current["as_of"]) if current else None
        watermark = bond.sequences.get("market", 0)
        content_hash = digest(market)
        existing = session.scalar(
            select(FactSnapshot).where(
                FactSnapshot.dataset == self.dataset,
                FactSnapshot.subject_id == bond.id,
                FactSnapshot.group_name == "market",
                FactSnapshot.raw_record_id == raw.id,
            )
        )
        if existing and (not correction_id or existing.raw_record_id == raw.id):
            if session.get(RawFile, existing.raw_record_id).source != raw.source:
                raise AppError(
                    "MARKET_SOURCE_CONFLICT", "相同行情觀察的來源不符。", 409
                )
            return str(existing.id) == previous.get("snapshot_id")
        if old_time and (
            as_of < old_time or (as_of == old_time and sequence < watermark)
        ):
            return False
        if (
            old_time
            and as_of == old_time
            and sequence == watermark
            and previous.get("content_hash") != content_hash
        ):
            raise AppError(
                "MARKET_CONFLICT", "同來源觀察時間及次序的行情內容不同，未套用。", 409
            )
        if correction_id:
            try:
                corrected = UUID(str(correction_id))
            except (ValueError, TypeError) as error:
                raise AppError(
                    "INVALID_MARKET_CORRECTION", "行情更正參照不合法。", 422
                ) from error
            original = session.get(FactSnapshot, corrected)
            if (
                not original
                or str(corrected) != previous.get("snapshot_id")
                or original.dataset != self.dataset
                or original.subject_id != bond.id
                or original.group_name != "market"
                or sequence <= watermark
                or session.get(RawFile, original.raw_record_id).source != raw.source
            ):
                raise AppError(
                    "INVALID_MARKET_CORRECTION",
                    "行情更正須參照目前同來源快照並提供較高次序。",
                    409,
                )
        changed = (
            previous.get("content_hash") != content_hash
            or previous.get("source") != raw.source
        )
        revision = int(previous.get("revision", 0)) + int(changed)
        snapshot = FactSnapshot(
            dataset=self.dataset,
            subject_id=bond.id,
            group_name="market",
            revision=revision,
            sequence=sequence,
            content_hash=content_hash,
            content=market,
            raw_record_id=raw.id,
            effective_at=as_of,
        )
        session.add(snapshot)
        session.flush()
        bond.facts = {**bond.facts, "market": market}
        bond.sequences = {**bond.sequences, "market": sequence}
        bond.provenance = {
            **bond.provenance,
            "market": {
                "source": raw.source,
                "raw_record_id": str(raw.id),
                "snapshot_id": str(snapshot.id),
                "correction_of_snapshot_id": str(correction_id)
                if correction_id
                else None,
                "content_hash": content_hash,
                "as_of": market["as_of"],
                "effective_at": effective.isoformat(),
                "source_published_at": market["as_of"],
                "revision": revision,
            },
        }
        if self.settings.document_publication_mode == "automatic":
            session.execute(
                insert(ChangeOutbox)
                .values(
                    dataset=self.dataset,
                    bond_id=bond.id,
                    event_type="market",
                    event_key=digest([str(bond.id), "market", str(snapshot.id)]),
                    payload={"market_snapshot_id": str(snapshot.id)},
                )
                .on_conflict_do_nothing(index_elements=["dataset", "event_key"])
            )
        # Core document identities exclude market, but related answer caches do not
        # get to retain a quote/source pair from an earlier snapshot.
        session.execute(
            delete(AnswerCache).where(
                AnswerCache.dataset == self.dataset,
                AnswerCache.result["bond_id"].astext == str(bond.id),
            )
        )
        return True

    def _view(self, bond, issuer, session):
        from bond_agent.generation.completeness import product_completeness

        facts = {
            **bond.facts,
            "issuer_name": issuer.name,
            "issuer_country": issuer.country,
            "issuer_rating": issuer.rating,
        }
        evidence = (
            session.get(RawFile, UUID(bond.provenance["terms"]["raw_record_id"]))
            if bond.provenance.get("terms", {}).get("raw_record_id")
            else None
        )
        precision_verified = bool(
            evidence
            and evidence.evidence_kind in {"original_record", "record_projection"}
        )
        identity = {
            "bond_id": str(bond.id),
            "dataset": bond.dataset,
            "terms_revision": bond.terms_revision,
            "issue_ratings_revision": bond.issue_ratings_revision,
            "issuer_ratings_revision": issuer.rating_revision,
        }
        checks = group_checks(bond, issuer)
        fresh = fresh_checks(
            checks, CORE_GROUPS, self.settings.source_freshness_seconds
        )
        return {
            "id": str(bond.id),
            "bond_code": bond.code,
            "issuer_id": str(issuer.id),
            "facts": facts,
            "completeness": product_completeness(facts),
            "fact_references": references(session, bond, issuer),
            "precision_verified": precision_verified,
            "data_warnings": []
            if precision_verified
            else [
                {
                    "code": "ORIGINAL_INPUT_REQUIRED",
                    "field": "coupon_rate_pct",
                    "message": "舊證據無法確認票息原始精度，請重新匯入原始資料。",
                }
            ],
            **{k: v for k, v in identity.items() if k not in {"bond_id", "dataset"}},
            "dataset": bond.dataset,
            "synthetic": bond.dataset == "demo",
            "provenance": bond.provenance,
            "last_checked_at": min(
                datetime.fromisoformat(checks[group]) for group in CORE_GROUPS
            )
            if all(checks.get(group) for group in CORE_GROUPS)
            else None,
            "freshness": "fresh" if fresh else "stale",
            "freshness_reason": None
            if fresh
            else "check_expired"
            if all(checks.get(g) for g in CORE_GROUPS)
            else "data_missing",
            "checked_at_by_group": checks,
            "required_index_generation": bond.required_index_generation,
            "ready_index_generation": bond.ready_index_generation,
            "market_snapshot_id": bond.provenance.get("market", {}).get("snapshot_id"),
            "market_content_hash": bond.provenance.get("market", {}).get(
                "content_hash"
            ),
            "manifest_hash": digest(identity),
        }

    def get(self, bond_id, session=None):
        if session is None:
            with (
                self.engine.connect().execution_options(
                    isolation_level="REPEATABLE READ"
                ) as connection,
                connection.begin(),
                Session(connection) as snapshot_session,
            ):
                return self.get(bond_id, snapshot_session)
        s = session
        try:
            identifier = UUID(str(bond_id))
        except ValueError as e:
            raise AppError("NOT_FOUND", "找不到債券。", 404) from e
        bond = s.scalar(
            select(Bond).where(Bond.dataset == self.dataset, Bond.id == identifier)
        )
        if not bond:
            raise AppError("NOT_FOUND", "找不到債券。", 404)
        return self._view(bond, s.get(Issuer, bond.issuer_id), s)

    def list_bonds(self, *, offset=0, limit=None):
        if type(offset) is not int or not 0 <= offset <= 1000000 or (
            limit is not None and (type(limit) is not int or not 1 <= limit <= 100)
        ):
            raise AppError("INVALID_PAGE", "債券分頁須offset介於0至1000000，limit介於1至100。", 422)
        query = select(Bond).where(Bond.dataset == self.dataset).order_by(Bond.code, Bond.id).offset(offset)
        if limit is not None:
            query = query.limit(limit)
        with (
            self.engine.connect().execution_options(
                isolation_level="REPEATABLE READ"
            ) as connection,
            connection.begin(),
            Session(connection) as s,
        ):
            return [
                self._view(b, s.get(Issuer, b.issuer_id), s)
                for b in s.scalars(query)
            ]
