"""Synthetic, replayable events; never used in a live dataset."""

import copy
import json

from bond_agent.errors import AppError
from bond_agent.ingestion.base import FetchBatch
from bond_agent.settings import PROJECT_ROOT


class FixtureProvider:
    def fetch_changes(self, cursor="seed_v1"):
        event = cursor or "seed_v1"
        if event == "outage":
            raise AppError("SOURCE_UNAVAILABLE", "示範來源暫時中斷。", 503)
        records = json.loads((PROJECT_ROOT / "fixtures/demo/bonds.json").read_text())
        if event == "seed_v1":
            return FetchBatch(records, event)
        r = copy.deepcopy(records[0])
        r["sequence"] = 2
        if event in {"issue_downgrade_v2", "duplicate_v2"}:
            r["issue_rating"]["rating"] = "BBB+"
            r["event_type"] = "issue_rating"
        elif event == "issuer_downgrade_v2":
            r["issuer_rating"]["rating"] = "BBB"
            r["event_type"] = "issuer_rating"
        elif event == "late_v1":
            r["sequence"] = 1
            r["event_type"] = "issue_rating"
        elif event == "correction_v3":
            r["sequence"] = 3
            r["issue_rating"]["rating"] = "A"
            r["event_type"] = "issue_rating"
            r["corrected_event_id"] = "issue_downgrade_v2"
        elif event == "document_revision_v2":
            r["source_text"] += (
                "\nSupplement: New disclosure requires review of the amended optional redemption provision."
            )
            r["event_type"] = "document"
        else:
            raise AppError("UNKNOWN_EVENT", "未知的示範事件。", 422)
        return FetchBatch([r], event)

    def recheck(self, engine, settings):
        """Re-read the immutable fixture event journal, never replay stale seed facts."""
        from sqlalchemy import select
        from sqlalchemy.orm import Session

        from bond_agent.contracts import digest
        from bond_agent.ingestion.storage import RawStore
        from bond_agent.models import Bond, FactSnapshot, RawFile, SourceDocument

        store = RawStore(engine, settings.resolved_data_dir)
        records = []
        with Session(engine) as session:
            bonds = {
                b.code: b
                for b in session.scalars(select(Bond).where(Bond.dataset == "demo"))
            }
            journal = {}
            for snapshot in session.scalars(
                select(FactSnapshot)
                .join(RawFile, FactSnapshot.raw_record_id == RawFile.id)
                .where(FactSnapshot.dataset == "demo", RawFile.source == "fixture")
                .order_by(FactSnapshot.sequence.desc(), FactSnapshot.observed_at.desc())
            ):
                journal.setdefault((snapshot.subject_id, snapshot.group_name), snapshot)
            for initial in self.fetch_changes("seed_v1").records:
                bond = bonds.get(initial["bond_code"])
                if not bond:
                    records.append(initial)
                    continue
                base = copy.deepcopy(initial)
                terms = journal.get((bond.id, "terms"))
                if terms:
                    base.update(terms.content)
                source = session.scalar(
                    select(SourceDocument)
                    .where(
                        SourceDocument.dataset == "demo",
                        SourceDocument.bond_id == bond.id,
                        SourceDocument.source_key
                        == digest(
                            ["title", initial["bond_code"] + " Synthetic final terms"]
                        ),
                    )
                    .order_by(SourceDocument.revision.desc())
                    .limit(1)
                )
                if source:
                    raw = session.get(RawFile, source.raw_record_id)
                    base["source_text"] = store.read(raw).decode("utf-8")
                for group in ["terms", "issue_rating", "issuer_rating", "market"]:
                    snapshot = journal.get(
                        (bond.issuer_id if group == "issuer_rating" else bond.id, group)
                    )
                    if snapshot and group in {"terms", "market"}:
                        raw = session.get(RawFile, snapshot.raw_record_id)
                        if raw.evidence_kind not in {
                            "original_record",
                            "record_projection",
                        }:
                            continue
                    row = copy.deepcopy(base)
                    row["event_type"] = group
                    if snapshot:
                        if group == "terms":
                            row.update(snapshot.content)
                        else:
                            row[group] = snapshot.content
                        row["sequence"] = snapshot.sequence
                        row["effective_at"] = snapshot.effective_at.isoformat()
                    records.append(row)
        return FetchBatch(records, "recheck")
