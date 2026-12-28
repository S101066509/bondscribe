"""Shared required-data gate for automatic bond products.

Missing data is a maintenance state, never permission to publish a partial
product. Zero coupon and an explicit non-callable flag are valid values.
"""

REQUIRED_PRODUCT_FIELDS = (
    "issuer_name", "currency", "coupon_rate_pct", "issue_date", "maturity_date",
    "payment_frequency", "day_count", "seniority", "callable",
)
FIELD_LABELS = {
    "issuer_name": "發行人", "currency": "幣別", "coupon_rate_pct": "票息",
    "issue_date": "發行日", "maturity_date": "到期日", "payment_frequency": "付息頻率",
    "day_count": "計息基準", "seniority": "償還順位", "callable": "是否可提前贖回",
}


def product_completeness(facts, issuer_name=None):
    values = {**(facts or {})}
    if issuer_name is not None:
        values["issuer_name"] = issuer_name
    missing = [
        key for key in REQUIRED_PRODUCT_FIELDS
        if values.get(key) is None
        or (isinstance(values.get(key), str) and not values[key].strip())
    ]
    return {
        "complete": not missing,
        "missing_fields": missing,
        "missing_labels": [FIELD_LABELS[key] for key in missing],
        "completed_fields": len(REQUIRED_PRODUCT_FIELDS) - len(missing),
        "total_fields": len(REQUIRED_PRODUCT_FIELDS),
    }
