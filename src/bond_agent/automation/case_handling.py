"""Derived operational disposition; no approval or mutation of source evidence."""

import json

TERMINAL = {"collected", "supporting", "resolved", "succeeded", "excluded"}
SKIPPED = {"UNSUPPORTED_PRODUCT", "FUTURE_ISSUANCE"}
SOURCE_STOPPED = {
    "SOURCE_DISABLED",
    "TARGET_EXCLUDED",
    "CASE_EXCLUDED",
    "ADMIN_EXCLUDED",
}
SOURCE_UPDATE = {
    "SOURCE_RECHECK_REQUIRED",
    "TERMS_RECHECK_REQUIRED",
    "STALE_TERMS_RECHECK",
    "NORMAL_TERMS_RECHECK",
    "ORIGINAL_INPUT_REQUIRED",
    "FACT_VERSION_UNCONFIRMED",
}
SOURCE_ERRORS = {
    "SOURCE_UNAVAILABLE",
    "SOURCE_FETCH_FAILED",
    "NETWORK_ERROR",
    "SOURCE_RATE_LIMITED",
    "SOURCE_REDIRECT_LIMIT",
    "SOURCE_URL_BLOCKED",
    "DISCOVERY_REQUEST_BUDGET",
    "DISCOVERY_BYTES_BUDGET",
}
METADATA = {
    "COMPANY_MAPPING_CONFLICT",
    "COMPANY_MAPPING_REQUIRED",
    "COMPANY_MAPPING_MISMATCH",
    "SOURCE_MAPPING_REQUIRED",
    "ISSUER_COUNTRY_REQUIRED",
    "ISSUER_CHANGED",
    "INVALID_CIK",
    "AMBIGUOUS_BOND_MAPPING",
}
POLICY = {
    "SOURCE_POLICY_REQUIRED",
    "SOURCE_QUARANTINED",
    "REQUIRED_SOURCE_UNAVAILABLE",
    "REPLACEMENT_REQUIRED",
}
PARSING = {
    "TARGET_CHANGED",
    "SOURCE_FIELD_CONFLICT",
    "SOURCE_FIELD_EVIDENCE_INVALID",
    "NO_SUPPORTED_TERMS_FOUND",
    "AMBIGUOUS_TERMS",
    "DOCUMENT_PARSE_FAILED",
    "UNSUPPORTED_MEDIA_TYPE",
    "SOURCE_BUDGET_EXCEEDED",
    "SOURCE_TOO_LARGE",
    "CONTEXT_BUDGET_EXCEEDED",
    "ATTACHMENT_BUDGET",
    "EMBEDDING_INPUT_TOO_LONG",
    "RAW_CORRUPTED",
}
GENERATION = {
    "GENERATION_FAILED",
    "VALIDATION_FAILED",
    "UNSUPPORTED_CLAIM",
    "UNKNOWN_CITATION",
    "UNBOUND_FACT_VALUE",
    "FACT_BINDING_MISMATCH",
    "MODEL_SCHEMA_FAILED",
    "MODEL_OUTPUT_INCOMPLETE",
    "OUTPUT_INCOMPLETE",
    "MODEL_UNAVAILABLE",
    "MODEL_CONFIG_INVALID",
    "JOB_MODEL_MODE_MISMATCH",
    "JOB_MODEL_CONFIG_MISMATCH",
    "SCHEMA_INVALID",
}


def _issues(reason, details):
    values = details.get("failures", [])
    values = values if isinstance(values, list) else []
    failures = [
        value
        for value in values
        if isinstance(value, dict)
        and isinstance(value.get("reason"), str)
        and value["reason"]
    ]
    # Early parse/metadata returns historically left the preceding attempt's
    # tranche failures in details. Do not treat a conflicting old list as proof
    # that this attempt needs another document.
    if failures and reason and reason not in {value["reason"] for value in failures}:
        failures = []
    if not failures:
        failures = [{"reason": reason}] if reason else [{"reason": "UNKNOWN"}]
    seen, result = set(), []
    for failure in failures:
        identity = json.dumps(failure, sort_keys=True, default=str)
        if identity not in seen:
            seen.add(identity)
            result.append(failure["reason"])
    return result


def case_handling(
    status,
    reason,
    details,
    *,
    has_original,
    imported_count,
    paired_target,
    target_stopped=False,
):
    """Classify current work using scoped metadata, never parser/model guesses."""
    details = details if isinstance(details, dict) else {}
    result = {
        "state": "unknown",
        "stage": "source",
        "needs_attention": True,
        "has_original": has_original,
        "needs_document": False,
        "can_upload": False,
        "can_reprocess": False,
        "can_refetch": False,
        "can_exclude": False,
        "imported_count": imported_count,
        "skipped_count": 0,
        "unresolved_count": 0,
        "message": "系統處理狀態尚無法判定，原始紀錄已保留。",
        "next_step": "查看處理紀錄以確認原因，不需要重傳已有原文。",
    }
    if status in TERMINAL:
        result.update(
            state="source_stopped" if status == "excluded" else "completed",
            stage="source" if status in {"supporting", "excluded"} else "completed",
            needs_attention=False,
            message="此來源項目已明確排除，歷史與原檔保留。"
            if status == "excluded"
            else "補充原文已保存，系統可自動使用。"
            if status == "supporting"
            else f"原文已處理，已關聯 {imported_count} 檔收錄債券。"
            if imported_count
            else "此原文項目已完成處理。",
            next_step="可查看歷史紀錄。"
            if status == "excluded"
            else "後續索引與說明書由系統背景處理，可查看執行狀態。",
        )
        return result
    if target_stopped:
        result.update(
            state="source_stopped",
            stage="source",
            needs_attention=False,
            message="此公司目標已停止追蹤，先前處理紀錄與原檔保留。",
            next_step="可查看公司目標與歷史紀錄，系統不會自行恢復已停止的目標。",
        )
        return result
    codes = _issues(reason, details)
    result["skipped_count"] = sum(code in SKIPPED for code in codes)
    active = [code for code in codes if code not in SKIPPED]
    result["unresolved_count"] = len(active)
    if not active:
        result.update(
            state="partial_complete"
            if imported_count
            else "waiting_issue"
            if all(code == "FUTURE_ISSUANCE" for code in codes)
            else "unsupported",
            stage="completed" if imported_count else "source",
            needs_attention=False,
            message=f"已收錄 {imported_count} 檔；另有 {len(codes)} 項為未支援券型或尚未發行，已分開記錄。"
            if imported_count
            else "此原文目前只有未支援券型或尚未發行項目，已保存並分開記錄。",
            next_step="已收錄債券繼續自動處理；無須為跳過項目補傳原文。"
            if imported_count
            else "可查看來源與範圍；尚未發行項目由後續來源更新追蹤。",
        )
        return result
    missing = [
        code
        for code in active
        if code in {"ISSUANCE_EVIDENCE_REQUIRED", "NEEDS_OCR", "EMPTY_DOCUMENT"}
        or code == "SOURCE_FILE_REQUIRED"
        and not has_original
    ]
    if missing:
        readable = any(code in {"NEEDS_OCR", "EMPTY_DOCUMENT"} for code in missing)
        support = "ISSUANCE_EVIDENCE_REQUIRED" in missing
        result.update(
            state="needs_document",
            stage="source",
            needs_document=True,
            can_upload=True,
            can_refetch=bool(paired_target),
            message="已保存檔案，但缺少可辨識文字的原文版本。"
            if readable
            else "已有定價原文，但缺少本券的發行完成佐證。"
            if support
            else "目前沒有保存適用的原始文件。",
            next_step="系統目前沒有可解析文字；可提供含文字的不同版本，無須重傳相同檔案。"
            if readable
            else "系統可重新取得公司來源；只有仍缺少時才提供發行完成文件。"
            if support
            else "系統可重新取得來源；若來源無法提供，才補入缺少的原始文件。",
        )
    elif any(code == "DOCUMENT_WITHDRAWN" for code in active):
        result.update(
            state="withdrawn",
            stage="generation",
            message="原文已保存，已發布的說明書版本已撤回。",
            next_step="查看說明書與處理紀錄；修正生成問題後可明確重新產稿，無須重傳原文。",
        )
    elif any(code in GENERATION for code in active):
        result.update(
            state="generation_failed",
            stage="generation",
            message="原文已保存，系統產稿或自動驗證未完成。",
            next_step="查看產稿工作與失敗原因；使用對應工作的恢復流程，無須重新提供原文。",
        )
    elif any(code in POLICY for code in active):
        result.update(
            state="processing_failed",
            stage="policy",
            message="來源暫不可用，現有原檔與處理紀錄保留。",
            next_step="查看來源狀態與具體原因；同步不會自動解除既有來源政策。",
        )
    elif any(code in SOURCE_STOPPED for code in active):
        result.update(
            state="source_stopped",
            stage="source",
            needs_attention=False,
            message="來源或公司目標目前停止處理。",
            next_step="可查看來源設定與停止原因，現有原檔保留。",
        )
    elif any(code in SOURCE_UPDATE for code in active):
        result.update(
            state="waiting_source_update",
            stage="source",
            can_refetch=bool(paired_target),
            message="原文與條款需要重新取得上游來源後再由系統處理。",
            next_step="查看來源更新與排程狀態；已有原文不需要再上傳。",
        )
    elif any(code in METADATA for code in active):
        result.update(
            state="metadata_required",
            stage="metadata",
            can_reprocess=bool(has_original),
            message="原文已保存，系統尚未完成公司或券別對照。",
            next_step="管理者可用「確認公司對照」補足公司與國別，系統會繼續處理已保存原文，不需要重傳相同檔案。",
        )
    elif any(
        code in PARSING or code == "SOURCE_FILE_REQUIRED" and has_original
        for code in active
    ):
        result.update(
            state="processing_failed",
            stage="parsing",
            can_reprocess=bool(has_original),
            message="原文已保存，系統尚未完成解析或索引處理。",
            next_step="查看處理紀錄，或重新處理已保存原文；這不是缺少原文。",
        )
    elif any(code in SOURCE_ERRORS for code in active):
        result.update(
            state="processing_failed",
            stage="source",
            can_refetch=bool(paired_target),
            message="來源取得或本輪下載未完成，已保存的資料保留。",
            next_step="查看來源更新狀態，依既有排程額度恢復來源更新；已保存資料無須重傳。",
        )
    if imported_count:
        result["message"] = (
            f"已收錄 {imported_count} 檔；另有 {len(active)} 項系統處理未完成。"
            + result["message"]
        )
    result["can_exclude"] = bool(result["needs_attention"] and not imported_count)
    return result
