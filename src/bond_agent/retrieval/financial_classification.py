"""Narrow nominal debt-class consistency against versioned server facts.

This is field normalization, not query routing or a general language verifier.
Relative/effective/structural priority and guarantees still require the original
source judge. Only bounded explicit classification predicates are compared.
"""

import re
import unicodedata

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.generation.policies import FINANCIAL_CLASSIFICATION_PROFILE

_TRADITIONAL = str.maketrans(
    "该据为无担债务级优顺偿还构发与们将属于结负证这类档",
    "該據為無擔債務級優順償還構發與們將屬於結負證這類檔",
)
_HYPHENS = str.maketrans({"\u2010": "-", "\u2011": "-"})
_TERM = re.compile(
    r"(?P<local_not>\bnot\s+)?(?P<term>"
    r"\bsenior[ -]+subordinated\b|\bnon[ -]+subordinated\b|"
    r"\bunsubordinated\b|\bsubordinated\b|\bunsecured\b|\bsecured\b|\bsenior\b|"
    r"非次順位|非次級|次順位|次級|無擔保|有擔保|優先|高級)"
)
_VALUES = {
    "senior subordinated": ("rank", "subordinated"),
    "non subordinated": ("rank", "unsubordinated"),
    "unsubordinated": ("rank", "unsubordinated"),
    "subordinated": ("rank", "subordinated"),
    "senior": ("rank", "unsubordinated"),
    "非次順位": ("rank", "unsubordinated"),
    "非次級": ("rank", "unsubordinated"),
    "次順位": ("rank", "subordinated"),
    "次級": ("rank", "subordinated"),
    "優先": ("rank", "unsubordinated"),
    "高級": ("rank", "unsubordinated"),
    "unsecured": ("security", "unsecured"),
    "secured": ("security", "secured"),
    "無擔保": ("security", "unsecured"),
    "有擔保": ("security", "secured"),
}
_FIELD = r"(?:償還順位|清償順位|受償順位|債務分類|擔保分類|順位)"
_DEBT_NOUN = r"(?:債務|債券|票據|\b(?:debt|obligations?|notes?|bonds?)\b)"
_RELATIVE = re.compile(
    r"^(?:在結構上|結構上|實質上|實質|有效地|有效|相對|相較|對於|就|"
    r"(?:effectively|structurally)\s+(?:subordinated|junior)|junior\s+to)"
)
_UNCERTAIN = re.compile(r"可能|或許|也許|未必|不一定|\b(?:may|might|could|possibly)\b")


def _text(value):
    return " ".join(
        "".join(
            char
            for char in unicodedata.normalize("NFKC", value).translate(_TRADITIONAL).translate(_HYPHENS)
            if unicodedata.category(char) != "Cf"
        ).casefold().split()
    )


def _terms(value, negated=False):
    return [
        {
            "axis": _VALUES[re.sub(r"[ -]+", " ", match["term"])][0],
            "value": _VALUES[re.sub(r"[ -]+", " ", match["term"])][1],
            "negated": bool(negated) ^ bool(match["local_not"]),
        }
        for match in _TERM.finditer(value)
    ]


def normalize_seniority(value):
    """Normalize supported field labels; unknown never becomes senior."""
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = _text(value)
    residue = _TERM.sub("", normalized)
    residue = re.sub(r"\b(?:and|debt|obligations?|notes?|bonds?)\b|[且及和、的之\s.,]", "", residue)
    if residue:
        return None
    result = {"rank": None, "security": None}
    for term in _terms(normalized):
        item = term["value"]
        if term["negated"]:
            if term["axis"] != "rank" or item != "subordinated":
                return None
            item = "unsubordinated"
        previous = result[term["axis"]]
        if previous is not None and previous != item:
            return None
        result[term["axis"]] = item
    return result if any(result.values()) else None


def _authority(subject):
    return {
        "field": "seniority",
        "value": subject.get("seniority"),
        "terms_revision": subject.get("terms_revision"),
        "terms_fact_hash": subject.get("terms_fact_hash"),
    }


def _error(code, message, **details):
    return AppError(code, message, 422, {"field": "seniority", "requires_reupload": False, **details})


def _nominal_fragment(value, *, field=False):
    """Accept a complete class label, never an arbitrary clause with a keyword.

    A bare declaration must end with a debt noun; a named classification field
    may contain just its label. Other issuers and relative-priority clauses
    leave non-label residue and remain the source judge's responsibility.
    """
    if not _TERM.search(value) or (not field and not re.search(_DEBT_NOUN + r"$", value)):
        return False
    residue = _TERM.sub("", value)
    residue = re.sub(_DEBT_NOUN, "", residue)
    return not re.sub(r"\b(?:and)\b|[且及和、的之\s&]", "", residue)


def _claims(text, subject):
    # Stop each nominal object at its own debt noun or clause boundary, so a
    # later secured comparator cannot reclassify the selected unsecured note.
    identities = [re.escape(_text(subject[key])) for key in ("bond_code", "isin") if subject.get(key)]
    own = r"(?:本(?:債券|票據|券)|該(?:債券|票據|券)|此(?:債券|票據)|這(?:些|支|檔)(?:債券|票據)|本系列(?:(?:的|之)?(?:債券|票據))?|(?:the|these|this|our)\s+(?:notes?|bonds?))"
    if identities:
        own = "(?:" + own + "|" + "|".join(identities) + ")"
    predicate = re.compile(
        own + r"\s*(?:(?:的|之)\s*" + _FIELD + r")?\s*"
        r"(?P<modal>可能|未必|不一定|may\s+be|might\s+be)?\s*"
        r"(?P<verb>並非|並不是|不是|不屬於|不構成|將是|將為|屬於|構成|是|為|屬|will\s+be|shall\s+be|are|is|constitutes?)\s*"
        r"(?P<object>.*)"
    )
    unresolved = re.compile(
        r"^(?:(?:其|它|這些|這支)\s*(?:為|是)|(?:可能|或許|也許)\s*(?:為|是))\s*(?P<object>.*)$"
    )
    heading = False
    results = []
    for line in text.splitlines():
        normalized = _text(re.sub(r"^\s*#+\s*", "", line))
        if re.fullmatch(_FIELD + r"[:：]?", normalized):
            heading = True
            continue
        for clause in re.split(r"[。.!?！？;；,，]", normalized):
            if not clause.strip():
                continue
            match = predicate.search(clause)
            field_fragment = re.match(r"^" + _FIELD + r"\s*[:：]\s*(.*)$", clause)
            if match:
                value = match["object"]
                negative = match["verb"] in {"並非", "並不是", "不是", "不屬於", "不構成"}
                modal = bool(match["modal"])
            elif field_fragment or _nominal_fragment(clause.strip(), field=heading):
                value = field_fragment[1] if field_fragment else clause
                negative, modal = False, False
            else:
                ambiguous = unresolved.match(clause.strip())
                if ambiguous and _nominal_fragment(ambiguous["object"].strip()):
                    raise _error("FINANCIAL_CLASSIFICATION_UNCLEAR", "本券債務分類的指代或條件尚不明確，系統未採用此分類敘述。", reason="unclear_nominal_classification")
                continue
            value = re.sub(r"^(?:(?:我們|本公司|發行人)(?:的|之)|our\s+|the\s+issuer's\s+)", "", value.strip())
            if _RELATIVE.match(value):
                continue
            value = re.split(r"\b(?:but|however)\b|但|惟|然而", value, maxsplit=1)[0]
            noun = re.search(_DEBT_NOUN, value)
            if noun:
                value = value[: noun.end()]
            found = _terms(value, negative)
            if not found:
                continue
            if negative and len(found) > 1:
                raise _error("FINANCIAL_CLASSIFICATION_UNCLEAR", "複合債務分類的否定範圍尚不明確，系統未採用此分類敘述。", reason="unclear_joint_class_negation")
            if (
                not noun
                and not heading
                and not field_fragment
                and all(item["axis"] == "rank" and item["value"] == "unsubordinated" for item in found)
                and normalize_seniority(value) is None
            ):
                # "優先研究標的" is a research preference, not the nominal
                # classification "優先債務". Do not route by a single word.
                continue
            if modal or _UNCERTAIN.search(value):
                raise _error("FINANCIAL_CLASSIFICATION_UNCLEAR", "本券債務分類的指代或條件尚不明確，系統未採用此分類敘述。", reason="unclear_nominal_classification")
            if re.search(r"部分(?:有擔保|無擔保)|partially\s+(?:secured|unsecured)", value):
                raise _error("FINANCIAL_CLASSIFICATION_UNCLEAR", "本券債務分類超出已驗證的欄位表示，系統未採用此分類敘述。", reason="unsupported_nominal_classification")
            results.extend(found)
        heading = False
    return results


def _compare(claims, subject):
    expected = normalize_seniority(subject.get("seniority"))
    if claims and (
        expected is None
        or not isinstance(subject.get("terms_revision"), int)
        or not subject.get("terms_fact_hash")
    ):
        raise _error("FINANCIAL_FIELD_UNVERIFIED", "債務分類欄位尚未完成系統解析或版本確認，未採用此分類敘述。", reason="system_field_not_parsed")
    for claim in claims:
        actual = expected[claim["axis"]]
        if actual is None:
            raise _error("FINANCIAL_FIELD_UNVERIFIED", "債務分類欄位尚未完成系統解析，未採用此分類敘述。", reason="system_field_not_parsed")
        matches = actual == claim["value"]
        if matches == claim["negated"]:
            raise _error("FINANCIAL_FACT_CONFLICT", "敘述中的本券債務分類與已核對欄位矛盾，已撤回該內容。", reason="nominal_classification_conflict", expected=expected, claim=claim)


def check_financial_classification(units, subject):
    claims = []
    for unit in units:
        claims.extend({**claim, "statement_id": unit["statement_id"]} for claim in _claims(unit["text"], subject))
    _compare(claims, subject)
    authority = _authority(subject)
    return {"policy": FINANCIAL_CLASSIFICATION_PROFILE, "status": "passed", "coverage": "explicit_nominal_debt_class_only", "authority": authority, "authority_hash": digest(authority), "checked_units": len(units), "claims": claims}


def financial_classification_current(value, subject, units=None):
    try:
        if not isinstance(value, dict) or value.get("policy") != FINANCIAL_CLASSIFICATION_PROFILE or value.get("status") != "passed":
            return False
        if value.get("authority") != _authority(subject) or value.get("authority_hash") != digest(_authority(subject)):
            return False
        if type(value.get("checked_units")) is not int or not 0 <= value["checked_units"] <= 100:
            return False
        if units is not None and value["checked_units"] != units:
            return False
        claims = value.get("claims")
        if not isinstance(claims, list) or len(claims) > 400:
            return False
        allowed = {"rank": {"subordinated", "unsubordinated"}, "security": {"secured", "unsecured"}}
        if any(not isinstance(claim, dict) or claim.get("axis") not in allowed or claim.get("value") not in allowed[claim["axis"]] or type(claim.get("negated")) is not bool or type(claim.get("statement_id")) is not int or not 1 <= claim["statement_id"] <= value["checked_units"] for claim in claims):
            return False
        _compare(claims, subject)
        return True
    except (AppError, KeyError, TypeError, ValueError):
        return False
