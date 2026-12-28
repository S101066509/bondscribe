"""Bounded, dataset-scoped inventory. The LLM never supplies SQL or financial values."""

from sqlalchemy import Numeric, cast, func, or_, select
from sqlalchemy.orm import Session

from bond_agent.automation.company_lookup import resolve_issuer_query_terms
from bond_agent.contracts import CatalogFilters, digest, utcnow
from bond_agent.errors import AppError
from bond_agent.freshness import fresh_checks
from bond_agent.master_data.evidence import citation
from bond_agent.master_data.service import MasterData
from bond_agent.models import Bond, Issuer

PREVIEW_LIMIT = 12
DIRECTORY_LIMIT = 60


class BondCatalog:
    def __init__(self, engine, settings, *, public_only=False):
        self.engine, self.settings = engine, settings
        self.master = MasterData(engine, settings)
        self.public_only = public_only
        if public_only:
            from bond_agent.generation.public_products import PublicProducts

            self.products = PublicProducts(engine, settings)

    def directory(self):
        with Session(self.engine) as session:
            public_ids = self.products.bond_ids(session) if self.public_only else None
            return list(
                session.scalars(
                    select(Issuer.name)
                    .join(Bond, Bond.issuer_id == Issuer.id)
                    .where(
                        Bond.dataset == self.settings.data_mode,
                        Issuer.dataset == self.settings.data_mode,
                        *([Bond.id.in_(public_ids)] if public_ids is not None else []),
                    )
                    .distinct()
                    .order_by(Issuer.name)
                    .limit(DIRECTORY_LIMIT)
                )
            )

    def snapshot(self, filters, *, page=1, limit=PREVIEW_LIMIT, bond_ids=None):
        if not 1 <= limit <= 20 or not 1 <= page <= 5000:
            raise AppError("INVALID_FILTERS", "清單頁次超過本版範圍。", 422)
        scope = [
            Bond.dataset == self.settings.data_mode,
            Issuer.dataset == self.settings.data_mode,
        ]
        if bond_ids is not None:
            scope.append(Bond.id.in_(list(bond_ids)))
        if filters.issuer:
            terms = resolve_issuer_query_terms(filters.issuer) or [filters.issuer]
            scope.append(
                or_(
                    *[
                        or_(
                            Issuer.name.icontains(term, autoescape=True),
                            Issuer.code.icontains(term, autoescape=True),
                        )
                        for term in terms
                    ]
                )
            )
        if filters.currency:
            scope.append(Bond.facts["currency"].astext == filters.currency)
        if filters.maturity_from:
            scope.append(
                Bond.facts["maturity_date"].astext >= filters.maturity_from.isoformat()
            )
        if filters.maturity_to:
            scope.append(
                Bond.facts["maturity_date"].astext <= filters.maturity_to.isoformat()
            )
        coupon_text = Bond.facts["coupon_rate_pct"].astext
        coupon_numeric = cast(coupon_text, Numeric)
        if filters.coupon_min is not None or filters.coupon_max is not None:
            scope.append(coupon_text.op("~")(r"^[0-9]+(?:\.[0-9]+)?$"))
        if filters.coupon_min is not None:
            scope.append(coupon_numeric >= filters.coupon_min)
        if filters.coupon_max is not None:
            scope.append(coupon_numeric <= filters.coupon_max)
        with (
            self.engine.connect().execution_options(
                isolation_level="REPEATABLE READ"
            ) as connection,
            connection.begin(),
            Session(connection) as session,
        ):
            products = self.products.documents(session) if self.public_only else []
            product_by_bond = {str(document.bond_id): document for document in products}
            base_scope = [
                Bond.dataset == self.settings.data_mode,
                Issuer.dataset == self.settings.data_mode,
            ]
            if self.public_only:
                public_filter = Bond.id.in_([d.bond_id for d in products])
                scope.append(public_filter)
                base_scope.append(public_filter)
            product_guard = [[str(d.id), d.content_hash, d.manifest_hash] for d in products]
            groups = [
                list(row)
                for row in session.execute(
                    select(Issuer.name, func.count())
                    .join(Bond, Bond.issuer_id == Issuer.id)
                    .where(*scope)
                    .group_by(Issuer.name)
                    .order_by(Issuer.name)
                )
            ]
            available_coupon_range = None
            if (
                not groups
                and (filters.coupon_min is not None or filters.coupon_max is not None)
            ):
                bounds = session.execute(
                    select(func.min(coupon_numeric), func.max(coupon_numeric))
                    .join(Issuer, Bond.issuer_id == Issuer.id)
                    .where(
                        *base_scope,
                        coupon_text.op("~")(r"^[0-9]+(?:\.[0-9]+)?$"),
                    )
                ).one_or_none()
                if bounds and bounds[0] is not None and bounds[1] is not None:
                    available_coupon_range = (str(bounds[0]), str(bounds[1]))
            rows = list(
                session.scalars(
                    select(Bond)
                    .join(Issuer, Bond.issuer_id == Issuer.id)
                    .where(*scope)
                    .order_by(
                        Issuer.name, Bond.facts["maturity_date"].astext, Bond.code
                    )
                    .offset((page - 1) * limit)
                    .limit(limit)
                )
            )
            candidates, identities = [], []
            for row in rows:
                view = self.master.get(row.id, session)
                facts = view["facts"]
                fresh = fresh_checks(
                    view["checked_at_by_group"],
                    ["terms"],
                    self.settings.source_freshness_seconds,
                )
                source = (
                    citation(view, "terms")
                    if view["fact_references"].get("terms")
                    else None
                )
                if source:
                    source.pop("text", None)
                candidates.append(
                    {
                        "id": view["id"],
                        "bond_code": view["bond_code"],
                        "label": view["bond_code"] + " · " + facts["issuer_name"],
                        "issuer_name": facts["issuer_name"],
                        "currency": facts.get("currency"),
                        "coupon_rate_pct": facts.get("coupon_rate_pct")
                        if view["precision_verified"]
                        else None,
                        "maturity_date": facts.get("maturity_date"),
                        "terms_checked_at": view["checked_at_by_group"].get("terms"),
                        "terms_fresh": fresh,
                        "source": source,
                        **(self.products.view(product_by_bond[view["id"]]) if self.public_only else {}),
                    }
                )
                identities.append(
                    {
                        "id": view["id"],
                        "facts": facts,
                        "references": view["fact_references"],
                        "revision": view["terms_revision"],
                        "precision": view["precision_verified"],
                        "terms_checked_at": candidates[-1]["terms_checked_at"],
                        "terms_fresh": fresh,
                    }
                )
            return {
                "candidates": candidates,
                "catalog_total": sum(count for _, count in groups),
                "issuer_groups": [
                    {"name": name, "count": count}
                    for name, count in groups[:DIRECTORY_LIMIT]
                ],
                "catalog_guard": {
                    "policy": "catalog-snapshot-1",
                    "hash": digest([groups, identities, product_guard] if self.public_only else [groups, identities]),
                },
                "catalog_page": page,
                "catalog_page_size": limit,
                "available_coupon_range": available_coupon_range,
            }

    @staticmethod
    def _coupon_label(filters) -> str:
        cmin, cmax = filters.coupon_min, filters.coupon_max
        if cmin is not None and cmax is not None:
            if cmin == cmax:
                return f"（收錄票面利率 {cmin}%）"
            return f"（收錄票面利率 {cmin}%–{cmax}%）"
        if cmin is not None:
            return f"（收錄票面利率 ≥ {cmin}%）"
        if cmax is not None:
            return f"（收錄票面利率 ≤ {cmax}%）"
        return ""

    def result(
        self,
        filters,
        *,
        routing=None,
        selection=False,
        page=1,
        limit=PREVIEW_LIMIT,
        answer_prefix="",
    ):
        snapshot = self.snapshot(filters, page=page, limit=limit)
        total = snapshot["catalog_total"]
        count = len(snapshot["candidates"])
        coupon_label = self._coupon_label(filters)
        coupon_range = snapshot.get("available_coupon_range")
        range_hint = (
            f"（目前資料庫已收錄債券票面利率介於 {coupon_range[0]}%–{coupon_range[1]}%）"
            if coupon_range
            else ""
        )
        answer = (
            answer_prefix
            + (
                f"目前資料庫中有 {total} 檔符合條件{coupon_label}的債券。"
                + (
                    "請先選擇其中一檔，再查詢這檔債券的資訊。"
                    if selection
                    else "你可以選擇公司縮小範圍，或點選一檔債券繼續詢問。"
                )
                + (
                    f"以下先顯示 {count} 檔，其餘可從債券列表瀏覽。"
                    if count < total
                    else ""
                )
                if total
                else f"目前資料庫沒有符合條件{coupon_label}的債券{range_hint}。你可以放寬票息、更換公司、幣別或到期範圍，或從債券列表瀏覽已收錄資料。"
            )
        )
        return {
            **snapshot,
            "status": "needs_selection" if selection else "ready",
            "intent": "discover",
            "answer": answer,
            "routing": routing or {},
            "catalog_filters": filters.model_dump(mode="json"),
            "catalog_as_of": utcnow().isoformat(),
            "catalog_notice": "以下為已收錄資料預覽，非即時行情或投資推薦；選券後會重新核對版本與時效。",
            "citations": [],
            "synthetic": self.settings.data_mode == "demo",
            "use_model": False,
        }

    def revalidate(self, result):
        expected = result.get("catalog_guard")
        current = self.snapshot(
            CatalogFilters.model_validate(result["catalog_filters"]),
            page=result.get("catalog_page", 1),
            limit=result.get("catalog_page_size", PREVIEW_LIMIT),
        )
        if (not expected or expected != current["catalog_guard"]
            or result.get("candidates") != current["candidates"]):
            raise AppError("STALE_ANSWER", "債券清單已更新，請重新查詢。", 409)
