from datetime import UTC, datetime
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from bond_agent.contracts import DTO
from bond_agent.platform.operations import RoutineOperation


class TargetCreate(DTO):
    cik: str = Field(pattern=r"^\d{1,10}$")
    ticker: str = Field(default="", max_length=40, pattern=r"^[A-Za-z0-9./ -]*$")
    name: str = Field(min_length=1, max_length=200)
    year_from: int = Field(
        default_factory=lambda: datetime.now(UTC).year, ge=1990, le=2100
    )
    year_to: int = Field(
        default_factory=lambda: datetime.now(UTC).year, ge=1990, le=2100
    )
    enabled: bool = True

    @field_validator("cik")
    @classmethod
    def cik_padding(cls, value):
        if not int(value):
            raise ValueError("CIK must be positive")
        return value.zfill(10)

    @field_validator("name")
    @classmethod
    def nonempty(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("公司名稱必填")
        return value

    @model_validator(mode="after")
    def years(self):
        if (
            self.year_to < self.year_from
            or self.year_to - self.year_from > 9
            or self.year_to > datetime.now(UTC).year
        ):
            raise ValueError("年度須為已開始的連續十年以內範圍")
        return self


class TargetPatch(DTO):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    year_from: int | None = Field(default=None, ge=1990, le=2100)
    year_to: int | None = Field(default=None, ge=1990, le=2100)
    enabled: bool | None = None
    excluded: bool | None = None


class ExcludeCase(RoutineOperation):

    @field_validator("reason")
    @classmethod
    def nonempty(cls, value):
        return value.strip()


class CompanyMapping(RoutineOperation):
    request_id: UUID
    expected_case_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_target_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    target_id: UUID
    expected_cik: str = Field(pattern=r"^\d{1,10}$")
    issuer_country: str = Field(pattern=r"^[A-Z]{2}$")

    @field_validator("expected_cik")
    @classmethod
    def normalized_cik(cls, value):
        return value.zfill(10)

    @field_validator("issuer_country")
    @classmethod
    def real_country(cls, value):
        from bond_agent.automation.company_mapping import COUNTRIES

        if value not in COUNTRIES:
            raise ValueError("請輸入有效國別代碼，例如 TW、US、GB 或 JP")
        return value

    @field_validator("reason")
    @classmethod
    def meaningful_reason(cls, value):
        value = value.strip()
        return value
