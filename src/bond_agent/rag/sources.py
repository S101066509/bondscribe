"""Source lifecycle, separate from indexing status; no implicit revision fallback."""

from bond_agent.errors import AppError


def applicable(documents):
    documents = list(documents)
    latest = {}
    for doc in documents:
        if (
            doc.source_key not in latest
            or doc.revision > latest[doc.source_key].revision
        ):
            latest[doc.source_key] = doc
    active = {d.id: d for d in latest.values() if d.lifecycle == "active"}
    by_id = {d.id: d for d in documents}

    def replacement_available(doc, seen):
        if doc.source_key in seen:
            return False
        seen = seen | {doc.source_key}
        if doc.lifecycle == "active":
            return True
        target = by_id.get(doc.replacement_id) if doc.lifecycle == "replaced" else None
        return bool(target and replacement_available(latest[target.source_key], seen))

    for doc in latest.values():
        if not doc.required or doc.lifecycle == "active":
            continue
        if doc.lifecycle == "replaced" and replacement_available(doc, set()):
            continue
        raise AppError(
            "REQUIRED_SOURCE_UNAVAILABLE",
            "必要原文最新版本無法使用，請管理者修正來源或確認替代對照。",
            409,
            {"document_id": str(doc.id), "error_code": doc.parse_error.get("code")},
        )
    return list(active.values())
