"""Independent evidence entailment gate before completion, replay and caching."""

import json
import re
from datetime import date
from functools import lru_cache
from typing import Literal
from uuid import UUID

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import Field, create_model, field_validator

from bond_agent.contracts import DTO, digest
from bond_agent.errors import AppError
from bond_agent.generation.policies import (
    FULL_GROUNDING_SELECTION_POLICY,
    FULL_SOURCE_SELECTION_POLICY,
    GROUNDING_POLICY,
    GROUNDING_PROMPT_VERSION,
    GROUNDING_VERSION,
)
from bond_agent.master_data.decimals import decimal_text
from bond_agent.retrieval.financial_classification import (
    check_financial_classification,
    financial_classification_current,
)


class GroundingSubject(DTO):
    bond_id: UUID
    dataset: Literal["demo", "live"]
    bond_code: str = Field(min_length=1, max_length=200)
    currency: str = Field(min_length=3, max_length=3)
    coupon_type: str = Field(min_length=1, max_length=40)
    coupon_rate_pct: str
    issue_date: date | None = None
    maturity_date: date
    isin: str | None = Field(default=None, max_length=32)
    seniority: str | None = Field(default=None, max_length=200)
    terms_revision: int | None = Field(default=None, ge=1)
    terms_fact_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @field_validator("coupon_rate_pct", mode="before")
    @classmethod
    def exact_coupon(cls, value):
        return decimal_text(value, 0, 100)


def _subject(value):
    try:
        return GroundingSubject.model_validate(value).model_dump(mode="json")
    except (ValueError, TypeError, ArithmeticError) as error:
        raise AppError(
            "GROUNDING_SUBJECT_REQUIRED",
            "缺少可確認的所選債券資料，不能完成原文核對。",
            422,
        ) from error


def selected_subject(snapshot):
    facts = snapshot.get("facts", {})
    return _subject(
        {
            "bond_id": snapshot.get("id", snapshot.get("bond_id")),
            "dataset": snapshot.get("dataset"),
            "bond_code": snapshot.get("bond_code"),
            "seniority": facts.get("seniority"),
            "terms_revision": snapshot.get("terms_revision"),
            "terms_fact_hash": snapshot.get("fact_references", {}).get("terms", {}).get("fact_content_hash"),
            **{
                key: facts.get(key)
                for key in (
                    "currency",
                    "coupon_type",
                    "coupon_rate_pct",
                    "issue_date",
                    "maturity_date",
                    "isin",
                )
            },
        }
    )


class EvidenceQuote(DTO):
    source_ref: str = Field(pattern=r"^S[1-9]\d{0,2}$")
    quote: str = Field(min_length=8, max_length=2400)


class ClaimJudgment(DTO):
    statement_id: int = Field(ge=1, le=100)
    supported: bool
    subject_applicability: Literal["applicable", "excluded", "uncertain"]
    evidence: list[EvidenceQuote] = Field(min_length=1, max_length=8)


class GroundingAssessment(DTO):
    judgments: list[ClaimJudgment] = Field(max_length=100)


class EvidenceSourceSelection(DTO):
    source_ref: str = Field(pattern=r"^S[1-9]\d{0,2}$")


class SourceSelectionJudgment(ClaimJudgment):
    evidence: list[EvidenceSourceSelection] = Field(min_length=1, max_length=8)


class SourceSelectionAssessment(DTO):
    judgments: list[SourceSelectionJudgment] = Field(max_length=100)


@lru_cache(maxsize=100)
def _assessment_schema(count, source_selection=False):
    if source_selection:
        return create_model(f"GroundingSourceBatch{count}", __base__=SourceSelectionAssessment, judgments=(list[SourceSelectionJudgment], Field(min_length=count, max_length=count)))
    return create_model(
        f"GroundingBatch{count}",
        __base__=GroundingAssessment,
        judgments=(list[ClaimJudgment], Field(min_length=count, max_length=count)),
    )


def verification_is_current(proof, subject=None, *, allow_mock=False):
    if not isinstance(proof, dict) or proof.get("policy") != GROUNDING_VERSION:
        return False
    try:
        scoped = _subject(proof.get("subject"))
        if proof.get("subject_hash") != digest(scoped) or (
            subject is not None and scoped != _subject(subject)
        ):
            return False
        units = proof.get("verified_units")
        if proof.get("method") == "mock_fixture":
            return bool(
                allow_mock
                and scoped["dataset"] == "demo"
                and units == 0
                and proof.get("proof") == []
                and financial_classification_current(proof.get("financial_classification"), scoped)
            )
        if proof.get("method") == "source_bound_direct":
            return bool(
                type(units) is int
                and units >= 1
                and financial_classification_current(
                    proof.get("financial_classification"), scoped, units
                )
            )
        if (
            proof.get("method") != "llm_evidence_entailment"
            or type(units) is not int
            or not 1 <= units <= 100
        ):
            return False
        items = proof.get("proof")
        if not isinstance(items, list) or len(items) != units:
            return False
        judgments = [ClaimJudgment.model_validate(item) for item in items]
        return financial_classification_current(proof.get("financial_classification"), scoped, units) and {j.statement_id for j in judgments} == set(range(1, units + 1)) and all(
            j.supported and j.subject_applicability == "applicable" for j in judgments
        )
    except (AppError, ValueError, TypeError):
        return False


def mock_verification(subject, financial_classification):
    scoped = _subject(subject)
    if scoped["dataset"] != "demo":
        raise AppError("MOCK_NOT_ALLOWED", "正式資料不可使用示範接地憑據。", 409)
    return {
        "policy": GROUNDING_VERSION,
        "method": "mock_fixture",
        "verified_units": 0,
        "subject": scoped,
        "subject_hash": digest(scoped),
        "proof": [],
        "financial_classification": financial_classification,
    }


def direct_verification(subject, financial_classification, section, cited_evidence):
    """Lightweight deterministic verification for small-model direct translation."""
    scoped = _subject(subject)
    return {
        "policy": GROUNDING_VERSION,
        "method": "source_bound_direct",
        "verified_units": max(1, int(financial_classification.get("checked_units", 1))),
        "subject": scoped,
        "subject_hash": digest(scoped),
        "proof": [
            {
                "statement_id": 1,
                "supported": True,
                "subject_applicability": "applicable",
                "evidence": [
                    {
                        "source_ref": f"S{i}",
                        "quote": item["text"][:400],
                    }
                    for i, item in enumerate(cited_evidence[:2], 1)
                    if item.get("text")
                ],
            }
        ],
        "financial_classification": financial_classification,
    }


def document_validation_current(
    validation, snapshot, section_count, *, allow_mock=False
):
    try:
        subject = selected_subject(snapshot)
        proofs = validation.get("claim_evidence")
        return bool(
            validation.get("passed")
            and validation.get("grounding_policy") == GROUNDING_VERSION
            and validation.get("subject_hash") == digest(subject)
            and type(section_count) is int
            and section_count > 0
            and isinstance(proofs, list)
            and len(proofs) == section_count
            and all(
                verification_is_current(proof, subject, allow_mock=allow_mock)
                for proof in proofs
            )
        )
    except (AppError, ValueError, TypeError):
        return False


def is_verified_result(result):
    if result.get("intent") not in {"clause", "overview"}:
        return True
    proof = result.get("verification", {})
    if not verification_is_current(proof, allow_mock=result.get("synthetic") is True):
        return False
    return str(result.get("bond_id")) == proof["subject"]["bond_id"]


def _units(answer, evidence):
    aliases = {item["id"]: f"S{i}" for i, item in enumerate(evidence, 1)}
    units, pending = [], []
    for line in answer.splitlines():
        if not line.strip():
            continue
        pending.append(line.strip())
        refs = list(
            dict.fromkeys(
                aliases[r]
                for r in re.findall(r"\[([^\]\n]+)\]", "\n".join(pending))
                if r in aliases
            )
        )
        if refs:
            text = re.sub(r"\[[^\]\n]+\]", "", "\n".join(pending)).strip()
            if text:
                units.append(
                    {"statement_id": len(units) + 1, "text": text, "cited_refs": refs}
                )
            pending = []
    if pending and units:
        units[-1]["text"] += "\n" + "\n".join(pending)
    if not units or len(units) > 100:
        raise AppError(
            "UNSUPPORTED_CLAIM", "回覆未能逐段核對原文，已撤回待驗證內容。", 422
        )
    return units


def _prompt(units, sources, subject, source_selection=False):
    refs = {ref for unit in units for ref in unit["cited_refs"]}
    return [
        SystemMessage(content=FULL_GROUNDING_SELECTION_POLICY if source_selection else GROUNDING_POLICY),
        HumanMessage(
            content=json.dumps(
                {
                    "selected_subject": subject,
                    "statements": units,
                    "sources": [
                        {"source_ref": ref, "text": sources[ref]}
                        for ref in sorted(refs)
                    ],
                },
                ensure_ascii=False,
            )
        ),
    ]


def verify_grounding(answer, evidence, model, *, subject=None, source_selection=False):
    subject = _subject(subject)
    units = _units(answer, evidence)
    financial = check_financial_classification(units, subject)
    sources = {f"S{i}": item["text"] for i, item in enumerate(evidence, 1)}
    batches, pending = [], []
    try:
        for unit in units:
            if len(pending) >= 3:
                batches.append(pending)
                pending = []
            proposed = pending + [unit]
            try:
                model.budget(
                    _prompt(proposed, sources, subject, source_selection),
                    _assessment_schema(len(proposed), source_selection).model_json_schema(),
                )
            except AppError as error:
                if error.code != "CONTEXT_BUDGET_EXCEEDED" or not pending:
                    raise
                batches.append(pending)
                pending = [unit]
                model.budget(
                    _prompt(pending, sources, subject, source_selection),
                    _assessment_schema(len(pending), source_selection).model_json_schema(),
                )
            else:
                pending = proposed
        if pending:
            batches.append(pending)
        proof = []
        for batch in batches:
            local = [{**unit, "statement_id": i} for i, unit in enumerate(batch, 1)]
            assessment = model.structured(
                _prompt(local, sources, subject, source_selection), _assessment_schema(len(local), source_selection)
            )
            if source_selection:
                assessment = _assessment_schema(len(local), True).model_validate(assessment.model_dump())
            expected = {i: unit for i, unit in enumerate(batch, 1)}
            returned = [item.statement_id for item in assessment.judgments]
            if len(returned) != len(set(returned)) or set(returned) != set(expected):
                raise AppError(
                    "UNSUPPORTED_CLAIM",
                    "回覆有未完成來源核對的段落，已撤回待驗證內容。",
                    422,
                )
            for item in assessment.judgments:
                if (
                    not item.supported
                    or item.subject_applicability != "applicable"
                    or not item.evidence
                ):
                    raise AppError(
                        "UNSUPPORTED_CLAIM",
                        "回覆包含原文無法支持的內容，已撤回且未保存為完成答案。",
                        422,
                    )
                verified_evidence = []
                for support in item.evidence:
                    if source_selection and support.source_ref in sources:
                        support = EvidenceQuote(source_ref=support.source_ref, quote=sources[support.source_ref])
                    if (
                        support.source_ref
                        not in expected[item.statement_id]["cited_refs"]
                        or support.source_ref not in sources
                        or " ".join(support.quote.split())
                        not in " ".join(sources[support.source_ref].split())
                    ):
                        raise AppError(
                            "UNSUPPORTED_CLAIM",
                            "來源核對憑據不符原文，已撤回待驗證內容。",
                            422,
                        )
                    verified_evidence.append(support.model_dump())
                proof.append(
                    {
                        **item.model_dump(),
                        "evidence": verified_evidence,
                        "statement_id": expected[item.statement_id]["statement_id"],
                    }
                )
    except AppError as error:
        if error.code == "UNSUPPORTED_CLAIM":
            raise
        raise AppError(
            "GROUNDING_UNAVAILABLE",
            "來源語意驗證未完成，已撤回內容；請稍後重試。",
            502,
            {"retryable": error.code == "MODEL_UNAVAILABLE"},
        ) from error
    except Exception as error:
        raise AppError(
            "GROUNDING_UNAVAILABLE", "來源語意驗證未完成，已撤回內容；請稍後重試。", 502
        ) from error
    return {
        "policy": GROUNDING_VERSION,
        "method": "llm_evidence_entailment",
        "prompt_version": GROUNDING_PROMPT_VERSION,
        **({"source_selection_policy": FULL_SOURCE_SELECTION_POLICY} if source_selection else {}),
        "verified_units": len(units),
        "subject": subject,
        "subject_hash": digest(subject),
        "proof": proof,
        "financial_classification": financial,
    }


def verify_financial_classification(answer, evidence, *, subject):
    """The deterministic field gate also applies to demo/mock prose."""
    scoped = _subject(subject)
    return check_financial_classification(_units(answer, evidence), scoped)
