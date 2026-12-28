"""Bind durable work to its execution configuration without storing credentials."""

from bond_agent.contracts import digest
from bond_agent.errors import AppError
from bond_agent.generation.policies import (
    AUTOMATIC_SUMMARY_PROFILE,
    DIRECT_TRANSLATION_POLICY,
    DIRECT_TRANSLATION_PROFILE,
    DIRECT_TRANSLATION_PROMPT_VERSION,
    FINANCIAL_CLASSIFICATION_PROFILE,
    FULL_COVERAGE_CORRECTION_POLICY,
    FULL_COVERAGE_CORRECTION_PROFILE,
    FULL_GROUNDING_SELECTION_POLICY,
    FULL_NUMBER_INVENTORY_PROFILE,
    FULL_OMISSION_POLICY,
    FULL_OMISSION_PROFILE,
    FULL_OMISSION_REQUEST_PROFILE,
    FULL_OMISSION_SCHEMA_PROFILE,
    FULL_PRODUCT_POLICY,
    FULL_PRODUCT_PROFILE,
    FULL_PRODUCT_PROMPT_VERSION,
    FULL_SOURCE_SELECTION_POLICY,
    GROUNDING_POLICY,
    GROUNDING_PROMPT_VERSION,
    NUMBER_BINDING_PROFILE,
    PRODUCT_EVIDENCE_PROFILE,
    PRODUCT_POLICY,
    PRODUCT_PROMPT_VERSION,
)

OLLAMA_ADAPTER_POLICY = "ollama-chat-max-tokens-2-sdk-length"
FULL_SCHEMA_EXPORT_POLICY = "full-schema-2-inventory-unmasked-text-server-validation"


def model_config_hash(settings):
    if settings.llm_mode == "mock":
        translation_mode = getattr(settings, "document_translation_mode", "direct")
        mock_config = {
            "mode": "mock",
            "fixture": "2",
            "document_translation_mode": translation_mode,
            "full_schema_export_policy": FULL_SCHEMA_EXPORT_POLICY,
            "full_number_inventory_profile": FULL_NUMBER_INVENTORY_PROFILE,
            "full_product_profile": FULL_PRODUCT_PROFILE,
            "full_product_policy": digest([FULL_PRODUCT_PROMPT_VERSION, FULL_PRODUCT_POLICY, FULL_SOURCE_SELECTION_POLICY, FULL_GROUNDING_SELECTION_POLICY, FULL_OMISSION_PROFILE, FULL_OMISSION_POLICY, FULL_OMISSION_SCHEMA_PROFILE, FULL_OMISSION_REQUEST_PROFILE, FULL_COVERAGE_CORRECTION_PROFILE, FULL_COVERAGE_CORRECTION_POLICY]),
            "product_evidence_profile": PRODUCT_EVIDENCE_PROFILE,
            "financial_classification_profile": FINANCIAL_CLASSIFICATION_PROFILE,
            "number_binding_profile": NUMBER_BINDING_PROFILE,
            "automatic_summary_profile": AUTOMATIC_SUMMARY_PROFILE,
        }
        if translation_mode == "direct":
            mock_config["direct_translation_profile"] = DIRECT_TRANSLATION_PROFILE
        return digest(mock_config)
    try:
        settings.validate_llm()
    except ValueError as error:
        raise AppError("MODEL_CONFIG_INVALID", "模型設定不完整。", 409) from error
    config = {
        key: getattr(settings, key)
        for key in (
            "llm_mode",
            "llm_provider",
            "llm_base_url",
            "llm_model",
            "llm_structured_output_method",
            "llm_require_local",
            "llm_context_window",
            "llm_input_token_budget",
            "llm_max_output_tokens",
            "llm_token_safety_margin",
        )
    }
    if settings.llm_provider == "ollama":
        config["adapter_policy"] = OLLAMA_ADAPTER_POLICY
    if getattr(settings, "llm_fallback_model", "").strip():
        config["llm_fallback_model"] = settings.llm_fallback_model.strip()
    config["document_translation_mode"] = getattr(settings, "document_translation_mode", "direct")
    if config["document_translation_mode"] == "direct":
        config["direct_translation_profile"] = DIRECT_TRANSLATION_PROFILE
        config["direct_translation_policy"] = digest([DIRECT_TRANSLATION_PROMPT_VERSION, DIRECT_TRANSLATION_POLICY])
    config["full_schema_export_policy"] = FULL_SCHEMA_EXPORT_POLICY
    config["full_number_inventory_profile"] = FULL_NUMBER_INVENTORY_PROFILE
    config["prompt_policies"] = {
        "product": PRODUCT_PROMPT_VERSION,
        "grounding": GROUNDING_PROMPT_VERSION,
        "text_hash": digest({"product": PRODUCT_POLICY, "grounding": GROUNDING_POLICY}),
    }
    config["full_product_profile"] = FULL_PRODUCT_PROFILE
    config["full_product_policy"] = digest([FULL_PRODUCT_PROMPT_VERSION, FULL_PRODUCT_POLICY, FULL_SOURCE_SELECTION_POLICY, FULL_GROUNDING_SELECTION_POLICY, FULL_OMISSION_PROFILE, FULL_OMISSION_POLICY, FULL_OMISSION_SCHEMA_PROFILE, FULL_OMISSION_REQUEST_PROFILE, FULL_COVERAGE_CORRECTION_PROFILE, FULL_COVERAGE_CORRECTION_POLICY])
    config["product_evidence_profile"] = PRODUCT_EVIDENCE_PROFILE
    config["financial_classification_profile"] = FINANCIAL_CLASSIFICATION_PROFILE
    config["number_binding_profile"] = NUMBER_BINDING_PROFILE
    config["automatic_summary_profile"] = AUTOMATIC_SUMMARY_PROFILE
    return digest(config)


def assert_execution(job, settings, model_settings=None, document=None):
    if job.payload.get("llm_mode") != settings.llm_mode:
        raise AppError(
            "JOB_MODEL_MODE_MISMATCH",
            "工作模型模式與目前設定不同；請恢復原設定或明確重新產稿。",
            409,
        )
    if settings.data_mode == "live" and settings.llm_mode != "live":
        raise AppError("MOCK_NOT_ALLOWED", "正式資料產稿及發布不允許mock。", 409)
    expected = job.payload.get("model_config_hash")
    if (
        not expected
        or expected != model_config_hash(settings)
        or (
            model_settings is not None and expected != model_config_hash(model_settings)
        )
    ):
        raise AppError(
            "JOB_MODEL_CONFIG_MISMATCH",
            "工作模型設定識別不符；請恢復原設定或明確重新產稿。",
            409,
        )
    if document is not None and (
        document.model.get("mode") != job.payload["llm_mode"]
        or document.model.get("config_hash") != expected
    ):
        raise AppError(
            "DOCUMENT_MODEL_MISMATCH", "稿件模型模式或設定識別不符，不能發布。", 409
        )
