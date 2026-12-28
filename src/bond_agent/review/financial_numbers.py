"""Finite written financial numbers forbidden outside server fact slots.

This is a binding guard, not a general language or numeric-value parser. Only
the inspection copy is normalized; stored prose, facts and source quotes stay
unchanged. Semantic grounding remains responsible for all other statements.
"""

import re
import unicodedata

_CN_DIGITS = "零〇○一二三四五六七八九十百千萬万億亿兆兩两壹貳贰參叁肆伍陸陆柒捌玖拾佰仟"
_CN_NUMBER = rf"[{_CN_DIGITS}]+(?:[點点.][{_CN_DIGITS}]+)?"
_CN_PERCENT = re.compile(
    rf"(?:百分之|千分之){_CN_NUMBER}"
    rf"|{_CN_NUMBER}(?:%|(?:個|个)?(?:基點|基点|百分點|百分点))"
)
_CN_PERIOD = re.compile(
    rf"{_CN_NUMBER}(?:個|个)?(?:營業日|营业日|工作日|月|年(?!度)|日|天)"
    r"|半(?:個|个)?年(?!度)"
)
_CN_COUNT = re.compile(rf"{_CN_NUMBER}次(?!性)")
_CN_FINANCIAL_CONTEXT = re.compile(
    r"通知|贖回|赎回|發行|发行|到期|付息|償還|偿还|期限|期間|期间|年期|利息|本金"
)
_EN_WORDS = (
    "zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    "thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
    "thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|billion"
)
_EN_NUMBER = rf"\b(?:{_EN_WORDS})(?:[\s-]+(?:{_EN_WORDS}|point|and))*"
_EN_PERCENT = re.compile(
    rf"{_EN_NUMBER}\s+(?:percent|per\s+cent|basis\s+points?|bps)\b", re.IGNORECASE
)
_EN_PERIOD = re.compile(
    rf"{_EN_NUMBER}\s+(?:(?:business|working)\s+)?(?:days?|weeks?|months?|years?)\b",
    re.IGNORECASE,
)
_EN_FINANCIAL_CONTEXT = re.compile(
    r"\b(?:notice|redeem|redemption|issue|issuance|maturity|interest|coupon|repayment|payment)\b",
    re.IGNORECASE,
)
_CLAUSE = re.compile(r"[。！？；;!?\n]")


def contains_unbound_financial_number(value):
    """Recognize the explicitly supported forms without scanning metadata."""
    normalized = unicodedata.normalize("NFKC", value)
    # NFKC folds circled/superscript digits into the existing Arabic policy.
    if re.search(r"[0-9]", normalized):
        return True
    compact = re.sub(r"\s+", "", normalized)
    if _CN_PERCENT.search(compact) or _EN_PERCENT.search(normalized):
        return True
    for clause in _CLAUSE.split(normalized):
        chinese = re.sub(r"\s+", "", clause)
        if _CN_FINANCIAL_CONTEXT.search(chinese) and (
            _CN_PERIOD.search(chinese) or _CN_COUNT.search(chinese)
        ):
            return True
        if _EN_FINANCIAL_CONTEXT.search(clause) and _EN_PERIOD.search(clause):
            return True
    return False
