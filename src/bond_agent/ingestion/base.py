"""Provider boundary. Only complete batches may advance a committed cursor."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from bond_agent.contracts import utcnow


@dataclass(frozen=True)
class FetchBatch:
    records: list[dict]
    next_cursor: str | None
    complete: bool = True
    checked_at: datetime = field(default_factory=utcnow)
    warnings: tuple[str, ...] = ()


class Provider(Protocol):
    def fetch_changes(self, cursor: str | None = None) -> FetchBatch: ...


class LicensedProvider:
    def fetch_changes(self, cursor=None):
        from bond_agent.errors import AppError

        raise AppError(
            "SOURCE_DISABLED", "請由所屬單位取得資料授權並由管理者設定接入器。", 409
        )
