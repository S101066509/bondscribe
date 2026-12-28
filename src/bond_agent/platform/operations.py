"""Optional operational context is distinct from the retained source evidence."""

from pydantic import Field, field_validator

from bond_agent.contracts import DTO
from bond_agent.errors import AppError

DEFAULT_REASON = "日常管理操作"


def operational_reason(value, *, maximum=2000):
    if value is None:
        return DEFAULT_REASON
    if not isinstance(value, str) or len(value) > maximum:
        raise AppError("INVALID_REASON", "操作說明的型別或長度不合法。", 422)
    # Preserve meaningful legacy text so replay hashes do not change.
    return value if value.strip() else DEFAULT_REASON


class RoutineOperation(DTO):
    reason: str = Field(default=DEFAULT_REASON, max_length=2000)

    @field_validator("reason")
    @classmethod
    def default_optional_reason(cls, value):
        return operational_reason(value)
