"""Content-addressed files with atomic creation and verified reads."""

import os
import tempfile
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bond_agent.errors import AppError
from bond_agent.models import RawFile


def atomic_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != data:
            raise AppError("ARTIFACT_CORRUPTED", "已保存檔案校驗失敗。", 409)
        return
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        # Hard-link is atomic, never overwrites a different immutable artifact.
        try:
            os.link(name, path)
        except FileExistsError:
            if path.read_bytes() != data:
                raise AppError("ARTIFACT_CORRUPTED", "已保存檔案校驗失敗。", 409)
    finally:
        Path(name).unlink(missing_ok=True)


def safe_path(root, relative):
    root = Path(root).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise AppError("PATH_BLOCKED", "檔案路徑不合法。", 403)
    return path


class RawStore:
    def __init__(self, engine, root):
        self.engine, self.root = engine, Path(root)

    def save(
        self,
        dataset,
        source,
        external_id,
        data,
        media_type,
        *,
        evidence_kind="source_bytes",
        input_raw_record_id=None,
        input_record_index=None,
    ):
        checksum = sha256(data).hexdigest()
        relative = f"raw/{dataset}/{checksum[:2]}/{checksum}.bin"
        atomic_bytes(safe_path(self.root, relative), data)
        with Session(self.engine, expire_on_commit=False) as s, s.begin():
            s.execute(
                insert(RawFile)
                .values(
                    dataset=dataset,
                    source=source,
                    external_id=external_id,
                    sha256=checksum,
                    path=relative,
                    media_type=media_type,
                    evidence_kind=evidence_kind,
                    input_raw_record_id=input_raw_record_id,
                    input_record_index=input_record_index,
                )
                .on_conflict_do_nothing(
                    index_elements=["dataset", "source", "external_id", "sha256"]
                )
            )
            saved = s.scalar(
                select(RawFile).where(
                    RawFile.dataset == dataset,
                    RawFile.source == source,
                    RawFile.external_id == external_id,
                    RawFile.sha256 == checksum,
                )
            )

        if saved.evidence_kind != evidence_kind:
            return self.save(
                dataset,
                source,
                external_id + ":" + evidence_kind,
                data,
                media_type,
                evidence_kind=evidence_kind,
                input_raw_record_id=input_raw_record_id,
                input_record_index=input_record_index,
            )
        return saved

    def read(self, ref):
        data = safe_path(self.root, ref.path).read_bytes()
        if sha256(data).hexdigest() != ref.sha256:
            raise AppError("RAW_CORRUPTED", "原始文件校驗失敗。", 409)
        return data
