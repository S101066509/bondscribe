"""Version-one terms projection and dated offering disclosures, never live quotes."""

from copy import deepcopy
from datetime import date
from typing import Literal

from pydantic import Field, field_validator, model_validator

from bond_agent.contracts import DTO
from bond_agent.master_data.decimals import decimal_text

# Keep this exact V1 field set. Optional extensions are present only when supplied.
TERMS = [
    "currency",
    "isin",
    "issue_market",
    "issue_date",
    "maturity_date",
    "coupon_type",
    "coupon_rate_pct",
    "payment_frequency",
    "day_count",
    "seniority",
    "callable",
    "guarantor",
]


def terms_payload(record):
    result = {key: deepcopy(record.get(key)) for key in TERMS}
    if "issuance_disclosures" in record:
        result["issuance_disclosures"] = deepcopy(record["issuance_disclosures"])
    return result


class OfferingRating(DTO):
    agency: Literal["Moody's", "S&P", "Fitch"]
    rating: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9+\-]+$")
    outlook: str | None = Field(default=None, min_length=1, max_length=80)
    nature: Literal["expected", "disclosed"]
    rating_effective_at: date | None = None

    @field_validator("agency", mode="before")
    @classmethod
    def agency_name(cls, value):
        aliases = {
            "moody’s": "Moody's",
            "moody's": "Moody's",
            "moody’s investors service, inc.": "Moody's",
            "moody's investors service, inc.": "Moody's",
            "s&p": "S&P",
            "s&p global ratings": "S&P",
            "standard & poor’s ratings services": "S&P",
            "standard & poor's ratings services": "S&P",
            "fitch": "Fitch",
            "fitch ratings": "Fitch",
        }
        return aliases.get(str(value).strip().casefold(), value)

    @field_validator("outlook", mode="before")
    @classmethod
    def outlook_name(cls, value):
        return (
            " ".join(value.split()).casefold().removesuffix(" outlook")
            if isinstance(value, str)
            else value
        )


class OfferingPrice(DTO):
    price_pct_of_par: str
    currency: Literal["USD", "EUR", "TWD"]
    quote_type: Literal["offering_price"] = "offering_price"

    @field_validator("price_pct_of_par", mode="before")
    @classmethod
    def exact_price(cls, value):
        return decimal_text(value, 0)


class IssuanceDisclosures(DTO):
    schema_version: Literal[1] = 1
    disclosed_on: date | None
    as_of_kind: Literal["source_disclosure_date", "trade_date", "unknown"]
    issue_ratings: list[OfferingRating] = Field(default_factory=list, max_length=6)
    offering_price: OfferingPrice | None = None

    @model_validator(mode="after")
    def confirmed_observation(self):
        if (self.disclosed_on is None) != (self.as_of_kind == "unknown"):
            raise ValueError("disclosure date scope")
        if not self.issue_ratings and self.offering_price is None:
            raise ValueError("empty disclosure")
        seen = {}
        for rating in self.issue_ratings:
            key = (rating.agency, rating.nature)
            if key in seen and seen[key] != rating:
                raise ValueError("ambiguous agency observation")
            seen[key] = rating
        self.issue_ratings = [seen[key] for key in sorted(seen)]
        return self


def canonical_disclosures(value, currency=None):
    """Validate financial values only; provenance must live outside this object."""
    if value is None:
        return None
    item = IssuanceDisclosures.model_validate(value)
    if item.offering_price and currency and item.offering_price.currency != currency:
        raise ValueError("offering price currency")
    return item.model_dump(mode="json")


def disclosure_values(observation, currency=None):
    """Project the richer extractor observation into the financial hash contract."""
    if observation is None:
        return None
    rating_keys = ("agency", "rating", "outlook", "nature", "rating_effective_at")
    price = observation.get("offering_price")
    return canonical_disclosures(
        {
            "schema_version": observation["schema_version"],
            "disclosed_on": observation["disclosed_on"],
            "as_of_kind": observation["as_of_kind"],
            "issue_ratings": [
                {key: item.get(key) for key in rating_keys}
                for item in observation.get("issue_ratings", [])
            ],
            "offering_price": {
                key: price[key]
                for key in ("price_pct_of_par", "currency", "quote_type")
            }
            if price
            else None,
        },
        currency,
    )
