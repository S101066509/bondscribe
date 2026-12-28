"""Resolve ticker symbols, Chinese aliases, and company names to SEC CIKs."""

import json
import time
from pathlib import Path

from bond_agent.settings import PROJECT_ROOT

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
CACHE_TTL_SECONDS = 86400

# Curated major global corporate bond issuers with Chinese aliases & official SEC CIKs.
BUILTIN_COMPANIES = (
    {"cik": "0001730168", "ticker": "AVGO", "name": "Broadcom Inc.", "aliases": ("博通", "broadcom", "avgo")},
    {"cik": "0000320193", "ticker": "AAPL", "name": "Apple Inc.", "aliases": ("蘋果", "苹果", "apple", "aapl")},
    {"cik": "0001652044", "ticker": "GOOGL", "name": "Alphabet Inc.", "aliases": ("谷歌", "字母", "alphabet", "google", "googl", "goog")},
    {"cik": "0000789019", "ticker": "MSFT", "name": "Microsoft Corporation", "aliases": ("微軟", "微软", "microsoft", "msft")},
    {"cik": "0001018724", "ticker": "AMZN", "name": "Amazon.com, Inc.", "aliases": ("亞馬遜", "亚马逊", "amazon", "amzn")},
    {"cik": "0001326801", "ticker": "META", "name": "Meta Platforms, Inc.", "aliases": ("臉書", "脸书", "meta", "facebook")},
    {"cik": "0001045810", "ticker": "NVDA", "name": "NVIDIA Corporation", "aliases": ("輝達", "英偉達", "英伟达", "nvidia", "nvda")},
    {"cik": "0001046179", "ticker": "TSM", "name": "Taiwan Semiconductor Manufacturing Company Limited", "aliases": ("台積電", "台积电", "tsmc", "tsm")},
    {"cik": "0001341439", "ticker": "ORCL", "name": "Oracle Corporation", "aliases": ("甲骨文", "oracle", "orcl")},
    {"cik": "0000804328", "ticker": "QCOM", "name": "QUALCOMM Incorporated", "aliases": ("高通", "qualcomm", "qcom")},
    {"cik": "0000019617", "ticker": "JPM", "name": "JPMorgan Chase & Co.", "aliases": ("摩根大通", "小摩", "jpmorgan", "jpm")},
    {"cik": "0000070858", "ticker": "BAC", "name": "Bank of America Corporation", "aliases": ("美國銀行", "美銀", "bank of america", "bofa", "bac")},
    {"cik": "0000831001", "ticker": "C", "name": "Citigroup Inc.", "aliases": ("花旗", "citigroup", "citi")},
    {"cik": "0000886982", "ticker": "GS", "name": "The Goldman Sachs Group, Inc.", "aliases": ("高盛", "goldman", "goldman sachs", "gs")},
    {"cik": "0000895421", "ticker": "MS", "name": "Morgan Stanley", "aliases": ("摩根士丹利", "大摩", "morgan stanley")},
    {"cik": "0001067983", "ticker": "BRK-B", "name": "Berkshire Hathaway Inc.", "aliases": ("波克夏", "巴菲特", "berkshire", "brk")},
    {"cik": "0001318605", "ticker": "TSLA", "name": "Tesla, Inc.", "aliases": ("特斯拉", "tesla", "tsla")},
    {"cik": "0000200406", "ticker": "JNJ", "name": "Johnson & Johnson", "aliases": ("嬌生", "強生", "强生", "johnson", "jnj")},
    {"cik": "0000078003", "ticker": "PFE", "name": "Pfizer Inc.", "aliases": ("輝瑞", "辉瑞", "pfizer", "pfe")},
    {"cik": "0000104169", "ticker": "WMT", "name": "Walmart Inc.", "aliases": ("沃爾瑪", "沃尔玛", "walmart", "wmt")},
    {"cik": "0000021344", "ticker": "KO", "name": "The Coca-Cola Company", "aliases": ("可口可樂", "可口可乐", "coca-cola", "coke", "ko")},
    {"cik": "0000077476", "ticker": "PEP", "name": "PepsiCo, Inc.", "aliases": ("百事", "百事可樂", "pepsi", "pepsico", "pep")},
    {"cik": "0000063908", "ticker": "MCD", "name": "McDonald's Corporation", "aliases": ("麥當勞", "麦当劳", "mcdonald", "mcd")},
    {"cik": "0001744489", "ticker": "DIS", "name": "The Walt Disney Company", "aliases": ("迪士尼", "disney", "dis")},
    {"cik": "0001065280", "ticker": "NFLX", "name": "Netflix, Inc.", "aliases": ("網飛", "奈飛", "netflix", "nflx")},
    {"cik": "0000858877", "ticker": "CSCO", "name": "Cisco Systems, Inc.", "aliases": ("思科", "cisco", "csco")},
    {"cik": "0000050863", "ticker": "INTC", "name": "Intel Corporation", "aliases": ("英特爾", "英特尔", "intel", "intc")},
    {"cik": "0000002488", "ticker": "AMD", "name": "Advanced Micro Devices, Inc.", "aliases": ("超微", "amd")},
    {"cik": "0000097476", "ticker": "TXN", "name": "Texas Instruments Incorporated", "aliases": ("德州儀器", "德仪", "texas instruments", "txn")},
    {"cik": "0000937966", "ticker": "ASML", "name": "ASML Holding N.V.", "aliases": ("艾司摩爾", "阿斯麥", "asml")},
    {"cik": "0000051143", "ticker": "IBM", "name": "International Business Machines Corporation", "aliases": ("ibm", "國際商業機器")},
    {"cik": "0001090727", "ticker": "UPS", "name": "United Parcel Service, Inc.", "aliases": ("優比速", "ups")},
    {"cik": "0000732712", "ticker": "VZ", "name": "Verizon Communications Inc.", "aliases": ("威瑞森", "verizon", "vz")},
    {"cik": "0000732717", "ticker": "T", "name": "AT&T Inc.", "aliases": ("at&t", "att")},
    {"cik": "0001166691", "ticker": "CMCSA", "name": "Comcast Corporation", "aliases": ("康卡斯特", "comcast", "cmcsa")},
    {"cik": "0000034088", "ticker": "XOM", "name": "Exxon Mobil Corporation", "aliases": ("埃克森美孚", "exxon", "xom")},
    {"cik": "0000093410", "ticker": "CVX", "name": "Chevron Corporation", "aliases": ("雪佛龍", "雪佛龙", "chevron", "cvx")},
    {"cik": "0000012927", "ticker": "BA", "name": "The Boeing Company", "aliases": ("波音", "boeing")},
    {"cik": "0000310158", "ticker": "MRK", "name": "Merck & Co., Inc.", "aliases": ("默沙東", "默克", "merck", "mrk")},
    {"cik": "0000059478", "ticker": "LLY", "name": "Eli Lilly and Company", "aliases": ("禮來", "礼来", "eli lilly", "lilly", "lly")},
    {"cik": "0001551152", "ticker": "ABBV", "name": "AbbVie Inc.", "aliases": ("艾伯維", "abbvie", "abbv")},
    {"cik": "0000731766", "ticker": "UNH", "name": "UnitedHealth Group Incorporated", "aliases": ("聯合健康", "unitedhealth", "unh")},
    {"cik": "0001403161", "ticker": "V", "name": "Visa Inc.", "aliases": ("visa", "威士")},
    {"cik": "0001141391", "ticker": "MA", "name": "Mastercard Incorporated", "aliases": ("萬事達", "万事达", "mastercard")},
    {"cik": "000004962", "ticker": "AXP", "name": "American Express Company", "aliases": ("美國運通", "美国运通", "amex", "american express", "axp")},
)


def default_cache_path():
    return PROJECT_ROOT / ".dev/cache/sec_company_tickers.json"


def _load_sec_tickers(cache_path=None, sec_provider=None):
    path = Path(cache_path) if cache_path is not None else default_cache_path()
    raw_data = None
    if path.is_file():
        age = time.time() - path.stat().st_mtime
        try:
            raw_data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_data = None
        if raw_data is not None and (sec_provider is None or age < CACHE_TTL_SECONDS):
            return _parse_sec_rows(raw_data)
    if sec_provider is not None:
        try:
            content, _ = sec_provider.fetch_url(SEC_TICKERS_URL)
            parsed = json.loads(content)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            return _parse_sec_rows(parsed)
        except Exception:  # noqa: BLE001 - fallback gracefully to cached or builtin entries
            if raw_data is not None:
                return _parse_sec_rows(raw_data)
    return []


def _parse_sec_rows(payload):
    rows = []
    values = payload.values() if isinstance(payload, dict) else payload if isinstance(payload, list) else []
    for item in values:
        if not isinstance(item, dict):
            continue
        cik_raw = str(item.get("cik_str", "")).strip()
        if not cik_raw.isdigit() or not int(cik_raw):
            continue
        rows.append(
            {
                "cik": cik_raw.zfill(10),
                "ticker": str(item.get("ticker", "")).strip().upper(),
                "name": str(item.get("title", "")).strip(),
            }
        )
    return rows


def resolve_issuer_query_terms(query):
    """Expand a user query (e.g. '博通' or 'AVGO') into candidate issuer/ticker search tokens."""
    clean = (query or "").strip()
    if not clean:
        return []
    low = clean.lower()
    terms = [clean]
    for entry in BUILTIN_COMPANIES:
        cik = entry["cik"].zfill(10)
        aliases = [a.lower() for a in entry["aliases"]]
        if (
            low == entry["ticker"].lower()
            or low in aliases
            or any(a in low for a in aliases if len(a) >= 2)
            or low in entry["name"].lower()
            or (low.isdigit() and low.zfill(10) == cik)
        ):
            for candidate in (entry["name"], entry["name"].split()[0].rstrip(".,"), entry["ticker"]):
                if candidate and candidate not in terms:
                    terms.append(candidate)
    return terms


def lookup_companies(query, *, sec_provider=None, cache_path=None, limit=10):
    """Search SEC company directory by ticker, Chinese alias, English name, or CIK."""
    clean = (query or "").strip()
    if not clean:
        return []
    low = clean.lower()
    is_cik = clean.isdigit()
    padded_cik = clean.zfill(10) if is_cik and len(clean) <= 10 else None

    by_cik = {}
    for entry in BUILTIN_COMPANIES:
        cik = entry["cik"].zfill(10)
        by_cik[cik] = {
            "cik": cik,
            "ticker": entry["ticker"],
            "name": entry["name"],
            "aliases": list(entry["aliases"]),
            "source": "builtin",
        }
    for row in _load_sec_tickers(cache_path=cache_path, sec_provider=sec_provider):
        cik = row["cik"]
        if cik in by_cik:
            by_cik[cik]["name"] = row["name"] or by_cik[cik]["name"]
            if row["ticker"]:
                by_cik[cik]["ticker"] = row["ticker"]
            by_cik[cik]["source"] = "sec"
        else:
            by_cik[cik] = {**row, "aliases": [], "source": "sec"}

    expanded = [t.lower() for t in resolve_issuer_query_terms(clean)]
    scored = []
    for item in by_cik.values():
        ticker_low = item["ticker"].lower()
        name_low = item["name"].lower()
        aliases_low = [a.lower() for a in item["aliases"]]
        score = 0
        if padded_cik and item["cik"] == padded_cik:
            score = 100
        elif ticker_low and low == ticker_low:
            score = 98
        elif low in aliases_low:
            score = 96
        elif low == name_low:
            score = 95
        elif any(a and (low in a or a in low) for a in aliases_low if len(a) >= 2):
            score = 90
        elif ticker_low and ticker_low.startswith(low):
            score = 85
        elif name_low.startswith(low):
            score = 80
        elif low in name_low:
            score = 70
        elif any(term in name_low or term == ticker_low for term in expanded if len(term) >= 2):
            score = 65
        if score > 0:
            scored.append((score, item["ticker"] != "", item["name"], item))

    scored.sort(key=lambda row: (-row[0], not row[1], row[2]))
    return [
        {
            "cik": item["cik"],
            "ticker": item["ticker"],
            "name": item["name"],
            "source": item["source"],
        }
        for _, _, _, item in scored[: max(1, min(limit, 25))]
    ]
