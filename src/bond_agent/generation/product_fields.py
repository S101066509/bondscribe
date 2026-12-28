"""Wire-safe field slots and original numeric literals for full reports."""
import re
from typing import Literal

ProductFactField = Literal[
    "coupon_rate_pct", "issue_date", "maturity_date",
    "payment_frequency", "day_count",
]
PRODUCT_FACT_FIELDS = (
    "coupon_rate_pct", "issue_date", "maturity_date",
    "payment_frequency", "day_count",
)
PRODUCT_TEXT_PATTERN = (
    r"^(?:[^0-9０-９{}]|\{\{fact:(?:" + "|".join(PRODUCT_FACT_FIELDS)
    + r")\}\}|\{\{number:N[1-9][0-9]*\}\})+$"
)
SOURCE_NUMBER_PATTERN = (
    r"^(?:[+$€£−-]?[0-9][0-9.,/:−–—%+() -]*(?:\s*(?:%|bps|basis points|days|months|years|Business Days|business days|percent))?"
    r"|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+[0-9]{1,2},?\s+[0-9]{4})$"
)



def source_numeric_literal_in_quote(value, quote, *, bounds=None):
    # A numeric token can include a sign, decimal/thousands separators, a
    # ratio/date slash or hyphen, a percent sign, or exponent letters. A
    # substring inside any of those tokens cannot acquire independent meaning.
    signs = "+−-－＋–—﹣﹢⁻‒‐‑﹘"
    joining = re.escape(signs + "$€£%/:")
    pattern = re.compile(r"(?<![A-Za-z0-9_.," + joining + r"])" + re.escape(value) + r"(?![A-Za-z0-9_" + joining + r"]|[.,][0-9])")
    for match in pattern.finditer(quote):
        if bounds is not None and not (bounds[0] <= match.start() and match.end() <= bounds[1]):
            continue
        before, after = quote[:match.start()], quote[match.end():]
        if value[0].isdigit() and re.search("[" + re.escape(signs) + r"]\s*$", before):
            continue
        separators = " \u00a0\u202f\u2009"
        if re.match(r"[0-9]{3}(?![0-9])", value) and re.search(r"[0-9][" + separators + r"]+$", before):
            continue
        if re.fullmatch(r"[0-9][0-9.,]*", value) and re.match("[" + separators + r"]+[0-9]{3}(?![0-9])", after):
            continue
        return True
    return False
