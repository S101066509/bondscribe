"""Every immutable source unit must qualify independently before omission."""

import json
import re
from hashlib import sha256

from langchain_core.messages import HumanMessage, SystemMessage

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.generation.policies import (
    FULL_OMISSION_POLICY,
    FULL_OMISSION_PROFILE,
    FULL_OMISSION_REQUEST_PROFILE,
    FULL_OMISSION_SCHEMA_PROFILE,
    FULL_PRODUCT_PROFILE,
)
from bond_agent.generation.quote_spans import verbatim_spans
from bond_agent.rag.limits import MAX_CONTEXT_CHARS, require_budget

MAX_OMISSION_UNITS = 48
QUALIFIED = {
    "nonfinancial_layout/not_financial", "other_subject/excluded", "administrative_cover/administrative_only",
}


def source_units(text):
    if not isinstance(text, str) or not text.strip():
        raise AppError("UNSUPPORTED_CLAIM", "省略核對缺少完整原文。", 422)
    require_budget("omission_context_characters", len(text), MAX_CONTEXT_CHARS)
    units = []
    cursor = 0
    boundaries = [(match.start(), match.end()) for match in re.finditer(r"\n\s*\n", text)]
    for start, end in [*boundaries, (len(text), len(text))]:
        part = text[cursor:start]
        left, right = len(part) - len(part.lstrip()), len(part.rstrip())
        if left < right:
            original = part[left:right]
            units.append({"unit_id": len(units) + 1, "start": cursor + left, "end": cursor + right,
                          "text": original, "sha256": sha256(original.encode()).hexdigest()})
        cursor = end
    if not units or len(units) > MAX_OMISSION_UNITS:
        raise AppError("OMISSION_UNIT_BUDGET_EXCEEDED", "原文完整段落超過省略核對預算，未裁切或省略。", 422)
    cursor = 0
    for unit in units:
        if any(not char.isspace() for char in text[cursor:unit["start"]]):
            raise AppError("OMISSION_PROOF_MISMATCH", "省略原文未完整覆蓋。", 422)
        cursor = unit["end"]
    if any(not char.isspace() for char in text[cursor:]):
        raise AppError("OMISSION_PROOF_MISMATCH", "省略原文未完整覆蓋。", 422)
    return units


def validate_units(text, units):
    if (not isinstance(units, list)
        or any(not isinstance(unit, dict) or any(type(unit.get(key)) is not int for key in ("unit_id", "start", "end")) for unit in units)
        or units != source_units(text)):
        raise AppError("OMISSION_PROOF_MISMATCH", "省略單位與完整原文位置或字面不符。", 422)


def _qualified(assessment, units):
    from bond_agent.generation.model import omission_unit_schema

    try:
        judgments = omission_unit_schema(len(units)).model_validate(assessment).judgments
    except (ValueError, TypeError) as error:
        raise AppError("OMISSION_PROOF_MISMATCH", "省略單位的格式不完整。", 422) from error
    expected = {unit["unit_id"] for unit in units}
    ids = [judgment.unit_id for judgment in judgments]
    if len(ids) != len(set(ids)) or set(ids) != expected:
        raise AppError("OMISSION_PROOF_MISMATCH", "省略核對有漏列、重複或未知單位。", 422)
    if any(judgment.classification not in QUALIFIED for judgment in judgments):
        raise AppError("UNSUPPORTED_CLAIM", "原文含適用、混合或不確定單位，不能整段省略。", 422)


def _source_binding(source):
    return {key: source[key] for key in ("id", "source_document_id", "source_revision", "content_hash", "index_version", "page_or_anchor") if key in source}


def require_omission_proof(proof, source, subject):
    from bond_agent.generation.model import omission_unit_schema
    from bond_agent.retrieval.grounding import GroundingSubject

    try:
        scoped = GroundingSubject.model_validate(subject).model_dump(mode="json")
        text = source["text"]
        units = proof["units"]
        validate_units(text, units)
        origin = proof["quote_origin"]
        if origin == "server_selected_context":
            matches = [{"start": 0, "end": len(text), "quote": text}]
            expected_request_profile = FULL_OMISSION_REQUEST_PROFILE
            if "model_quote" in proof:
                raise AppError("OMISSION_PROOF_MISMATCH", "伺服器原文證明不得偽稱模型引用。", 422)
        elif origin == "model_verbatim":
            matches = verbatim_spans(proof["model_quote"], text)
            expected_request_profile = "legacy-model-verbatim-quote"
        else:
            raise AppError("OMISSION_PROOF_MISMATCH", "省略引用來源模式不符。", 422)
        if (
            not matches or proof["source_quote"] != matches[0]["quote"]
            or not isinstance(proof["source_quote_span"], dict)
            or any(type(proof["source_quote_span"].get(key)) is not int for key in ("start", "end"))
            or proof["source_quote_span"] != {"start": matches[0]["start"], "end": matches[0]["end"]}
            or proof["source_context"] != text or proof["source_context_hash"] != digest(text)
            or proof["source_id"] != source["id"] or proof["source_binding"] != _source_binding(source)
            or proof["subject"] != scoped or proof["subject_hash"] != digest(scoped)
            or proof["policy"] != FULL_OMISSION_PROFILE or proof["policy_hash"] != digest(FULL_OMISSION_POLICY)
            or proof["request_profile"] != expected_request_profile
            or proof["schema_profile"] != FULL_OMISSION_SCHEMA_PROFILE
            or proof["schema_hash"] != digest(omission_unit_schema(len(units)).model_json_schema())
            or proof["method"] != "exact_span_unit_qualification"
            or type(proof["verified_units"]) is not int or proof["verified_units"] != len(units)
            or proof["verification_hash"] != digest({key: value for key, value in proof.items() if key != "verification_hash"})
        ):
            raise AppError("OMISSION_PROOF_MISMATCH", "省略證明與原文、所選券或驗證策略不符。", 422)
        _qualified(proof["assessment"], units)
    except (KeyError, TypeError, ValueError) as error:
        raise AppError("OMISSION_PROOF_MISMATCH", "省略證明不完整，請重新產稿。", 422) from error


def verify_omission(omission, source, model, subject, *, quote_origin="model_verbatim"):
    from bond_agent.generation.model import omission_unit_schema
    from bond_agent.retrieval.grounding import GroundingSubject

    text = source.get("text")
    units = source_units(text)
    quote = omission.get("quote")
    matches = [{"start": 0, "end": len(text), "quote": text}] if quote_origin == "server_selected_context" else verbatim_spans(quote, text)
    if not matches:
        raise AppError("UNSUPPORTED_CLAIM", "略過原文的依據並非逐字引用。", 422)
    if model.settings.llm_mode != "live":
        raise AppError("OMISSION_VERIFICATION_REQUIRED", "省略原文需要獨立資格核對。", 422)
    require_budget("omission_unit_output_capacity", len(units) * 40, getattr(model.settings, "llm_max_output_tokens", 2048))
    scoped = GroundingSubject.model_validate(subject).model_dump(mode="json")
    schema = omission_unit_schema(len(units))
    prompt = [SystemMessage(content=FULL_OMISSION_POLICY), HumanMessage(content=json.dumps({
        "selected_subject": scoped, "source": {"source_ref": "S1", "text": text},
        "units": [{key: unit[key] for key in ("unit_id", "start", "end", "text")} for unit in units],
    }, ensure_ascii=False))]
    try:
        model.budget(prompt, schema.model_json_schema())
        returned = model.structured(prompt, schema)
        assessment = schema.model_validate(returned.model_dump()).model_dump()
    except (AppError, ValueError, TypeError) as error:
        raise AppError("GROUNDING_UNAVAILABLE", "原文逐單位省略資格尚未完成核對。", 502,
                       {"retryable": isinstance(error, AppError) and error.code == "MODEL_UNAVAILABLE"}) from error
    try:
        _qualified(assessment, units)
    except AppError as error:
        if error.code != "UNSUPPORTED_CLAIM":
            raise
        denial = {"policy": FULL_OMISSION_PROFILE, "policy_hash": digest(FULL_OMISSION_POLICY),
                  "schema_profile": FULL_OMISSION_SCHEMA_PROFILE, "schema_hash": digest(schema.model_json_schema()),
                  "subject": scoped, "subject_hash": digest(scoped), "source_id": source["id"], "source_binding": _source_binding(source),
                  "source_context": text, "source_context_hash": digest(text), "units": units, "assessment": assessment,
                  "denied_unit_ids": [item["unit_id"] for item in assessment["judgments"] if item["classification"] not in QUALIFIED]}
        denial["verification_hash"] = digest(denial)
        raise AppError("UNSUPPORTED_CLAIM", error.message, 422, {"coverage_denial": denial}) from error
    matched = matches[0]
    proof = {"policy": FULL_OMISSION_PROFILE, "policy_hash": digest(FULL_OMISSION_POLICY),
             "quote_origin": quote_origin,
             "request_profile": FULL_OMISSION_REQUEST_PROFILE if quote_origin == "server_selected_context" else "legacy-model-verbatim-quote",
             "schema_profile": FULL_OMISSION_SCHEMA_PROFILE, "schema_hash": digest(schema.model_json_schema()),
             "method": "exact_span_unit_qualification", "verified_units": len(units),
             "subject": scoped, "subject_hash": digest(scoped), "source_id": source["id"], "source_binding": _source_binding(source),
             "source_context": text, "source_context_hash": digest(text), "units": units, "assessment": assessment,
             "source_quote": matched["quote"],
             "source_quote_span": {"start": matched["start"], "end": matched["end"]}}
    if quote_origin == "model_verbatim":
        proof["model_quote"] = quote
    proof["verification_hash"] = digest(proof)
    require_omission_proof(proof, source, scoped)
    return proof


def require_coverage_denial(denial, source, subject):
    """A denial is scoped evidence, never an omission authority."""
    from bond_agent.generation.model import omission_unit_schema
    from bond_agent.retrieval.grounding import GroundingSubject

    try:
        scoped = GroundingSubject.model_validate(subject).model_dump(mode="json")
        validate_units(source["text"], denial["units"])
        schema = omission_unit_schema(len(denial["units"]))
        assessment = schema.model_validate(denial["assessment"]).model_dump()
        ids = [item["unit_id"] for item in assessment["judgments"]]
        denied = [item["unit_id"] for item in assessment["judgments"] if item["classification"] not in QUALIFIED]
        if (len(ids) != len(set(ids)) or set(ids) != {unit["unit_id"] for unit in denial["units"]}
            or not denied or denial["denied_unit_ids"] != denied
            or denial["source_id"] != source["id"] or denial["source_binding"] != _source_binding(source)
            or denial["source_context"] != source["text"] or denial["source_context_hash"] != digest(source["text"])
            or denial["subject"] != scoped or denial["subject_hash"] != digest(scoped)
            or denial["policy"] != FULL_OMISSION_PROFILE or denial["policy_hash"] != digest(FULL_OMISSION_POLICY)
            or denial["schema_profile"] != FULL_OMISSION_SCHEMA_PROFILE or denial["schema_hash"] != digest(schema.model_json_schema())
            or denial["verification_hash"] != digest({key: value for key, value in denial.items() if key != "verification_hash"})):
            raise AppError("COVERAGE_DENIAL_MISMATCH", "拒省判斷與原文、所選券或策略不符。", 422)
    except (KeyError, TypeError, ValueError) as error:
        raise AppError("COVERAGE_DENIAL_MISMATCH", "拒省判斷不完整。", 422) from error


def require_full_omission_proofs(content, evidence, subject):
    if content.get("report_profile") != FULL_PRODUCT_PROFILE:
        return
    try:
        sources = {source["id"]: source for source in evidence}
        saved_sources = {source["id"]: source for source in content["citations"]}
        if set(saved_sources) != set(sources) or any(
            saved_sources[identifier]["text"] != source["text"] or _source_binding(saved_sources[identifier]) != _source_binding(source)
            for identifier, source in sources.items()
        ):
            raise AppError("OMISSION_PROOF_MISMATCH", "已存原文與目前索引原文或scope不符。", 422)
        selection = content["evidence_selection"]
        expected = selection["selected_context_ids"]
        omissions = selection["non_applicable_sources"]
        covered = {ref for section in content["sections"] for ref in section["evidence_chunk_ids"]}
        omitted = [item["source_ref"] for item in omissions]
        if (selection["profile"] != FULL_PRODUCT_PROFILE or len(expected) != len(set(expected))
            or set(expected) != set(sources) or len(omitted) != len(set(omitted))
            or covered & set(omitted) or covered | set(omitted) != set(expected)):
            raise AppError("INCOMPLETE_PRODUCT_COVERAGE", "完整原文未全部核對，不能發布。", 422)
        for item in omissions:
            proof = item["verification"]
            if (proof["quote_origin"] != "server_selected_context"
                or item["quote"] != proof["source_quote"] or item["quote_origin"] != proof["quote_origin"]
                or item["source_quote_span"] != proof["source_quote_span"]):
                raise AppError("OMISSION_PROOF_MISMATCH", "已存原文引用與伺服器省略證明不符。", 422)
            require_omission_proof(proof, sources[item["source_ref"]], subject)
    except (KeyError, TypeError, ValueError) as error:
        raise AppError("OMISSION_PROOF_MISMATCH", "完整原文省略證明不完整。", 422) from error
