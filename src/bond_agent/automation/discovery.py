"""Official SEC submissions discovery with finite requests, bytes and year scope."""

import json
import re
from datetime import date
from hashlib import sha256

from bond_agent.errors import AppError
from bond_agent.ingestion.sec import SecEdgarProvider


def filing_candidates(index, cik, year_from, year_to):
    rows = []
    for i, accession in enumerate(index.get("accessionNumber", [])):
        row = {k: v[i] for k, v in index.items() if isinstance(v, list) and i < len(v)}
        day = row.get("filingDate", "")
        try:
            parsed = date.fromisoformat(day)
        except ValueError as error:
            raise AppError(
                "INVALID_SEC_INDEX", "SEC 申報日期格式不完整。", 422
            ) from error
        if not year_from <= parsed.year <= year_to:
            continue
        form = row.get("form")
        if form not in {"FWP", "424B2", "424B3", "424B5", "8-K"}:
            continue
        if form == "8-K" and not set(str(row.get("items", "")).split(",")) & {
            "1.01",
            "2.03",
            "8.01",
        }:
            continue
        document = row.get("primaryDocument", "")
        if (
            not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", document)
            or document in {".", ".."}
        ):
            raise AppError(
                "INVALID_SEC_INDEX_PATH", "SEC 文件識別格式不合法；未無聲略過。", 422
            )
        rows.append(
            {
                "accession": accession,
                "form": form,
                "filing_date": day,
                "url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{document}",
            }
        )
    return rows


class DiscoveryFetch:
    def __init__(self, provider, store, dataset):
        self.provider, self.store, self.dataset = provider, store, dataset
        self.requests, self.total_bytes = 0, 0

    def fetch(self, url):
        SecEdgarProvider.check_url(url)
        self.requests += 1
        if self.requests > 200:
            raise AppError(
                "DISCOVERY_REQUEST_BUDGET",
                "本輪超過 200 次文件請求，已保存部分結果並待後續處理。",
                422,
            )
        data, meta = self.provider.fetch_url(url)
        self.total_bytes += len(data)
        if self.total_bytes > 100 * 1024 * 1024:
            raise AppError(
                "DISCOVERY_BYTES_BUDGET",
                "本輪超過 100MiB 原文預算，未宣稱完整取得。",
                422,
            )
        raw = self.store.save(
            self.dataset,
            "sec",
            "url:" + sha256(url.encode()).hexdigest(),
            data,
            meta.get("content_type", "text/html").split(";")[0],
            evidence_kind="original_file",
        )
        return raw, data

    def company(self, target):
        index_raw, data = self.fetch(
            f"https://data.sec.gov/submissions/CIK{target.cik}.json"
        )
        try:
            index = json.loads(data)
            if str(index["cik"]).zfill(10) != target.cik:
                raise ValueError("CIK")
            filings = index["filings"]
            rows = filing_candidates(
                filings["recent"], target.cik, target.year_from, target.year_to
            )
            for old in filings.get("files", []):
                if (
                    old.get("filingTo", "") < f"{target.year_from}-01-01"
                    or old.get("filingFrom", "") > f"{target.year_to}-12-31"
                ):
                    continue
                name = old["name"]
                if not re.fullmatch(r"CIK\d{10}-submissions-\d+\.json", name):
                    raise ValueError("historical index path")
                _, historical = self.fetch("https://data.sec.gov/submissions/" + name)
                rows.extend(
                    filing_candidates(
                        json.loads(historical),
                        target.cik,
                        target.year_from,
                        target.year_to,
                    )
                )
        except (KeyError, ValueError, TypeError) as error:
            raise AppError(
                "INVALID_SEC_INDEX", "SEC 公司索引不完整或 CIK 不符；原檔已保存。", 422
            ) from error
        index["_evidence_raw_id"] = str(index_raw.id) if index_raw is not None else None
        unique = {r["accession"]: r for r in rows}
        return index, sorted(
            unique.values(), key=lambda r: (r["form"] == "8-K", r["filing_date"])
        )
