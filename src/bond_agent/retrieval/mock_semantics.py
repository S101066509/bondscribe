"""Deterministic mock fixture only; never used by live semantic routing."""

import re
import unicodedata

from bond_agent.rag.indexing import TERM_MAP

OVERVIEW_QUERY = (
    "請摘要這檔債券原文的贖回條款、償還順位、擔保與主要風險，保留否定與限制條件。"
)
ROUTER_VERSION = "conversation-3"
FACT_TERMS = (
    "票息",
    "票面利率",
    "coupon",
    "幣別",
    "currency",
    "到期",
    "發行日",
    "評等",
    "rating",
    "價格",
)


def route_intent(question, explicit="auto"):
    if explicit != "auto":
        return explicit
    text = unicodedata.normalize("NFKC", question).strip().lower()
    compact = re.sub(r"[\s，。？！?!：:、]", "", text)
    if re.fullmatch(r"(你好|您好|嗨|哈囉|hello|hi)", compact):
        return "help"
    if (
        re.search(
            r"(你|系統|平台|這裡).*(功能|服務|能做|能幫|可以做|可以幫)|(?:怎麼|如何).*(?:使用|操作).*(?:系統|平台|你)|(?:系統|平台).*怎麼使用",
            compact,
        )
        or "what can you do" in text
        or "how to use" in text
    ):
        return "help"
    if re.search(
        r"(產生|生成|製作|建立|下載|取得|給我|提供|我要).*(研究文件|說明書|研究報告)|(?:產生|生成|製作|建立).*文件",
        compact,
    ):
        return "document"
    if compact in {
        "再詳細一點",
        "詳細一點",
        "說詳細一點",
        "再說清楚一點",
        "可以再說清楚嗎",
        "為什麼",
        "為何",
        "還有呢",
        "那它呢",
        "那他呢",
        "它呢",
        "他呢",
        "請繼續",
        "繼續",
    }:
        return "followup"
    # Metric questions keep their deterministic path; explanations of clauses use sources.
    clause_terms = [k for k in TERM_MAP if k != "利率"] + [
        "redeem",
        "redemption",
        "seniority",
        "guarantee",
        "risk",
        "callable",
        "條款",
    ]
    if any(k in text for k in clause_terms):
        return "clause"
    if any(k in text for k in FACT_TERMS):
        return "fact"
    overview = re.sub(r"demo-\d{3}", "這檔債券", compact)
    overview = re.sub(r"^(?:請|麻煩|幫我|能不能|可以|你|先)+", "", overview)
    if (
        re.fullmatch(
            r"(?:說明|介紹|整理|概述|解釋|摘要)(?:一下)?(?:他|它|這個|這檔|這份|這|該|目前所選|所選)?(?:債券|標的|文件|商品)?(?:的)?(?:內容|資訊|資料|重點|概況|總覽)?(?:一下|給我|嗎)?",
            overview,
        )
        or re.fullmatch(
            r"(?:這檔|這個|所選)?債券(?:的)?(?:內容|重點|概況)(?:是什麼)?", overview
        )
        or "tell me about this bond" in text
        or "summarize this bond" in text
    ):
        return "overview"
    if re.search(r"多少|數據|數值|機率|預測|排放|歷年|是什麼|為何|會.*[嗎?]", text):
        return "missing_data"
    return "clarify"


def mock_plan(question, context, explicit="auto"):
    from bond_agent.retrieval.router import SemanticPlan

    intent = route_intent(question, explicit)
    resolved = question
    if intent == "followup":
        if context.get("intent") in {"clause", "overview"}:
            intent = context["intent"]
            resolved = (
                context.get("resolved_question", "")[:1200]
                + "\n使用者追問："
                + question
            )
        else:
            intent = "clarify"
    fields = []
    if intent == "fact":
        mapping = [
            ("票息", "coupon_rate_pct"),
            ("票面利率", "coupon_rate_pct"),
            ("coupon", "coupon_rate_pct"),
            ("幣別", "currency"),
            ("currency", "currency"),
            ("到期", "maturity_date"),
            ("發行日", "issue_date"),
            ("評等", "issue_rating"),
            ("rating", "issue_rating"),
            ("價格", "market"),
        ]
        fields = list(
            dict.fromkeys(
                field for keyword, field in mapping if keyword in question.lower()
            )
        )
        if "發行人" in question:
            fields = [
                "issuer_rating" if field == "issue_rating" else field
                for field in fields
            ]
    return SemanticPlan(
        intent=intent,
        fields=fields,
        canonical_question=resolved,
        search_query=OVERVIEW_QUERY if intent == "overview" else resolved,
    )
