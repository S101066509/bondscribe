"""Read-only public inventory of complete, searchable, downloadable products."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from bond_agent.errors import AppError
from bond_agent.generation.completeness import product_completeness
from bond_agent.generation.report_models import ReportIndex
from bond_agent.generation.report_search import ReportSearch
from bond_agent.ingestion.storage import safe_path
from bond_agent.models import GeneratedDocument
from bond_agent.versioning.documents import (
    AUTOMATIC_TEMPLATE_ID,
    AUTOMATIC_TEMPLATE_VERSION,
)

UNAVAILABLE = "此券目前沒有已上架且可下載的說明書，可返回可用產品重新選擇。"


def public_surface(request):
    # A valid admin credential on a public URL does not change its inventory.
    return request.url.path.startswith("/api/public/")


def unavailable_result(bond_id, intent="document"):
    return {
        "status": "needs_data",
        "intent": intent,
        "bond_id": str(bond_id),
        "product_unavailable": True,
        "message": UNAVAILABLE,
        "answer": UNAVAILABLE,
        "citations": [],
        "use_model": False,
    }


class PublicProducts:
    def __init__(self, engine, settings):
        self.engine, self.settings = engine, settings
        self.reports = ReportSearch(engine, settings)

    def eligible(self, document, session, index=None):
        if not product_completeness(document.content.get("facts"))["complete"]:
            return False
        if self.settings.document_publication_mode == "automatic" and (
            document.manifest.get("template_id") != AUTOMATIC_TEMPLATE_ID
            or document.manifest.get("template_version") != AUTOMATIC_TEMPLATE_VERSION
        ):
            return False
        if not self.reports._eligible(document, session):
            return False
        if index is None:
            index = session.scalar(
                select(ReportIndex).where(
                    ReportIndex.document_id == document.id,
                    ReportIndex.index_key == self.reports._key(document),
                )
            )
        if not (
            index
            and index.dataset == self.settings.data_mode
            and index.status == "ready"
            and index.policy_hash == self.reports.policy_hash
            and index.index_key == self.reports._key(document)
            and index.content_hash == document.content_hash
            and index.manifest_hash == document.manifest_hash
            and index.chunk_count > 0
        ):
            return False
        try:
            if set(document.published_refs) != {"md", "html", "docx"}:
                return False
            for ref in document.published_refs.values():
                path = safe_path(self.settings.resolved_data_dir, ref["path"])
                if not path.is_file() or not ref.get("sha256"):
                    return False
        except (AppError, OSError, ValueError, TypeError, KeyError):
            return False
        return True

    def documents(self, session=None, *, bond_id=None, document_id=None):
        if session is None:
            with (
                self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection,
                connection.begin(),
                Session(connection) as current,
            ):
                return self.documents(current, bond_id=bond_id, document_id=document_id)
        query = select(GeneratedDocument, ReportIndex).join(
            ReportIndex, ReportIndex.document_id == GeneratedDocument.id
        ).where(
            GeneratedDocument.dataset == self.settings.data_mode,
            GeneratedDocument.status == "published",
            ReportIndex.dataset == self.settings.data_mode,
            ReportIndex.status == "ready",
            ReportIndex.policy_hash == self.reports.policy_hash,
            ReportIndex.content_hash == GeneratedDocument.content_hash,
            ReportIndex.manifest_hash == GeneratedDocument.manifest_hash,
        )
        try:
            if bond_id is not None:
                query = query.where(GeneratedDocument.bond_id == UUID(str(bond_id)))
            if document_id is not None:
                query = query.where(GeneratedDocument.id == UUID(str(document_id)))
        except (ValueError, TypeError):
            return []
        rows = session.execute(query.order_by(GeneratedDocument.published_at.desc(), GeneratedDocument.id)).all()
        seen, result = set(), []
        # No pre-eligibility history limit: unrelated stale publications cannot
        # crowd a valid product out of the public inventory.
        for document, index in rows:
            if document.bond_id not in seen and self.eligible(document, session, index):
                seen.add(document.bond_id)
                result.append(document)
        return result

    def bond_ids(self, session=None):
        return [document.bond_id for document in self.documents(session)]

    def require(self, bond_id=None, *, document_id=None):
        found = self.documents(bond_id=bond_id, document_id=document_id)
        if not found:
            raise AppError("PRODUCT_UNAVAILABLE", UNAVAILABLE, 404)
        return found[0]

    @staticmethod
    def view(document):
        facts = document.content["facts"]
        identifier = str(document.id)
        path = "/api/public/documents/" + identifier
        return {
            "status": "ready",
            "bond_id": str(document.bond_id),
            "bond_code": document.content["bond_code"],
            "issuer_name": facts.get("issuer_name"),
            "currency": facts.get("currency"),
            "document_id": identifier,
            "view_url": path,
            "downloads": {fmt: path + "/download?format=" + fmt for fmt in ("md", "html", "docx")},
        }
