"""Readable transport names from a report's immutable content, never its path."""

import re
import unicodedata
from uuid import UUID

from bond_agent.errors import AppError

MAX_FILENAME_BYTES = 180


def _bounded(value, budget):
    return value.encode("utf-8")[:budget].decode("utf-8", errors="ignore").strip("-._")


def _part(value, budget):
    if value is None:
        return ""
    value = unicodedata.normalize("NFKC", str(value))
    safe = "".join(
        character
        if unicodedata.category(character)[0] in {"L", "M", "N"}
        or character in "-._"
        else "-"
        for character in value
    )
    return _bounded(re.sub("-+", "-", safe), budget)


def product_download_filename(document, extension, *, historical=False):
    if extension not in {"md", "html", "docx"}:
        raise AppError("INVALID_FORMAT", "不支援的文件格式。", 422)
    content = document.get("content") or {}
    facts = content.get("facts") or {}
    identifier = str(UUID(str(document["id"])))
    coupon = facts.get("coupon_rate_pct")
    parts = [
        "BondScribe",
        _part(facts.get("issuer_name"), 42),
        _part(facts.get("currency"), 8),
        _part(str(coupon) + "pct", 25) if coupon is not None else "",
        _part(facts.get("maturity_date"), 10),
        _part(content.get("bond_code") or document.get("bond_code"), 64),
    ]
    # Retain the whole UUID so two reports with identical financial metadata
    # cannot overwrite one another when downloaded to the same directory.
    suffix = ("-historical" if historical else "") + "-v" + identifier + "." + extension
    stem = "-".join(part for part in parts if part)
    return _bounded(stem, MAX_FILENAME_BYTES - len(suffix.encode())) + suffix
