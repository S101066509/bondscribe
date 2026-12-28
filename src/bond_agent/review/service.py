"""One durable human decision per immutable document, with a final publication gate."""

import re
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.generation.identity import assert_execution
from bond_agent.generation.policies import (
    DIRECT_TRANSLATION_PROFILE,
    DOCUMENT_VALIDATOR,
    FULL_PRODUCT_PROFILE,
)
from bond_agent.generation.product_fields import (
    SOURCE_NUMBER_PATTERN,
    source_numeric_literal_in_quote,
)
from bond_agent.generation.quote_spans import verbatim_spans
from bond_agent.generation.render import (
    AUTOMATIC_DISCLOSURE,
    DISCLOSURE,
    FULL_PRODUCT_DISCLOSURE,
    render_artifacts,
)
from bond_agent.ingestion.storage import safe_path
from bond_agent.models import AuditEvent, GeneratedDocument, Job, ReviewRecord
from bond_agent.platform.jobs import wake_review_jobs
from bond_agent.retrieval.grounding import (
    GROUNDING_VERSION,
    direct_verification,
    mock_verification,
    selected_subject,
    verify_financial_classification,
    verify_grounding,
)
from bond_agent.retrieval.query import FACT_SPECS, validate_answer
from bond_agent.review.financial_numbers import contains_unbound_financial_number
from bond_agent.versioning.documents import DocumentService

SOURCE_NUMBER_SLOT = re.compile(r"\{\{number:(N[1-9][0-9]*)\}\}")
FACT_SLOT = re.compile(r"\{\{fact:([a-z_]+)\}\}")


FREQUENCY_PHRASE = re.compile(r"(每半年|每年|每季|每月)(?:支付|付息)一次")
FREQUENCY_VALUES = {"每年": 1, "每半年": 2, "每季": 4, "每月": 12}


def _bind_frequency_phrase(template, facts, refs):
    # An unannounced quantity never gains a reference through normalization.
    if "payment_frequency" not in refs or "{{fact:payment_frequency}}" not in template:
        return template
    def replace(match):
        value = facts.get("payment_frequency")
        prefix = template[max(0, match.start() - 5):match.start()]
        if any(word in prefix for word in ("不", "非", "無", "未")):
            return match[0]
        if type(value) is not int or value != FREQUENCY_VALUES[match[1]]:
            raise AppError("FACT_BINDING_MISMATCH", "付息文字與已核對的付息頻率不符。", 422)
        return "{{fact:payment_frequency}}"
    return FREQUENCY_PHRASE.sub(replace, template)


FULL_FACT_PREFIXES = {
    "coupon_rate_pct": ("票息率為", "票面利率為", "票息為", "票面利率：", "票息率："),
    "issue_date": ("發行日期為", "發行日為", "發行日期：", "發行日："),
    "maturity_date": ("到期日期為", "到期日為", "到期日期：", "到期日："),
    "payment_frequency": ("利息支付頻率為", "付息頻率為", "利息"),
    "day_count": ("計息基準採用", "計息基準為", "計息基礎採用", "計息基礎為", "計息日數基準為"),
}


def _normalize_full_template(template, facts, refs):
    template = _bind_frequency_phrase(template, facts, refs)
    frequency_slot = re.escape("{{fact:payment_frequency}}")
    template = re.sub(frequency_slot + r"\s*，?\s*(?:即|亦即|也就是)\s*" + frequency_slot, "{{fact:payment_frequency}}", template)
    for field, prefixes in FULL_FACT_PREFIXES.items():
        if field not in refs:
            continue
        slot = "{{fact:" + field + "}}"
        template = re.sub("(?:" + "|".join(map(re.escape, prefixes)) + r")\s*" + re.escape(slot), slot, template)
    if "coupon_rate_pct" in refs:
        template = re.sub(re.escape("{{fact:coupon_rate_pct}}") + r"\s*[%％]+", "{{fact:coupon_rate_pct}}", template)
    return template


def bind_section(section, facts, evidence=None, *, full_product=False, inventory=None):
    """Only server-controlled fields can introduce numeric values into prose."""
    template = section.get("template_text", section["text"])
    refs = section.get("fact_refs", [])
    model_template = section.get("model_template_text", template)
    normalized = _normalize_full_template(model_template, facts, refs) if full_product else template
    if "model_template_text" in section and normalized != template:
        raise AppError("FACT_BINDING_MISMATCH", "原始模型文字與受控付息綁定不一致。", 422)
    template = normalized
    fields = FACT_SLOT.findall(template)
    if not set(refs) <= set(FACT_SPECS) or not set(refs) <= set(facts):
        raise AppError("UNKNOWN_FACT", "敘述含未知事實欄位。", 422)
    if set(fields) != set(refs):
        raise AppError(
            "FACT_BINDING_MISMATCH", "事實參照必須對應敘述中的欄位位置。", 422
        )
    source_values = {}
    source_refs = SOURCE_NUMBER_SLOT.findall(template)
    bindings = section.get("source_numbers", [])
    verified_bindings = []
    sources = {item["id"]: item["text"] for item in (evidence or [])}
    if full_product and any("inventory_profile" in item for item in bindings):
        from bond_agent.generation.number_inventory import build_inventory
        if inventory is None:
            inventory = {item["ref"]: item for item in build_inventory(evidence or [])}
    for binding in bindings:
        ref, value, quote, source_ref = (binding.get(key) for key in ("ref", "value", "quote", "source_ref"))
        inventory_binding = full_product and "inventory_profile" in binding
        if inventory_binding:
            from bond_agent.generation.number_inventory import require_inventory_binding
            require_inventory_binding(binding, evidence or [], inventory=inventory)
            # A server span is already canonical; retain the historical binder's
            # paired model_quote/span shape without accepting model-authored data.
            binding = {**binding, "model_quote": quote}
        if (
            not all(isinstance(v, str) and v.strip() for v in (ref, value, quote, source_ref))
            or ref in source_values
            or source_ref not in section.get("evidence_chunk_ids", [])
            or source_ref not in sources
            or (not inventory_binding and re.fullmatch(SOURCE_NUMBER_PATTERN, value) is None)
        ):
            raise AppError("SOURCE_NUMBER_BINDING_MISMATCH", "條款數值須逐字對應本節引用原文與完整條件。", 422)
        model_quote = binding.get("model_quote", quote)
        matches = verbatim_spans(model_quote, sources[source_ref])
        # Check the numeric lexeme in the full immutable source, not a cropped
        # quotation that could hide its sign or thousands/date prefix. An
        # ambiguous repeated quotation must not select a favorable occurrence.
        if not matches or any(not source_numeric_literal_in_quote(
            value, sources[source_ref], bounds=(match["start"], match["end"]),
        ) for match in matches):
            raise AppError("SOURCE_NUMBER_BINDING_MISMATCH", "條款數值須逐字對應本節引用原文與完整條件。", 422)
        matched = matches[0]
        span = {"start": matched["start"], "end": matched["end"]}
        if ("model_quote" in binding or "source_quote_span" in binding) and (
            binding.get("model_quote") != model_quote or quote != matched["quote"] or binding.get("source_quote_span") != span
        ):
            raise AppError("SOURCE_NUMBER_BINDING_MISMATCH", "已存數值引用與不可變原文位置不一致。", 422)
        verified_bindings.append({**binding, "quote": matched["quote"], "model_quote": model_quote, "source_quote_span": span})
        source_values[ref] = value
    if set(source_refs) != set(source_values):
        raise AppError("SOURCE_NUMBER_BINDING_MISMATCH", "條款數值位置與引用資料不一致。", 422)
    unbound = SOURCE_NUMBER_SLOT.sub("", FACT_SLOT.sub("", template)) + section["title"]
    if (
        re.search(r"[0-9０-９]", unbound)
        or "{{" in unbound
        or "}}" in unbound
        or contains_unbound_financial_number(unbound)
    ):
        raise AppError(
            "UNBOUND_FACT_VALUE",
            "敘述數值須使用指定事實欄位；原文條件請核對引用。",
            422,
        )

    def render(match):
        field = match[1]
        value = facts[field]
        if field in {"issue_rating", "issuer_rating"}:
            value = value.get("rating") if isinstance(value, dict) else None
        elif field == "market":
            # Core documents intentionally exclude volatile market dependencies.
            raise AppError("UNKNOWN_FACT", "核心研究摘要不包含行情敘述。", 422)
        if value is None:
            raise AppError("MISSING_FACT", "指定事實尚未取得。", 422)
        return FACT_SPECS[field][1].format(value).rstrip("。")

    text = SOURCE_NUMBER_SLOT.sub(lambda match: source_values[match[1]], FACT_SLOT.sub(render, template))
    if "template_text" in section and text != section["text"]:
        raise AppError("FACT_BINDING_MISMATCH", "敘述與綁定欄位不一致。", 422)
    result = {**section, "template_text": template, "text": text}
    if "source_numbers" in section:
        result["source_numbers"] = verified_bindings
    if model_template != template:
        result["model_template_text"] = model_template
    return result


_CONFLICTING_ACTUAL_DAY_COUNT = re.compile(r"\b(?:actual|act)\s*/\s*(?:360|365)\b", re.IGNORECASE)
_FLOATING_SERIES_QUALIFIER = re.compile(r"(?:浮動利率|浮息|floating[\s-]*rate)", re.IGNORECASE)
_SENTENCE_SPLIT = re.compile(r"[。！？\n;；]+")


def _check_direct_day_count_conflict(section, facts):
    """Reject unqualified Actual/360 or Actual/365 claims on fixed-rate 30/360 bonds."""
    if not isinstance(facts, dict):
        return
    coupon_type = str(facts.get("coupon_type") or "").strip().lower()
    day_count = re.sub(r"\s+", "", str(facts.get("day_count") or "")).lower()
    if coupon_type != "fixed" or day_count != "30/360":
        return
    combined = f"{section.get('title', '')}\n{section.get('text', '')}"
    for sentence in _SENTENCE_SPLIT.split(combined):
        match = _CONFLICTING_ACTUAL_DAY_COUNT.search(sentence)
        if match and not _FLOATING_SERIES_QUALIFIER.search(sentence):
            raise AppError(
                "FINANCIAL_FACT_CONFLICT",
                "敘述中的計息日數慣例與本固定利率債券已核對之 30/360 矛盾，已撤回該內容。",
                422,
                {
                    "reason": "day_count_conflict",
                    "expected": "30/360",
                    "found": match.group(0),
                    "sentence": sentence.strip()[:200],
                },
            )


def validate_content(
    content, snapshot, evidence, model=None, publication_mode="manual", *, check_source_coverage=True
):
    errors, proofs = [], []
    direct_mode = (
        publication_mode == "automatic"
        and content.get("report_profile") == DIRECT_TRANSLATION_PROFILE
    )
    inventory = None
    if publication_mode == "automatic" and content.get("report_profile") == FULL_PRODUCT_PROFILE:
        from bond_agent.generation.number_inventory import build_inventory
        inventory = {item["ref"]: item for item in build_inventory(evidence)}
    try:
        subject = selected_subject(snapshot)
    except AppError as error:
        subject = None
        errors.append({"code": error.code})
    allowed = {e["id"] for e in evidence}
    if (
        content.get("bond_code") != snapshot["bond_code"]
        or content.get("facts") != snapshot["facts"]
    ):
        errors.append({"code": "FACT_MISMATCH"})
    disclosure = (
        FULL_PRODUCT_DISCLOSURE
        if publication_mode == "automatic"
        and content.get("report_profile") in {FULL_PRODUCT_PROFILE, DIRECT_TRANSLATION_PROFILE}
        else AUTOMATIC_DISCLOSURE
        if publication_mode == "automatic"
        else DISCLOSURE
    )
    minimum = 1 if publication_mode == "automatic" else 3
    if (
        len(content.get("sections", [])) < minimum
        or content.get("disclosure") != disclosure
    ):
        errors.append({"code": "REQUIRED_SECTION_MISSING"})
    summary = content.get("screen_summary")
    if summary is not None and (
        not isinstance(summary, list)
        or not 1 <= len(summary) <= 3
        or any(
            item not in content.get("sections", [])
            and not (
                item.get("projection") in {"heading", "excerpt"}
                and any(
                    item.get("title") == section.get("title")
                    and item.get("evidence_chunk_ids") == section.get("evidence_chunk_ids")
                    for section in content.get("sections", [])
                )
            )
            for item in summary
        )
    ):
        errors.append({"code": "SUMMARY_PROJECTION_MISMATCH"})
    if check_source_coverage and publication_mode == "automatic" and content.get("report_profile") == FULL_PRODUCT_PROFILE:
        from bond_agent.generation.omission_units import require_full_omission_proofs

        try:
            require_full_omission_proofs(content, evidence, subject)
        except AppError as error:
            errors.append({"code": error.code})
    for section_index, section in enumerate(content.get("sections", []), 1):
        ids = section.get("evidence_chunk_ids", [])
        if not ids or not set(ids) <= allowed:
            errors.append(
                {"code": "UNKNOWN_CITATION", "section": section.get("title", "")}
            )
            continue
        if direct_mode:
            if not str(section.get("title", "")).strip() or not str(section.get("text", "")).strip():
                errors.append(
                    {"code": "REQUIRED_SECTION_MISSING", "section": section.get("title", "")}
                )
                continue
            cited = [e for e in evidence if e["id"] in ids]
            answer = (
                section["title"]
                + "\n"
                + section["text"]
                + " "
                + "".join("[" + e["id"] + "]" for e in cited)
            )
            try:
                fin_check = verify_financial_classification(answer, cited, subject=subject)
                _check_direct_day_count_conflict(section, snapshot.get("facts"))
                proof = direct_verification(subject, fin_check, section, cited)
                proofs.append(
                    {
                        **proof,
                        "section_index": section_index,
                        "section": section.get("title", ""),
                    }
                )
            except AppError as error:
                entry = {
                    "code": error.code,
                    "section_index": section_index,
                    "section": section.get("title", ""),
                }
                if error.code in {
                    "FINANCIAL_FACT_CONFLICT",
                    "FINANCIAL_FIELD_UNVERIFIED",
                    "FINANCIAL_CLASSIFICATION_UNCLEAR",
                }:
                    entry.update(message=error.message, details=error.details)
                errors.append(entry)
            continue
        try:
            if inventory is not None and any("inventory_profile" not in item for item in section.get("source_numbers", [])):
                raise AppError("SOURCE_NUMBER_BINDING_MISMATCH", "新版數值須由原文清單綁定。", 422)
            bound = bind_section(section, snapshot["facts"], evidence=evidence, full_product=publication_mode == "automatic" and content.get("report_profile") == FULL_PRODUCT_PROFILE,
                                 inventory=inventory)
            if bound["text"] != section["text"]:
                raise AppError("FACT_BINDING_MISMATCH", "敘述欄位尚未完成綁定。", 422)
            cited = [e for e in evidence if e["id"] in ids]
            fact_evidence = [
                {
                    "id": "fact:" + field,
                    "text": FACT_SPECS[field][1].format(
                        snapshot["facts"][field].get("rating")
                        if isinstance(snapshot["facts"][field], dict)
                        else snapshot["facts"][field]
                    ),
                }
                for field in section.get("fact_refs", [])
            ]
            support = cited + fact_evidence
            answer = (
                section["title"]
                + "\n"
                + section["text"]
                + " "
                + "".join("[" + e["id"] + "]" for e in support)
            )
            validate_answer(
                answer,
                support,
                {k: snapshot["facts"][k] for k in section.get("fact_refs", [])},
            )
            if model is None:
                raise AppError("GROUNDING_REQUIRED", "尚未核對敘述與原文。", 422)
            if model.settings.llm_mode == "live":
                proof = verify_grounding(answer, support, model, subject=subject, source_selection=publication_mode == "automatic" and content.get("report_profile") == FULL_PRODUCT_PROFILE)
            else:
                proof = mock_verification(subject, verify_financial_classification(answer, support, subject=subject))
            proofs.append(
                {
                    **proof,
                    "section_index": section_index,
                    "section": section.get("title", ""),
                }
            )
        except AppError as error:
            if error.code == "GROUNDING_UNAVAILABLE" and error.details.get("retryable"):
                raise AppError(
                    "MODEL_UNAVAILABLE", "文件來源核對模型暫時無法連線。", 503
                ) from error
            entry = {
                    "code": error.code,
                    "section_index": section_index,
                    "section": section.get("title", ""),
                }
            if error.code in {"FINANCIAL_FACT_CONFLICT", "FINANCIAL_FIELD_UNVERIFIED", "FINANCIAL_CLASSIFICATION_UNCLEAR"}:
                entry.update(message=error.message, details=error.details)
            errors.append(entry)
    return {
        "passed": not errors,
        "errors": errors,
        "warnings": [
            "模型接地核對不是形式化證明，使用時可開啟來源核對條件與適用性。"
            if publication_mode == "automatic"
            else "模型接地核對不是形式化證明，仍須人工覆核原文與事實。"
        ],
        "checked_fields": list(snapshot["facts"]),
        "validator_version": DOCUMENT_VALIDATOR,
        "grounding_policy": GROUNDING_VERSION,
        "subject_hash": digest(subject) if subject else None,
        "claim_evidence": proofs,
    }


class ReviewService:
    def __init__(self, engine, settings):
        self.engine, self.settings = engine, settings
        self.documents = DocumentService(engine, settings)

    def submit(self, document_id, body, actor):
        if (
            actor.role not in {"reviewer", "admin"}
            or actor.dataset != self.settings.data_mode
        ):
            raise AppError("FORBIDDEN", "需要覆核權限。", 403)
        if body.action == "reject" and not body.comment.strip():
            raise AppError("COMMENT_REQUIRED", "退回時須填寫原因。", 422)
        with Session(self.engine) as s, s.begin():
            doc = s.scalar(
                select(GeneratedDocument).where(
                    GeneratedDocument.id == UUID(str(document_id)),
                    GeneratedDocument.dataset == actor.dataset,
                )
            )
            if not doc:
                raise AppError("NOT_FOUND", "找不到文件。", 404)
            b = self.documents.lock_bond(s, doc.bond_id)
            doc = s.scalar(
                select(GeneratedDocument)
                .where(GeneratedDocument.id == doc.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            old = s.get(ReviewRecord, body.decision_id)
            if old:
                if (
                    old.document_id != doc.id
                    or old.reviewer_id != actor.actor_id
                    or [old.action, old.comment, old.manifest_hash, old.content_hash]
                    != [
                        body.action,
                        body.comment,
                        body.expected_manifest_hash,
                        body.expected_content_hash,
                    ]
                ):
                    raise AppError(
                        "IDEMPOTENCY_CONFLICT", "同一決定識別的內容不同。", 409
                    )
                wake_review_jobs(s, actor.dataset, doc.job_id)
                return {"status": "accepted", "decision_id": str(old.id)}
            job = s.get(Job, doc.job_id)
            if (
                self.settings.document_publication_mode == "automatic"
                or self.documents.document_mode(doc) == "automatic"
                or (job is not None and job.payload.get("publication_mode") == "automatic")
            ):
                raise AppError(
                    "AUTOMATIC_WORKFLOW",
                    "本專案由系統自動處理與發布，不接受新的人工核准或退回。",
                    409,
                )
            if not self.documents.is_current(doc, s) or not self.documents.fresh(
                b, s, self.documents.document_mode(doc)
            ):
                raise AppError(
                    "STALE_DRAFT", "資料已更新或核對逾期，請等待新版草稿。", 409
                )
            if doc.status != "review_required" or s.scalar(
                select(ReviewRecord).where(ReviewRecord.document_id == doc.id)
            ):
                raise AppError("REVIEW_ALREADY_DECIDED", "此稿件已處理。", 409)
            if (
                doc.manifest_hash != body.expected_manifest_hash
                or doc.content_hash != body.expected_content_hash
                or digest(doc.content) != doc.content_hash
            ):
                raise AppError(
                    "CONTENT_MISMATCH", "畫面內容或版本不符，請重新整理。", 409
                )
            if not doc.validation.get("passed") or (
                body.action == "approve"
                and doc.validation.get("validator_version") != DOCUMENT_VALIDATOR
            ):
                raise AppError("VALIDATION_FAILED", "此草稿未通過自動檢核。", 409)
            if body.action == "approve":
                assert_execution(s.get(Job, doc.job_id), self.settings, document=doc)
            decision = ReviewRecord(
                id=body.decision_id,
                document_id=doc.id,
                dataset=actor.dataset,
                reviewer_id=actor.actor_id,
                action=body.action,
                comment=body.comment,
                manifest_hash=doc.manifest_hash,
                content_hash=doc.content_hash,
            )
            s.add(decision)
            s.flush()
            wake_review_jobs(s, actor.dataset, doc.job_id)
            s.add(
                AuditEvent(
                    dataset=actor.dataset,
                    actor_id=actor.actor_id,
                    action="review_" + body.action,
                    subject=str(doc.id),
                    detail={"decision_id": str(body.decision_id)},
                )
            )
            return {"status": "accepted", "decision_id": str(body.decision_id)}

    def apply(self, document_id, decision_id):
        with Session(self.engine) as s:
            doc = s.get(GeneratedDocument, UUID(str(document_id)))
            decision = s.get(ReviewRecord, UUID(str(decision_id)))
            if (
                not doc
                or doc.dataset != self.settings.data_mode
                or not decision
                or decision.document_id != doc.id
            ):
                raise AppError("INVALID_DECISION", "覆核決定不適用此稿件。", 409)
            if decision.applied_at:
                return doc.status
            if decision.action == "approve":
                assert_execution(s.get(Job, doc.job_id), self.settings, document=doc)
            if (
                decision.action == "approve"
                and doc.validation.get("validator_version") != DOCUMENT_VALIDATOR
            ):
                raise AppError("VALIDATION_FAILED", "舊草稿需以新版驗證重新產稿。", 409)
            if (
                digest(doc.content) != decision.content_hash
                or doc.manifest_hash != decision.manifest_hash
            ):
                raise AppError("CONTENT_MISMATCH", "核准內容校驗失敗。", 409)
            if decision.action == "approve":
                if not self.documents.is_current(doc, s) or not self.documents.fresh(
                    s.get(
                        __import__("bond_agent.models", fromlist=["Bond"]).Bond,
                        doc.bond_id,
                    ),
                    s,
                    self.documents.document_mode(doc),
                ):
                    raise AppError("STALE_DRAFT", "來源已更新或逾期。", 409)
                if doc.prepared_refs:
                    refs = doc.prepared_refs
                    for ref in refs.values():
                        p = safe_path(self.settings.resolved_data_dir, ref["path"])
                        if (
                            not p.is_file()
                            or sha256(p.read_bytes()).hexdigest() != ref["sha256"]
                        ):
                            raise AppError(
                                "ARTIFACT_CORRUPTED", "已準備的正式檔案校驗失敗。", 409
                            )
                else:
                    refs = render_artifacts(
                        self.settings,
                        doc,
                        "published/" + str(decision.id),
                        "已核准",
                        decision.created_at,
                    )
            else:
                refs = {}
        # Save prepared refs separately; they remain inaccessible to formal downloads until commit below.
        if refs:
            with Session(self.engine) as s, s.begin():
                s.get(GeneratedDocument, doc.id).prepared_refs = refs
        with Session(self.engine) as s, s.begin():
            b = self.documents.lock_bond(s, doc.bond_id)
            doc = s.scalar(
                select(GeneratedDocument)
                .where(GeneratedDocument.id == doc.id)
                .with_for_update()
            )
            decision = s.get(ReviewRecord, decision.id)
            if decision.applied_at:
                return doc.status
            if decision.action == "approve":
                assert_execution(s.get(Job, doc.job_id), self.settings, document=doc)
            if not self.documents.is_current(doc, s) or not self.documents.fresh(
                b, s, self.documents.document_mode(doc)
            ):
                raise AppError("STALE_DRAFT", "發布前發現資料版本或時效已變更。", 409)
            if (
                not doc.validation.get("passed")
                or digest(doc.content) != decision.content_hash
            ):
                raise AppError("CONTENT_MISMATCH", "發布內容校驗失敗。", 409)
            if decision.action == "approve":
                if set(doc.prepared_refs) != {"md", "html", "docx"}:
                    raise AppError("ARTIFACT_MISSING", "正式檔案準備尚未完成。", 409)
                s.execute(
                    update(GeneratedDocument)
                    .where(
                        GeneratedDocument.bond_id == b.id,
                        GeneratedDocument.dataset == self.settings.data_mode,
                        GeneratedDocument.status == "published",
                        GeneratedDocument.id != doc.id,
                    )
                    .values(status="superseded")
                )
                doc.status = "published"
                doc.published_refs = doc.prepared_refs
                doc.published_at = decision.created_at
            else:
                doc.status = "rejected"
            decision.applied_at = utcnow()
            s.add(
                AuditEvent(
                    dataset=doc.dataset,
                    actor_id=decision.reviewer_id,
                    action="document_" + doc.status,
                    subject=str(doc.id),
                    detail={"decision_id": str(decision.id)},
                )
            )
            return doc.status
