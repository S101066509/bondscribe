"""Explicit JSON contract and reversible short references for product prose."""

import json

from langchain_core.messages import HumanMessage, SystemMessage

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.generation.model import (
    AutomaticProductNarrative,
    DirectTranslationNarrative,
    FullProductNarrative,
    InventoryFullProductNarrative,
    ResolvedFullProductNarrative,
    ResolvedInventoryFullProductNarrative,
)
from bond_agent.generation.policies import (
    DIRECT_TRANSLATION_POLICY,
    FULL_PRODUCT_PROFILE,
    PRODUCT_EVIDENCE_PROFILE,
    PRODUCT_POLICY,
)


def product_prompt(bond, evidence):
    projected = [
        {"source_ref": f"S{i}", "text": item["text"]}
        for i, item in enumerate(evidence, 1)
    ]
    example = {
        "sections": [
            {
                "title": "原文條款摘要",
                "text": "以本次原文支持的繁體中文重點摘要替換此句。",
                "evidence_chunk_ids": ["S1"],
                "fact_refs": [],
            }
        ]
    }
    system = (
        PRODUCT_POLICY
        + "JSON_SCHEMA:\n"
        + json.dumps(
            AutomaticProductNarrative.model_json_schema(),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\nVALID_JSON_EXAMPLE:\n"
        + json.dumps(example, ensure_ascii=False, separators=(",", ":"))
    )
    human = {
        "subject": {"bond_id": bond["id"], "bond_code": bond["bond_code"]},
        "facts": bond["facts"],
        "sources": projected,
    }
    return [
        SystemMessage(content=system),
        HumanMessage(content=json.dumps(human, ensure_ascii=False)),
    ], projected


def prompt_input_bound(prompt, schema):
    """Record the same conservative bound enforced by ModelGateway.budget.

    The gateway remains the authority; this pure calculation also records
    failed preflight costs before its exception can discard the return value.
    """
    content = json.dumps(
        [{"role": message.type, "content": message.content} for message in prompt],
        ensure_ascii=False,
    )
    return len(content.encode()) + len(json.dumps(schema, ensure_ascii=False).encode()) + 256


def fit_product_prompt(bond, evidence, model):
    """Drop only trailing whole contexts before any inference, min one.

    Fixed facts and the complete manifest stay independent of this summary's
    selected citation window. A model rejection can never trigger reselection.
    """
    if not 1 <= len(evidence) <= 4:
        raise AppError("NEEDS_DATA", "產稿需要一至四份可用原文上下文。", 409)
    schema = AutomaticProductNarrative.model_json_schema()
    selection = {
        "profile": PRODUCT_EVIDENCE_PROFILE,
        "method": "drop-last-whole-context-before-inference",
        "candidate_count": len(evidence),
        "selected_count": 0,
        "candidate_contexts": [
            {
                "id": item["id"],
                "source_document_id": item.get("source_document_id"),
                "source_revision": item.get("source_revision"),
                "content_hash": item.get("content_hash"),
                "page_or_anchor": item.get("page_or_anchor"),
                "evidence_text_hash": digest(item["text"]),
                "characters": len(item["text"]),
            }
            for item in evidence
        ],
        "selected_context_ids": [],
        "omitted_context_ids": [item["id"] for item in evidence],
        "input_budget_limit": model.settings.llm_input_token_budget,
        "budget_checks": [],
    }
    for count in range(len(evidence), 0, -1):
        chosen = evidence[:count]
        prompt, projected = product_prompt(bond, chosen)
        check = {
            "context_count": count,
            "input_bound": prompt_input_bound(prompt, schema),
            "prompt_hash": digest(
                [{"role": message.type, "content": message.content} for message in prompt]
            ),
        }
        selection["budget_checks"].append(check)
        try:
            bound = model.budget(prompt, schema)
        except AppError as error:
            if error.code != "CONTEXT_BUDGET_EXCEEDED":
                raise
            check["error_code"] = error.code
            if count == 1:
                selection["omission_reason"] = error.code
                raise AppError(
                    error.code,
                    "單一完整原文上下文與必要事實仍超過輸入預算，未呼叫模型。",
                    422,
                    {"evidence_selection": selection},
                ) from error
            continue
        check["error_code"] = None
        selection.update(
            selected_count=count,
            selected_context_ids=[item["id"] for item in chosen],
            omitted_context_ids=[item["id"] for item in evidence[count:]],
            selected_input_bound=bound if isinstance(bound, int) else check["input_bound"],
            selected_prompt_hash=check["prompt_hash"],
            omission_reason="CONTEXT_BUDGET_EXCEEDED" if count < len(evidence) else None,
        )
        return prompt, projected, chosen, selection
    raise AssertionError("unreachable whole-context preflight")


def restore_product_references(narrative, evidence, *, inventory_evidence=None, inventory=None):
    aliases = {f"S{i}": item["id"] for i, item in enumerate(evidence, 1)}
    sections = []
    for section in narrative.sections:
        # Unknown refs must stay impossible primary identifiers. The existing
        # validator records UNKNOWN_CITATION and persists the failed draft.
        values = section.model_dump()
        values["evidence_chunk_ids"] = [
            aliases.get(ref, "unresolved-source-ref:" + ref)
            for ref in section.evidence_chunk_ids
        ]
        if "source_numbers" in values:
            values["source_numbers"] = [{**number, "source_ref": aliases.get(number["source_ref"], "unresolved-source-ref:" + number["source_ref"])} for number in values["source_numbers"]]
        if isinstance(narrative, InventoryFullProductNarrative):
            from bond_agent.generation.number_inventory import materialize_section
            values = materialize_section(values, inventory_evidence if inventory_evidence is not None else evidence, inventory=inventory)
        sections.append(values)
    extra = {}
    if hasattr(narrative, "omitted_sources"):
        extra["omitted_sources"] = [{**item.model_dump(), "source_ref": aliases.get(item.source_ref, "unresolved-source-ref:" + item.source_ref)} for item in narrative.omitted_sources]
    resolved_type = (ResolvedInventoryFullProductNarrative if isinstance(narrative, InventoryFullProductNarrative)
                     else ResolvedFullProductNarrative if isinstance(narrative, FullProductNarrative) else type(narrative))
    return resolved_type(sections=sections, **extra)



def full_product_prompt(bond, evidence, *, inventory_evidence=None, inventory=None):
    from bond_agent.generation.number_inventory import (
        build_inventory,
        inventory_catalog,
    )
    from bond_agent.generation.policies import FULL_PRODUCT_POLICY
    projected = [{"source_ref": f"S{i}", "text": item["text"]} for i, item in enumerate(evidence, 1)]
    schema = InventoryFullProductNarrative.model_json_schema()
    from bond_agent.generation.product_fields import PRODUCT_FACT_FIELDS
    example = {"sections": [{"title": "發行基本條件", "text": "{{fact:coupon_rate_pct}}。", "evidence_chunk_ids": ["S1"],
                            "fact_refs": [], "source_numbers": []}], "omitted_sources": []}
    slots = "合法fact槽（只能使用facts已有值者）：" + "、".join("{{fact:" + field + "}}" for field in PRODUCT_FACT_FIELDS) + "。"
    system = FULL_PRODUCT_POLICY + slots + "JSON_SCHEMA:\n" + json.dumps(schema, ensure_ascii=False, separators=(",", ":")) + "\nVALID_JSON_EXAMPLE:\n" + json.dumps(example, ensure_ascii=False, separators=(",", ":"))
    aliases = {item["id"]: f"S{index}" for index, item in enumerate(evidence, 1)}
    if inventory is None:
        inventory = {item["ref"]: item for item in build_inventory(inventory_evidence if inventory_evidence is not None else evidence)}
    catalog = [{**item, "source_ref": aliases[item["source_ref"]]} for item in inventory_catalog(list(inventory.values())) if item["source_ref"] in aliases]
    human = {"subject": {"bond_id": bond["id"], "bond_code": bond["bond_code"]}, "facts": bond["facts"], "sources": projected,
             "number_inventory": catalog}
    return [SystemMessage(content=system), HumanMessage(content=json.dumps(human, ensure_ascii=False))], projected


def full_product_batches(bond, evidence, model):
    """Preflight every complete context; partition, never discard a tail."""
    from bond_agent.rag.limits import MAX_CITATION_JSON_BYTES, require_budget
    if not evidence:
        raise AppError("NEEDS_DATA", "沒有可整理的完整原文。", 409)
    from bond_agent.generation.number_inventory import build_inventory
    inventory = {item["ref"]: item for item in build_inventory(evidence)}
    schema = InventoryFullProductNarrative.model_json_schema()
    batches, start, checks = [], 0, []
    output_bound = getattr(model.settings, "llm_max_output_tokens", 2048)
    while start < len(evidence):
        accepted = None
        # The per-batch source count also bounds model output and review cost.
        for count in range(min(4, len(evidence) - start), 0, -1):
            chosen = evidence[start:start + count]
            if count > 1 and sum(len(item["text"]) for item in chosen) > output_bound:
                continue
            require_budget("batch_citation_json_bytes", len(json.dumps(chosen, ensure_ascii=False).encode()), MAX_CITATION_JSON_BYTES)
            prompt, projected = full_product_prompt(bond, chosen, inventory_evidence=evidence, inventory=inventory)
            check = {"start": start, "context_count": count, "input_bound": prompt_input_bound(prompt, schema)}
            checks.append(check)
            try:
                bound = model.budget(prompt, schema)
            except AppError as error:
                check["error_code"] = error.code
                if error.code != "CONTEXT_BUDGET_EXCEEDED":
                    raise
                if count == 1:
                    selection = {"profile": FULL_PRODUCT_PROFILE, "candidate_count": len(evidence), "selected_count": 0,
                                 "selected_context_ids": [], "omitted_context_ids": [e["id"] for e in evidence], "budget_checks": checks}
                    raise AppError(error.code, "單一完整上下文仍超過輸入預算，未呼叫模型。", 422, {"evidence_selection": selection}) from error
                continue
            check["error_code"] = None
            accepted = {"prompt": prompt, "model_evidence": projected, "evidence": chosen, "inventory_evidence": evidence, "inventory": inventory,
                        "input_bound": bound, "context_ids": [e["id"] for e in chosen], "source_characters": sum(len(item["text"]) for item in chosen), "output_token_limit": output_bound}
            break
        batches.append(accepted)
        start += len(accepted["evidence"])
    return batches


def direct_translation_prompt(bond, evidence):
    """Lightweight prompt for local small models (gemma4:e4b / qwen3.5:4b)."""
    projected = [
        {
            "source_ref": f"S{i}",
            "title": item.get("title", ""),
            "anchor": item.get("page_or_anchor", ""),
            "text": item["text"],
        }
        for i, item in enumerate(evidence, 1)
    ]
    compact_facts = {
        k: bond["facts"].get(k)
        for k in (
            "issuer_name",
            "currency",
            "coupon_rate_pct",
            "issue_date",
            "maturity_date",
            "payment_frequency",
            "day_count",
            "seniority",
            "callable",
        )
        if bond["facts"].get(k) is not None
    }
    human = {
        "subject": {"bond_code": bond["bond_code"]},
        "facts": compact_facts,
        "sources": projected,
    }
    return [
        SystemMessage(content=DIRECT_TRANSLATION_POLICY),
        HumanMessage(content=json.dumps(human, ensure_ascii=False)),
    ], projected


def direct_translation_batches(bond, evidence, model):
    """Partition all source contexts into small-model friendly batches (no inventory bloat)."""
    if not evidence:
        raise AppError("NEEDS_DATA", "沒有可整理的完整原文。", 409)
    schema = DirectTranslationNarrative.model_json_schema()
    batches, start = [], 0
    # Keep each batch comfortably within small-model output length (~3200 chars of English source)
    max_batch_chars = max(2400, min(4200, getattr(model.settings, "llm_max_output_tokens", 2048) * 2))
    while start < len(evidence):
        accepted = None
        for count in range(min(3, len(evidence) - start), 0, -1):
            chosen = evidence[start : start + count]
            if count > 1 and sum(len(item["text"]) for item in chosen) > max_batch_chars:
                continue
            prompt, projected = direct_translation_prompt(bond, chosen)
            try:
                bound = model.budget(prompt, schema)
            except AppError as error:
                if error.code != "CONTEXT_BUDGET_EXCEEDED" or count == 1:
                    raise
                continue
            accepted = {
                "prompt": prompt,
                "model_evidence": projected,
                "evidence": chosen,
                "input_bound": bound,
                "context_ids": [e["id"] for e in chosen],
            }
            break
        batches.append(accepted)
        start += len(accepted["evidence"])
    return batches


def restore_direct_references(narrative, evidence):
    aliases = {f"S{i}": item["id"] for i, item in enumerate(evidence, 1)}
    sections = []
    for section in narrative.sections:
        ids = [
            aliases[ref]
            for ref in dict.fromkeys(section.evidence_chunk_ids)
            if ref in aliases
        ]
        if not ids:
            ids = [evidence[0]["id"]]
        sections.append(
            {
                "title": section.title.strip(),
                "text": section.text.strip(),
                "evidence_chunk_ids": ids,
                "fact_refs": [],
            }
        )
    return sections


def screen_summary(sections):
    """Build concise UI summary cards from translated sections (screen=summary, file=full)."""
    from copy import deepcopy
    chosen, size = [], 0
    for section in sections:
        text = section.get("text", "").strip()
        length = len(text)
        if 0 < length <= 240 and size + length <= 600:
            chosen.append(deepcopy(section))
            size += length
        elif length > 240 and size < 520:
            # Summarize long section cleanly to first 1-2 sentences for screen preview
            snippet = text[:200]
            cut = max(snippet.rfind("。"), snippet.rfind("；"))
            preview = snippet[: cut + 1] if cut >= 40 else snippet.rstrip() + "…"
            chosen.append(
                {
                    **deepcopy(section),
                    "text": preview,
                    "projection": "excerpt",
                }
            )
            size += len(preview)
        if len(chosen) == 3:
            break
    if chosen:
        return chosen
    return [{"title": section["title"], "text": "", "evidence_chunk_ids": list(section["evidence_chunk_ids"]),
             "fact_refs": [], "projection": "heading"} for section in sections[:3]]


def verify_product_omission(omission, source, model, subject):
    from bond_agent.generation.model import ResolvedOmittedProductSource
    from bond_agent.generation.omission_units import verify_omission

    try:
        request = ResolvedOmittedProductSource.model_validate(omission)
    except (ValueError, TypeError) as error:
        raise AppError("OMISSION_REQUEST_INVALID", "省略請求只能指定原文來源與理由，不得自帶證據。", 422) from error
    if request.source_ref != source.get("id"):
        raise AppError("UNKNOWN_CITATION", "省略請求不是指定的原文來源。", 422)
    return verify_omission(request.model_dump(), source, model, subject, quote_origin="server_selected_context")
