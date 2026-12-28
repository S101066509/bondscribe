"""One durable, source-complete correction after an independent coverage denial."""

import json
from collections import Counter
from functools import lru_cache
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import Field, ValidationError, create_model
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.contracts import digest, utcnow
from bond_agent.errors import AppError
from bond_agent.generation.identity import assert_execution
from bond_agent.generation.model import (
    InventoryFullProductNarrative,
    InventoryFullProductSection,
    OmittedSourceSelection,
)
from bond_agent.generation.omission_units import (
    require_coverage_denial,
    require_omission_proof,
)
from bond_agent.generation.policies import (
    FULL_COVERAGE_CORRECTION_POLICY,
    FULL_COVERAGE_CORRECTION_PROFILE,
    FULL_PRODUCT_PROFILE,
)
from bond_agent.generation.product_contract import (
    full_product_prompt,
    restore_product_references,
    verify_product_omission,
)
from bond_agent.generation.render import FULL_PRODUCT_DISCLOSURE
from bond_agent.models import AuditEvent, Job
from bond_agent.retrieval.grounding import selected_subject
from bond_agent.review.service import bind_section, validate_content


def _request(prompt):
    return [{"role": message.type, "content": message.content} for message in prompt]


@lru_cache(maxsize=64)
def correction_schema(available_refs, denied_refs):
    """Encode this batch's existing coverage veto without changing Full fields."""
    available, denied = tuple(available_refs), tuple(denied_refs)
    if (not available or len(available) > 4 or len(set(available)) != len(available)
        or any(ref not in {"S1", "S2", "S3", "S4"} for ref in available)
        or not denied or len(set(denied)) != len(denied) or not set(denied) <= set(available)):
        raise AppError("COVERAGE_DENIAL_MISMATCH", "修正格式需有本批有效且唯一的拒省來源。", 422)
    allowed = tuple(ref for ref in available if ref not in denied)
    name = "FullCoverageCorrection_" + "_".join(available) + "_denied_" + "_".join(denied)
    omission = OmittedSourceSelection
    if allowed:
        omission = create_model(name + "Omission", __base__=OmittedSourceSelection,
                                source_ref=(Literal[allowed], ...))
    return create_model(name, __base__=InventoryFullProductNarrative,
        sections=(list[InventoryFullProductSection], Field(min_length=1, max_length=12)),
        omitted_sources=(list[omission], Field(default_factory=list, max_length=len(allowed))))


def _batch_correction_schema(batch, denials):
    aliases = {source["id"]: f"S{index}" for index, source in enumerate(batch["evidence"], 1)}
    try:
        denied = tuple(sorted(aliases[denial["source_id"]] for denial in denials))
    except KeyError as error:
        raise AppError("COVERAGE_DENIAL_MISMATCH", "拒省來源不屬於本批原文。", 422) from error
    return correction_schema(tuple(aliases.values()), denied)


def _require_correction_schema(trace, batch):
    schema = _batch_correction_schema(batch, trace["denials"])
    expected = schema.model_json_schema()
    if trace.get("correction_schema") != expected or trace.get("correction_schema_hash") != digest(expected):
        raise AppError("COVERAGE_TRACE_MISMATCH", "涵蓋修正格式與本批拒省來源不符。", 422)
    return schema


def correction_prompt(snapshot, batch, denials):
    sources = {source["id"]: source for source in batch["evidence"]}
    aliases = {source["id"]: f"S{index}" for index, source in enumerate(batch["evidence"], 1)}
    feedback = []
    for denial in denials:
        source = sources.get(denial.get("source_id"))
        if source is None:
            raise AppError("COVERAGE_DENIAL_MISMATCH", "拒省來源不屬於本批原文。", 422)
        require_coverage_denial(denial, source, selected_subject(snapshot))
        decisions = {item["unit_id"]: item["classification"] for item in denial["assessment"]["judgments"]}
        feedback.append({"source_ref": aliases[source["id"]], "source_context_hash": digest(source["text"]),
                         "denied_units": [{**unit, "classification": decisions[unit["unit_id"]]}
                                          for unit in denial["units"] if unit["unit_id"] in denial["denied_unit_ids"]]})
    if not feedback or len(feedback) != len({item["source_ref"] for item in feedback}):
        raise AppError("COVERAGE_DENIAL_MISMATCH", "涵蓋修正需有唯一且有效的拒省來源。", 422)
    human = json.loads(batch["prompt"][1].content)
    if human["sources"] != batch["model_evidence"] or human["facts"] != snapshot["facts"]:
        raise AppError("COVERAGE_TRACE_MISMATCH", "涵蓋修正輸入與原始來源不符。", 422)
    human["server_coverage_feedback"] = {"denied_sources": feedback}
    # The SDK sends the correction's narrowed Full schema. Remove the duplicate
    # inline base copy, retaining every semantic policy and original example.
    prefix, inline = batch["prompt"][0].content.split("JSON_SCHEMA:\n", 1)
    _schema, example = inline.split("\nVALID_JSON_EXAMPLE:\n", 1)
    return [SystemMessage(content=prefix + FULL_COVERAGE_CORRECTION_POLICY + "\nVALID_JSON_EXAMPLE:\n" + example),
            HumanMessage(content=json.dumps(human, ensure_ascii=False, sort_keys=True))]


def _binding(snapshot, batch, job):
    subject = selected_subject(snapshot)
    value = {"profile": FULL_COVERAGE_CORRECTION_PROFILE, "policy_hash": digest(FULL_COVERAGE_CORRECTION_POLICY),
             "manifest_hash": job.payload["manifest_hash"], "model_config_hash": job.payload["model_config_hash"],
             "subject": subject, "subject_hash": digest(subject), "context_ids": [source["id"] for source in batch["evidence"]],
             "inventory_source_hash": digest(batch.get("inventory_evidence", batch["evidence"])),
             "source_hash": digest(batch["evidence"]), "original_request": _request(batch["prompt"]),
             "original_request_hash": digest(_request(batch["prompt"]))}
    value["batch_key"] = digest({key: value[key] for key in ("profile", "manifest_hash", "model_config_hash", "subject_hash", "source_hash", "original_request_hash")})
    return value


def _require_bound(trace, binding, batch):
    if any(trace.get(key) != value for key, value in binding.items()):
        raise AppError("COVERAGE_TRACE_MISMATCH", "涵蓋修正紀錄與目前索引、所選券或模型不符。", 422)
    sources = {source["id"]: source for source in batch["evidence"]}
    try:
        if trace["original_result_hash"] != digest(trace["original_result"]):
            raise ValueError("original result")
        for denial in trace["denials"]:
            require_coverage_denial(denial, sources[denial["source_id"]], binding["subject"])
        for source_id, proof in trace["accepted_proofs"].items():
            require_omission_proof(proof, sources[source_id], binding["subject"])
        _require_correction_schema(trace, batch)
    except (KeyError, TypeError, ValueError) as error:
        raise AppError("COVERAGE_TRACE_MISMATCH", "涵蓋修正紀錄不完整。", 422) from error


class CorrectionAudit:
    """The ordinary worker lease reserves a unique audit row before inference."""
    def __init__(self, runtime, job, lease_token, binding):
        self.runtime, self.job, self.lease_token, self.binding = runtime, job, lease_token, binding

    def read(self):
        with Session(self.runtime.engine) as session:
            return {event.detail["phase"]: event.detail for event in session.scalars(select(AuditEvent).where(
                AuditEvent.dataset == self.job.dataset, AuditEvent.action == "product_coverage_correction",
                AuditEvent.subject == str(self.job.id), AuditEvent.detail["batch_key"].astext == self.binding["batch_key"],
            ))}

    def write(self, phase, trace):
        detail = {**trace, "phase": phase}
        identifier = uuid5(NAMESPACE_URL, self.job.payload["generation_key"] + ":coverage-correction:" + self.binding["batch_key"] + ":" + phase)
        with Session(self.runtime.engine) as session, session.begin():
            job = session.scalar(select(Job).where(Job.id == self.job.id, Job.dataset == self.job.dataset).with_for_update())
            if (job is None or job.status != "running" or self.lease_token is None or job.lease_token != self.lease_token
                or job.lease_until is None or job.lease_until <= utcnow()):
                raise AppError("LEASE_LOST", "工作執行權已失效，不能保留修正額度。", 409)
            assert_execution(job, self.runtime.settings, self.runtime.model.settings)
            if digest(self.runtime.documents.manifest(job.payload["bond_id"], session, "automatic")) != self.binding["manifest_hash"]:
                raise AppError("STALE_DRAFT", "來源已更新，不能沿用涵蓋修正。", 409)
            existing = session.get(AuditEvent, identifier)
            if existing:
                if digest(existing.detail) != digest(detail):
                    raise AppError("COVERAGE_TRACE_MISMATCH", "已保留的修正紀錄不能改寫。", 422)
                return False
            session.execute(insert(AuditEvent).values(id=identifier, dataset=job.dataset, actor_id="system:coverage-correction",
                action="product_coverage_correction", subject=str(job.id), detail=detail))
            return True


def _parse(raw, batch, schema=InventoryFullProductNarrative):
    try:
        wire = schema.model_validate(raw.model_dump() if hasattr(raw, "model_dump") else raw)
    except (ValidationError, TypeError) as error:
        raise AppError("MODEL_SCHEMA_FAILED", "完整說明書格式不完整，未發布。", 422) from error
    return wire.model_dump(), restore_product_references(wire, batch["evidence"], inventory_evidence=batch.get("inventory_evidence", batch["evidence"]),
                                                        inventory=batch.get("inventory"))


def _coverage(narrative, batch):
    expected = {source["id"] for source in batch["evidence"]}
    covered = {ref for section in narrative.sections for ref in section.evidence_chunk_ids}
    omitted = [item.source_ref for item in narrative.omitted_sources]
    if covered | set(omitted) != expected or covered & set(omitted) or len(omitted) != len(set(omitted)):
        return [{"code": "INCOMPLETE_PRODUCT_COVERAGE", "expected_refs": sorted(expected), "covered_refs": sorted(covered), "omitted_refs": sorted(omitted)}]
    return []


def _bound_sections(narrative, snapshot, batch):
    return [bind_section(section.model_dump(), snapshot["facts"], evidence=batch.get("inventory_evidence", batch["evidence"]),
                         full_product=True, inventory=batch.get("inventory")) for section in narrative.sections]


def _omissions(narrative, snapshot, batch, model, cache, *, collect_denials):
    sources = {source["id"]: source for source in batch["evidence"]}
    omissions, denials = [], []
    for item in narrative.omitted_sources:
        source = sources.get(item.source_ref)
        if source is None:
            raise AppError("UNKNOWN_CITATION", "略過原文使用未知引用。", 422)
        proof = cache.get(item.source_ref)
        if proof is not None:
            require_omission_proof(proof, source, selected_subject(snapshot))
        else:
            try:
                proof = verify_product_omission(item.model_dump(), source, model, selected_subject(snapshot))
            except AppError as error:
                denial = error.details.get("coverage_denial")
                if not collect_denials or error.code != "UNSUPPORTED_CLAIM" or not denial:
                    raise
                require_coverage_denial(denial, source, selected_subject(snapshot))
                denials.append(denial)
                continue
            cache[item.source_ref] = proof
        omissions.append({**item.model_dump(), "quote": proof["source_quote"], "quote_origin": proof["quote_origin"],
                          "source_quote_span": proof["source_quote_span"], "verification": proof})
    return omissions, denials


def compose_full_batch(runtime, job, snapshot, batch, lease_token):
    binding = _binding(snapshot, batch, job)
    audit = CorrectionAudit(runtime, job, lease_token, binding)
    events = audit.read()
    reused_response = "completed" in events
    trace = events.get("prepared")
    if trace:
        _require_bound(trace, binding, batch)
        if "failed" in events or ("started" in events and "completed" not in events):
            raise AppError("COVERAGE_CORRECTION_EXHAUSTED", "本批一次修正已使用，未再次抽稿。", 422)
        wire, narrative = _parse(trace["original_result"], batch)
        cache, denials = dict(trace["accepted_proofs"]), trace["denials"]
    else:
        wire, narrative = _parse(runtime.model.narrative(batch["prompt"], batch["model_evidence"], InventoryFullProductNarrative), batch)
        errors = _coverage(narrative, batch)
        if errors:
            return narrative, [], errors, None
        _bound_sections(narrative, snapshot, batch)  # Numeric/quote failures never reach correction.
        cache = {}
        omissions, denials = _omissions(narrative, snapshot, batch, runtime.model, cache, collect_denials=True)
        if not denials:
            return narrative, omissions, [], None
        prompt = correction_prompt(snapshot, batch, denials)
        schema_json = _batch_correction_schema(batch, denials).model_json_schema()
        trace = {**binding, "original_result": wire, "original_result_hash": digest(wire), "denials": denials,
                 "accepted_proofs": cache, "correction_request": _request(prompt), "request_hash": digest(_request(prompt)),
                 "correction_schema": schema_json, "correction_schema_hash": digest(schema_json)}
        audit.write("prepared", trace)
    prompt = correction_prompt(snapshot, batch, denials)
    schema = _require_correction_schema(trace, batch)
    if trace["correction_request"] != _request(prompt) or trace["request_hash"] != digest(_request(prompt)):
        raise AppError("COVERAGE_TRACE_MISMATCH", "涵蓋修正輸入已變更。", 422)
    if "completed" in events:
        completed = events.get("omissions_checked", events["completed"])
        _require_bound(completed, binding, batch)
        if completed.get("result_hash") != digest(completed.get("result")):
            raise AppError("COVERAGE_TRACE_MISMATCH", "已完成的修正結果不符。", 422)
        trace = completed
        cache = dict(trace["accepted_proofs"])
        _wire, narrative = _parse(trace["result"], batch, schema)
    else:
        runtime.model.budget(prompt, schema.model_json_schema())
        if narrative.sections:
            initial = {"bond_code": snapshot["bond_code"], "facts": snapshot["facts"], "sections": _bound_sections(narrative, snapshot, batch),
                       "citations": batch["evidence"], "disclosure": FULL_PRODUCT_DISCLOSURE, "report_profile": FULL_PRODUCT_PROFILE}
            validation = validate_content(initial, snapshot, batch["evidence"], runtime.model, "automatic", check_source_coverage=False)
            if not validation["passed"]:
                audit.write("failed", {**trace, "failure_stage": "initial_financial_validation", "validation": validation})
                raise AppError("VALIDATION_FAILED", "原稿金融敘述未通過核對，不進行涵蓋修正。", 422)
        if not audit.write("started", trace):
            raise AppError("COVERAGE_CORRECTION_EXHAUSTED", "本批修正額度已被保留，未再次抽稿。", 422)
        result, narrative = _parse(runtime.model.narrative(prompt, batch["model_evidence"], schema), batch, schema)
        trace = {**trace, "result": result, "result_hash": digest(result), "model_response_complete": True,
                 "publication_status": "not_validated"}
        audit.write("completed", trace)
    denied_ids = {denial["source_id"] for denial in denials}
    if denied_ids & {item.source_ref for item in narrative.omitted_sources}:
        raise AppError("COVERAGE_CORRECTION_FAILED", "修正稿再次略過已被否決的來源，未第三次抽稿。", 422)
    if _coverage(narrative, batch):
        raise AppError("INCOMPLETE_PRODUCT_COVERAGE", "修正稿仍未完整涵蓋原文。", 422)
    _bound_sections(narrative, snapshot, batch)
    omissions, _denials = _omissions(narrative, snapshot, batch, runtime.model, cache, collect_denials=False)
    trace = {**trace, "accepted_proofs": cache}
    audit.write("omissions_checked", trace)
    if reused_response:
        audit.write("resumed", {**trace, "response_reused": True})
        trace = {**trace, "response_reused": True}
    return narrative, omissions, [], trace


def require_coverage_traces(content, evidence, subject, manifest_hash, model_config_hash, *, inventory=None):
    """Read-only: a saved successful response cannot replace actual source authority."""
    if content.get("report_profile") != FULL_PRODUCT_PROFILE:
        return
    sources = {source["id"]: source for source in evidence}
    if inventory is None:
        from bond_agent.generation.number_inventory import build_inventory
        inventory = {item["ref"]: item for item in build_inventory(evidence)}
    try:
        for trace in content.get("coverage_corrections", []):
            selected = [sources[identifier] for identifier in trace["context_ids"]]
            if (trace["profile"] != FULL_COVERAGE_CORRECTION_PROFILE or trace["policy_hash"] != digest(FULL_COVERAGE_CORRECTION_POLICY)
                or trace["manifest_hash"] != manifest_hash or trace["model_config_hash"] != model_config_hash
                or trace["subject"] != subject or trace["subject_hash"] != digest(subject) or trace["source_hash"] != digest(selected)
                or trace.get("inventory_source_hash") != digest(evidence)
                or trace["result_hash"] != digest(trace["result"]) or trace["original_result_hash"] != digest(trace["original_result"])
                or trace["request_hash"] != digest(trace["correction_request"]) or trace["original_request_hash"] != digest(trace["original_request"])):
                raise ValueError("trace binding")
            snapshot = {"id": subject["bond_id"], "dataset": subject["dataset"], "bond_code": subject["bond_code"], "facts": content["facts"],
                        "terms_revision": subject.get("terms_revision"),
                        "fact_references": {"terms": {"fact_content_hash": subject.get("terms_fact_hash")}}}
            original_prompt, projected = full_product_prompt(snapshot, selected, inventory_evidence=evidence, inventory=inventory)
            if (len(trace["context_ids"]) != len(set(trace["context_ids"]))
                or trace["original_request"][0]["content"] != original_prompt[0].content
                or json.loads(trace["original_request"][1]["content"]) != json.loads(original_prompt[1].content)
                or trace["batch_key"] != digest({key: trace[key] for key in ("profile", "manifest_hash", "model_config_hash", "subject_hash", "source_hash", "original_request_hash")})):
                raise ValueError("original input")
            batch = {"evidence": selected, "model_evidence": projected, "prompt": original_prompt,
                     "inventory_evidence": evidence, "inventory": inventory}
            expected_correction = correction_prompt(snapshot, batch, trace["denials"])
            schema = _require_correction_schema(trace, batch)
            if (trace["correction_request"][0]["content"] != expected_correction[0].content
                or json.loads(trace["correction_request"][1]["content"]) != json.loads(expected_correction[1].content)):
                raise ValueError("correction input")
            _wire, narrative = _parse(trace["result"], batch, schema)
            if _coverage(narrative, batch):
                raise ValueError("coverage")
            denied_ids = set()
            _initial_wire, initial = _parse(trace["original_result"], batch)
            initial_omitted = {item.source_ref for item in initial.omitted_sources}
            for denial in trace["denials"]:
                require_coverage_denial(denial, sources[denial["source_id"]], subject)
                denied_ids.add(denial["source_id"])
            if not denied_ids or not denied_ids <= initial_omitted or denied_ids & {item.source_ref for item in narrative.omitted_sources}:
                raise ValueError("denial changed")
            actual_sections = [section for section in content["sections"] if set(section["evidence_chunk_ids"]) & set(trace["context_ids"])]
            expected_sections = _bound_sections(narrative, snapshot, batch)
            if Counter(map(digest, actual_sections)) != Counter(map(digest, expected_sections)):
                raise ValueError("partial response")
            final_omissions = {item["source_ref"]: item for item in content["evidence_selection"]["non_applicable_sources"]}
            for source_id, proof in trace["accepted_proofs"].items():
                require_omission_proof(proof, sources[source_id], subject)
                if source_id in final_omissions and final_omissions[source_id]["verification"] != proof:
                    raise ValueError("reasked qualification")
    except (KeyError, TypeError, ValueError) as error:
        raise AppError("COVERAGE_TRACE_MISMATCH", "涵蓋修正紀錄與目前原文、模型或完整稿不符。", 422) from error
