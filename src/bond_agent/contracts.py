"""Validated cross-module contracts and canonical content identities."""

import hashlib
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Dataset = Literal["demo", "live"]
Role = Literal["viewer", "reviewer", "admin"]
FactField = Literal[
    "coupon_rate_pct", "currency", "maturity_date", "issue_date", "issue_rating",
    "issuer_rating", "market", "payment_frequency", "day_count", "seniority", "callable",
]
QueryIntent = Literal["auto", "fact", "clause", "document", "help", "overview", "discover"]


def utcnow() -> datetime:
    return datetime.now(UTC)


def canonical(value: Any) -> str:
    def encode(item):
        if isinstance(item, (Decimal, UUID)):
            return str(item)
        if isinstance(item, (datetime, date)):
            return item.isoformat()
        if isinstance(item, BaseModel):
            return item.model_dump(mode="json")
        raise TypeError(type(item).__name__)

    return json.dumps(
        value, default=encode, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class DTO(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ActorContext(DTO):
    actor_id: str
    role: Role
    dataset: Dataset


class FactValue(DTO):
    value: Decimal


class RawRecord(DTO):
    source: str
    external_id: str
    record_type: Literal[
        "bond_master",
        "issue_rating",
        "issuer_rating",
        "market_snapshot",
        "source_document",
    ]
    dataset: Dataset
    payload_path: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    fetched_at: AwareDatetime
    source_published_at: AwareDatetime | None = None
    effective_at: AwareDatetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ChangeEvent(DTO):
    event_id: UUID = Field(default_factory=uuid4)
    idempotency_key: str
    dataset: Dataset
    event_type: str
    subject_type: str
    subject_id: UUID
    old_revision: int
    new_revision: int
    effective_at: AwareDatetime
    observed_at: AwareDatetime = Field(default_factory=utcnow)
    payload: dict[str, Any] = Field(default_factory=dict)


class EvidenceChunk(DTO):
    chunk_id: UUID
    source_document_id: UUID
    source_revision: int
    bond_id: UUID
    dataset: Dataset
    text: str
    page_or_anchor: str
    source_url: str | None = None
    language: str = "en"
    score: float = 0


class DependencyManifest(DTO):
    model_config = ConfigDict(extra="forbid", frozen=True)
    bond_id: UUID
    dataset: Dataset
    terms_revision: int
    issue_ratings_revision: int
    issuer_ratings_revision: int
    source_document_versions: list[dict[str, Any]] = Field(default_factory=list)
    index_generation: int
    template_id: str
    template_version: str
    language: Literal["zh-TW"] = "zh-TW"
    audience: str = "poc_internal"
    market_snapshot_id: UUID | None = None


class GenerationIdentity(DependencyManifest):
    publication_mode: Literal["manual", "automatic"] = "manual"
    model_config_hash: str = ""
    llm_mode: Literal["mock", "live"]
    rebuild_seq: int = Field(default=0, ge=0)

    def payload(self, rebuild: bool = True):
        value = self.model_dump(mode="json")
        if self.publication_mode == "manual":
            value.pop("publication_mode")
        value["source_document_versions"] = sorted(
            value["source_document_versions"], key=lambda item: item["id"]
        )
        if not rebuild:
            value.pop("rebuild_seq")
        return value

    @property
    def content_key(self):
        return digest(self.payload(False))

    @property
    def generation_key(self):
        return digest(self.payload())


class CatalogFilters(DTO):
    """Values only. Query construction, dataset and limits remain server-owned."""

    issuer: str = Field(default="", max_length=120)
    currency: Literal["USD", "EUR", "TWD", "GBP", "CAD", "JPY"] | None = None
    maturity_from: date | None = None
    maturity_to: date | None = None
    coupon_min: Decimal | None = Field(default=None, ge=0, le=100)
    coupon_max: Decimal | None = Field(default=None, ge=0, le=100)

    @model_validator(mode="after")
    def valid_range(self):
        self.issuer = self.issuer.strip()
        if (
            self.maturity_from
            and self.maturity_to
            and self.maturity_from > self.maturity_to
        ):
            raise ValueError("invalid maturity interval")
        if (
            self.coupon_min is not None
            and self.coupon_max is not None
            and self.coupon_min > self.coupon_max
        ):
            raise ValueError("invalid coupon interval")
        return self

    def constrained(self):
        return any(
            value is not None and value != ""
            for value in self.model_dump().values()
        )


class QueryRequest(DTO):
    request_id: UUID = Field(default_factory=uuid4)
    bond_id: UUID | None = None
    question: str = Field(min_length=1, max_length=4000)
    intent: QueryIntent = "auto"
    catalog_filters: CatalogFilters | None = None
    fields: list[FactField] = Field(default_factory=list, max_length=11)
    use_conversation_subject: bool = True
    language: Literal["zh-TW"] = "zh-TW"


class ChatRequest(DTO):
    request_id: UUID = Field(default_factory=uuid4)
    conversation_id: UUID | None = None
    bond_id: UUID | None = None
    use_conversation_subject: bool = True
    message: str = Field(min_length=1, max_length=4000)
    intent: QueryIntent = "auto"
    catalog_filters: CatalogFilters | None = None
    fields: list[FactField] = Field(default_factory=list, max_length=11)


class QueryResult(DTO):
    status: Literal[
        "ready", "needs_selection", "pending", "needs_data", "needs_clarification"
    ]
    answer: str | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    fact_provenance: list[dict[str, Any]] = Field(default_factory=list)
    document_id: UUID | None = None
    job_id: UUID | None = None
    data_as_of: AwareDatetime | None = None
    last_checked_at: AwareDatetime | None = None
    cache_hit: bool = False
    synthetic: bool = True


class GenerationRequest(DTO):
    request_id: UUID = Field(default_factory=uuid4)
    bond_id: UUID
    dataset: Dataset
    language: Literal["zh-TW"] = "zh-TW"
    audience: str = "poc_internal"
    template_id: str = "fixed-rate-internal"
    trigger: Literal["user", "rating", "template", "manual"] = "user"
    content_key: str = ""
    rebuild_seq: int = 0
    replaces_document_id: UUID | None = None


class ReviewSubmission(DTO):
    decision_id: UUID = Field(default_factory=uuid4)
    expected_manifest_hash: str
    expected_content_hash: str
    action: Literal["approve", "reject"]
    comment: str = Field(default="", max_length=2000)


class ReviewDecision(ReviewSubmission):
    document_id: UUID
    reviewer_id: str
    created_at: AwareDatetime = Field(default_factory=utcnow)


class GeneratedDraft(DTO):
    document_id: UUID
    generation_key: str
    content_key: str
    rebuild_seq: int
    replaces_document_id: UUID | None = None
    manifest: DependencyManifest
    content_hash: str
    fact_fields: dict[str, Any]
    sections: list[dict[str, Any]]
    citations: list[dict[str, Any]]
    draft_artifact_refs: dict[str, Any]
    model_id: str
    prompt_version: str
    synthetic: bool


class PreparedPublication(DTO):
    document_id: UUID
    decision_id: UUID
    manifest_hash: str
    content_hash: str
    approved_at: AwareDatetime
    artifact_refs: dict[str, Any]


class ValidationResult(DTO):
    passed: bool
    errors: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    checked_fields: list[str] = Field(default_factory=list)
    claim_evidence: dict[str, Any] = Field(default_factory=dict)
    validator_version: str = "1"
