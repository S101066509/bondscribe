"""Bounded source-owned literal spans for the automatic Full wire only.

This inventories original spellings; it never converts a date, amount, unit,
identifier, sign or separator. Unsupported digit-bearing forms fail explicitly.
The historical SourceNumber schema and shared financial guards remain separate.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import date

from bond_agent.automation.extraction import DATE, MONTH
from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.generation.policies import FULL_NUMBER_INVENTORY_PROFILE
from bond_agent.generation.product_fields import source_numeric_literal_in_quote
from bond_agent.rag.limits import MAX_CHUNKS, MAX_CONTEXT_CHARS, require_budget

MAX_LITERALS_PER_CONTEXT = 128
MAX_LITERAL_CHARACTERS = 100
MAX_INVENTORY_LITERALS = MAX_CHUNKS * MAX_LITERALS_PER_CONTEXT

_MONTH_DAY = MONTH + r"\s+[0-9]{1,2}(?![A-Za-z0-9])"
_FULL_DATE = re.compile(
    r"\b(?P<month>" + MONTH + r")\s+(?P<day>[0-9]{1,2})(?:,\s*|\s+)(?P<year>[0-9]{4})(?![A-Za-z0-9])", re.IGNORECASE
)
_RECURRING = re.compile(
    r"\b" + _MONTH_DAY + r"(?:\s*(?:and|,)\s*" + _MONTH_DAY + r")+\s+of\s+each\s+year\b", re.IGNORECASE
)
_MONTH_DAY_DATE = re.compile(r"\b" + _MONTH_DAY, re.IGNORECASE)
_ISO_DATE = re.compile(r"(?<![A-Za-z0-9_])[0-9]{4}-[0-9]{2}-[0-9]{2}(?![A-Za-z0-9_])")
_MONTH_COMPONENT = re.compile(r"(" + MONTH + r")\s+([0-9]{1,2})", re.IGNORECASE)
_MONTHS = {name.lower(): index for index, name in enumerate(
    ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"), 1
)}

_SPACE = r"[ \t\u00a0\u202f\u2009]"
_SIGN = r"[+−\-－＋–—﹣﹢⁻‒‐‑﹘]"
_INTEGER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,3}(?:" + _SPACE + r"[0-9]{3})+|[0-9]+)"
_DECIMAL = r"(?:" + _INTEGER + r"(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+\-−]?[0-9]+)?"
_PREFIX = r"(?:" + _SIGN + _SPACE + r"*[$€£]?" + _SPACE + r"*|[$€£]" + _SPACE + r"*" + _SIGN + r"?" + _SPACE + r"*)?"
_UNIT = r"(?:%|bps\b|basis\s+points?\b|percent\b|(?:business\s+)?days?\b|months?\b|years?\b|thousand\b|million\b|billion\b|trillion\b)"
_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_])" + _PREFIX + _DECIMAL
    + r"(?:[/⁄:\-–—−]" + _SPACE + r"*" + _DECIMAL + r")*"
    + r"(?:" + _SPACE + r"+[0-9]+" + _SPACE + r"*[/⁄]" + _SPACE + r"*[0-9]+)?"
    + r"(?:\s*" + _UNIT + r")?", re.IGNORECASE
)
_IDENTIFIER = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z0-9]+(?:[./:_+\-−][A-Za-z0-9]+)*(?:\([A-Za-z0-9]+\))*"
)
_FILE_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9_])[0-9]{3}-[0-9]{6}(?![A-Za-z0-9_])")
_CUSIP = re.compile(r"(?<![A-Za-z0-9_])[A-Z0-9]{6}[ \t]+[A-Z0-9]{2}[0-9](?![A-Za-z0-9_])")
_TREASURY_SPREAD = re.compile(r"\bT\s*\+\s*" + _DECIMAL + r"(?:\s*(?:bps\b|basis\s+points?\b))?", re.IGNORECASE)
# A displayed tick-price/yield pair is one original tuple literal. Preserve the
# plus and slash; do not convert ticks or assign either part a scalar meaning.
_TREASURY_TICK_PAIR = re.compile(r"(?<![A-Za-z0-9_])[0-9]{2,3}-[0-9]{2}\+\s*/\s*[0-9]+(?:\.[0-9]+)?%")


def _unsupported():
    return AppError("SOURCE_LITERAL_INVENTORY_UNSUPPORTED", "原文包含本版無法完整辨識的數值字面，未裁切或省略。", 422)


def _validate_date(value):
    try:
        if _ISO_DATE.fullmatch(value):
            date.fromisoformat(value)
        elif full := _FULL_DATE.fullmatch(value):
            date(int(full["year"]), _MONTHS[full["month"].lower()], int(full["day"]))
        else:
            for month, day in _MONTH_COMPONENT.findall(value):
                date(2000, _MONTHS[month.lower()], int(day))
    except ValueError:
        raise _unsupported() from None


def _literals(text):
    if any(char.isdigit() and char not in "0123456789" for char in text):
        raise _unsupported()
    candidates = []
    for pattern in (_RECURRING, _FULL_DATE, DATE, _ISO_DATE, _MONTH_DAY_DATE):
        candidates.extend((m.start(), m.end(), 0, "date") for m in pattern.finditer(text))
    for pattern in (_FILE_IDENTIFIER, _CUSIP, _TREASURY_SPREAD):
        candidates.extend((m.start(), m.end(), 1, "identifier") for m in pattern.finditer(text))
    candidates.extend((m.start(), m.end(), 1, "number") for m in _TREASURY_TICK_PAIR.finditer(text))
    candidates.extend((m.start(), m.end(), 2, "number") for m in _NUMBER.finditer(text))
    candidates.extend(
        (m.start(), m.end(), 3, "identifier") for m in _IDENTIFIER.finditer(text)
        if re.search(r"[A-Za-z]", m[0]) and re.search(r"[0-9]", m[0])
    )
    covered, selected, end = bytearray(len(text)), [], 0
    for start, stop, _priority, kind in sorted(candidates, key=lambda item: (item[0], -(item[1] - item[0]), item[2])):
        if start < end:
            continue
        value = text[start:stop]
        if len(value) > MAX_LITERAL_CHARACTERS or not source_numeric_literal_in_quote(value, text, bounds=(start, stop)):
            raise _unsupported()
        if kind == "date":
            _validate_date(value)
        selected.append((start, stop, kind))
        covered[start:stop] = b"\1" * (stop - start)
        end = stop
    if any(char.isdigit() and not covered[index] for index, char in enumerate(text)):
        raise _unsupported()
    require_budget("inventory_literals_per_context", len(selected), MAX_LITERALS_PER_CONTEXT)
    return selected


def build_inventory(evidence):
    if not isinstance(evidence, Sequence) or isinstance(evidence, (str, bytes)):
        raise _unsupported()
    require_budget("inventory_contexts", len(evidence), MAX_CHUNKS)
    records, identifiers = [], set()
    for source in evidence:
        if not isinstance(source, Mapping) or not isinstance(source.get("id"), str) or not source["id"] or not isinstance(source.get("text"), str) or source["id"] in identifiers:
            raise _unsupported()
        identifiers.add(source["id"])
        text = source["text"]
        require_budget("inventory_context_characters", len(text), MAX_CONTEXT_CHARS)
        for start, end, kind in _literals(text):
            records.append({
                "ref": "N" + str(len(records) + 1), "source_ref": source["id"],
                "value": text[start:end], "kind": kind,
                "literal_span": {"start": start, "end": end}, "quote": text,
                "source_quote_span": {"start": 0, "end": len(text)},
                "inventory_profile": FULL_NUMBER_INVENTORY_PROFILE,
            })
            require_budget("inventory_literals", len(records), MAX_INVENTORY_LITERALS)
    inventory_hash = digest({"profile": FULL_NUMBER_INVENTORY_PROFILE, "sources": evidence, "literals": records})
    return [{**record, "inventory_hash": inventory_hash} for record in records]


def inventory_catalog(records):
    return [{key: record[key] for key in ("ref", "source_ref", "value", "kind")} for record in records]


def _inventory_index(evidence, inventory):
    # Only server callers pass this request-local map; model catalogues are never
    # accepted as authority. Currentness callers build it from actual index rows.
    return inventory if inventory is not None else {item['ref']: item for item in build_inventory(evidence)}


def require_inventory_binding(binding, evidence, *, inventory=None):
    index = _inventory_index(evidence, inventory)
    expected = index.get(binding.get('ref'))
    if expected is None:
        raise AppError('SOURCE_NUMBER_BINDING_MISMATCH', '條款數值不屬於目前原文清單。', 422)
    for key in ('literal_span', 'source_quote_span'):
        span = binding.get(key)
        if not isinstance(span, dict) or set(span) != {'start', 'end'} or any(type(span.get(part)) is not int for part in ('start', 'end')):
            raise AppError('SOURCE_NUMBER_BINDING_MISMATCH', '條款數值位置不符原文。', 422)
    supplied = {key: value for key, value in binding.items() if key != 'model_quote'}
    if supplied != expected or ('model_quote' in binding and binding['model_quote'] != expected['quote']):
        raise AppError('SOURCE_NUMBER_BINDING_MISMATCH', '條款數值與目前完整原文清單不符。', 422)


def materialize_section(section, evidence, *, inventory=None):
    from copy import deepcopy

    if section.get('fact_refs') or section.get('source_numbers'):
        raise AppError('SOURCE_NUMBER_BINDING_MISMATCH', '模型不得填寫伺服器綁定欄位。', 422)
    index = _inventory_index(evidence, inventory)
    template = section['text']
    refs = list(dict.fromkeys(re.findall(r'\{\{number:(N[1-9][0-9]*)\}\}', template)))
    bindings = []
    for ref in refs:
        record = index.get(ref)
        if record is None or record['source_ref'] not in section.get('evidence_chunk_ids', []):
            raise AppError('SOURCE_NUMBER_BINDING_MISMATCH', '條款數值須來自本節引用的原文清單。', 422)
        bindings.append(deepcopy(record))
    return {**section, 'fact_refs': list(dict.fromkeys(re.findall(r'\{\{fact:([a-z_]+)\}\}', template))), 'source_numbers': bindings}
