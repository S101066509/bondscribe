"""Three formats from one approved body; rendering never calls a model."""

from datetime import UTC, datetime
from hashlib import sha256
from html import escape
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
from zoneinfo import ZoneInfo

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from bond_agent.ingestion.storage import atomic_bytes, safe_path

DISCLOSURE = "本文件為 POC 示範研究摘要，非投資建議或正式發行文件。合成資料不代表真實金融商品。使用前應查閱經授權的正式原文，並由所屬單位完成覆核。"
AUTOMATIC_DISCLOSURE = "本文件為依已入庫資料自動整理的債券產品說明書摘要，僅涵蓋本次引用原文，非完整風險評估、發行人正式公開說明書或投資建議。未涵蓋的議題不作推論；未取得的評等或行情不代表未評等或無市場價值。請核對資料時間及引用原文。合成或模擬資料僅供展示。"
FULL_PRODUCT_DISCLOSURE = "本文件依已收錄原文自動整理完整版中文產品條款說明，附核心規格與原文出處對照。內容範圍以適用的已入庫來源為準，非發行人正式公開說明書、完整風險評估或投資建議；申報時揭露資訊不代表現行信評或即時行情。請配合資料日期與引用原文閱讀。合成或模擬資料僅供展示。"
LABELS = {
    "currency": "計價幣別",
    "coupon_rate_pct": "票面利率 %",
    "issue_date": "發行日",
    "maturity_date": "到期日",
    "payment_frequency": "付息頻率",
    "day_count": "計息基準",
    "seniority": "償還順位",
    "callable": "含發行人贖回條款",
    "issue_rating": "單券評等",
    "issuer_rating": "發行人評等",
}


def _legacy_fact_rows(facts, include_market=False):
    result = []
    for k, label in LABELS.items():
        v = facts.get(k)
        if isinstance(v, dict):
            v = (
                (
                    " / ".join(
                        str(v[key])
                        for key in ("agency", "rating", "outlook")
                        if v.get(key)
                    )
                    or "未取得"
                )
                if include_market
                else f"{v.get('agency', '')} / {v.get('rating', '未取得')} / {v.get('outlook', '')}"
            )
        if (
            include_market
            and isinstance(facts.get(k), dict)
            and facts[k].get("status") == "withdrawn"
        ):
            v = "已撤回" + (
                "（原 " + str(facts[k]["rating"]) + "）"
                if facts[k].get("rating")
                else ""
            )
        if isinstance(v, bool):
            v = "是" if v else "否"
        result.append((label, str(v) if v is not None else "未取得"))
    if include_market:
        market = facts.get("market") or {}
        for field, label in (
            ("price_per_100", "每百元面額參考價格"),
            ("currency", "行情幣別"),
            ("quote_type", "報價類型"),
            ("as_of", "行情時間"),
        ):
            result.append((label, str(market.get(field, "未取得"))))
    return result


def _payment_label(value):
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return "尚未完成原文核對"
    suffix = {1: "每年付息", 2: "半年付息", 4: "每季付息", 12: "每月付息"}.get(value)
    return f"每年{value}次" + (f"（{suffix}）" if suffix else "")


def _current_rating_label(value):
    if not isinstance(value, dict):
        return "尚無經核對的現行評等"
    if value.get("status") == "withdrawn":
        return "已撤回" + (f"（原 {value['rating']}）" if value.get("rating") else "")
    if not value.get("rating"):
        return "尚無經核對的現行評等"
    return " / ".join(
        str(value[key]) for key in ("agency", "rating", "outlook") if value.get(key)
    )


def _taipei_timestamp(value):
    try:
        moment = datetime.fromisoformat(str(value))
        if moment.tzinfo:
            return moment.astimezone(ZoneInfo("Asia/Taipei")).strftime(
                "%Y-%m-%d %H:%M:%S 台北（UTC+8）"
            )
    except (ValueError, TypeError):
        pass
    return str(value) if value is not None else "時間尚未確認"


def fact_rows(facts, include_market=False, *, presentation_version="7"):
    """Version 7/manual output stays byte-compatible with persisted artifacts."""
    if include_market and str(presentation_version) == "10":
        rows = fact_rows(facts, include_market=True, presentation_version="9")
        hidden = set()
        for field, label in (("issue_rating", "現行單券評等"), ("issuer_rating", "現行發行人評等")):
            value = facts.get(field) or {}
            if not (value.get("rating") or value.get("status") == "withdrawn"):
                hidden.add(label)
        if (facts.get("market") or {}).get("price_per_100") is None:
            hidden.update({"目前行情", "每百元面額參考價格", "行情幣別", "報價類型", "行情時間"})
        return ([("發行人", str(facts["issuer_name"]))] if facts.get("issuer_name") else []) + [
            (key, value) for key, value in rows if key not in hidden and "尚未確認" not in value and "尚未確認" not in key
        ]
    if not include_market or str(presentation_version) not in {"8", "9"}:
        return _legacy_fact_rows(facts, include_market)
    unknown = "尚未完成原文核對"
    seniority = facts.get("seniority")
    if isinstance(seniority, str) and seniority.casefold() == "senior unsecured":
        seniority = "優先無擔保"
    callability = facts.get("callable")
    rows = [
        ("計價幣別", str(facts.get("currency") or unknown)),
        (
            "票面利率",
            str(facts["coupon_rate_pct"]) + "%"
            if facts.get("coupon_rate_pct") is not None
            else unknown,
        ),
        ("發行日", str(facts.get("issue_date") or unknown)),
        ("到期日", str(facts.get("maturity_date") or unknown)),
        ("付息頻率", _payment_label(facts.get("payment_frequency"))),
        ("計息基準", str(facts.get("day_count") or unknown)),
        ("償還順位", str(seniority or unknown)),
        (
            "含發行人贖回條款",
            "是" if callability is True else "否" if callability is False else unknown,
        ),
    ]
    disclosed = facts.get("issuance_disclosures") or {}
    if disclosed:
        day = disclosed.get("disclosed_on")
        kind = {
            "source_disclosure_date": "文件標示日",
            "trade_date": "原文交易日",
            "filing_date": "申報日",
        }.get(disclosed.get("as_of_kind"), "原文日期性質尚未確認")
        rows.append(
            (
                "申報原文日期",
                f"{day}（{kind}，非評等生效日）" if day else "文件日期尚未確認",
            )
        )
        for rating in disclosed.get("issue_ratings", []):
            nature = rating.get("nature")
            label = "申報時預計債項評等" if nature == "expected" else "申報時債項評等"
            agency = rating.get("agency") or "機構尚未確認"
            outlook = {
                "stable": "展望穩定",
                "negative": "展望負向",
                "positive": "展望正向",
                "developing": "展望發展中",
            }.get(rating.get("outlook"), rating.get("outlook"))
            value = str(rating.get("rating") or "評等尚未確認")
            if outlook:
                value += "／" + str(outlook)
            rows.append((label + "：" + str(agency), value))
        price = disclosed.get("offering_price") or {}
        if (
            price.get("price_pct_of_par") is not None
            and price.get("quote_type") == "offering_price"
        ):
            rows.append(
                (
                    "發售價格（面額%）",
                    str(price["price_pct_of_par"])
                    + "% "
                    + str(price.get("currency") or "")
                    + "（發售價，非即時行情）",
                )
            )
    rows += [
        ("現行單券評等", _current_rating_label(facts.get("issue_rating"))),
        ("現行發行人評等", _current_rating_label(facts.get("issuer_rating"))),
    ]
    market = facts.get("market") or {}
    if market.get("price_per_100") is None:
        rows.append(("目前行情", "尚無經核對的行情資料"))
    else:
        rows.extend(
            [
                ("每百元面額參考價格", str(market["price_per_100"])),
                ("行情幣別", str(market.get("currency") or "幣別尚未確認")),
                ("報價類型", str(market.get("quote_type") or "類型尚未確認")),
                ("行情時間", _taipei_timestamp(market.get("as_of"))),
            ]
        )
    return rows


def deterministic_docx(document):
    buffer = BytesIO()
    document.save(buffer)
    result = BytesIO()
    with (
        ZipFile(buffer) as source,
        ZipFile(result, "w", compression=ZIP_DEFLATED) as target,
    ):
        for name in source.namelist():
            info = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            target.writestr(info, source.read(name))
    return result.getvalue()


def render_artifacts(settings, doc, folder, label, timestamp=None):
    c = doc.content
    facts = c["facts"]
    automatic = doc.manifest.get("template_id") == "bond-product-factsheet"
    full_product = automatic and str(doc.manifest.get("template_version")) == "10"
    enriched = automatic and str(doc.manifest.get("template_version")) in {"8", "9", "10"}
    title = c["bond_code"] + (" 債券產品說明書" if full_product else " 債券產品說明書摘要" if automatic else " 債券研究摘要")
    mode = "示範資料" if doc.dataset == "demo" else "實際資料"
    if doc.model.get("mode") == "mock":
        mode += "／模擬生成"
    metadata = f"{label}｜{mode}｜BondScribe 1.0"
    if timestamp:
        metadata += "｜" + (
            _taipei_timestamp(timestamp) if enriched else timestamp.isoformat()
        )
    intro = "本文整理所選債券的基本條款、評等與原文摘要，供內部覆核及來源查證。關鍵事實以下方核對表為準，敘述仍須配合引用原文閱讀。"
    if automatic:
        intro = "本文整理本單位已收錄的債券條款、信用評等、參考行情及原文摘要，供快速了解產品與查證來源。內容已通過系統檢核；未取得的資料會明示，已取得資料更新後會重新產生版本。"
    if enriched:
        intro = "本文依已收錄原文整理經核對的債券條款。申報時評等與發售價格依文件日期列示，不能視為現行信評或即時行情；尚未完成核對的資料會分別說明。請配合引用原文閱讀。"
    if full_product:
        intro = "本文依適用原文完整整理中文產品條款，包含核心規格、各章節條件及原文出處對照。申報時揭露資訊依文件日期列示，請配合引用原文閱讀。"
    rows = fact_rows(
        facts,
        include_market=automatic,
        presentation_version=doc.manifest.get("template_version", "7"),
    )
    facts_title = "基本條款與原文披露" if enriched else "基本條款與評等"
    md = (
        f"# {title}\n\n{metadata}\n\n{intro}\n\n## {facts_title}\n\n| 欄位 | 內容 |\n| --- | --- |\n"
        + "".join(f"| {k} | {v} |\n" for k, v in rows)
    )
    body = (
        f'<h1>{escape(title)}</h1><p class="meta">{escape(metadata)}</p><p>{escape(intro)}</p><h2>{facts_title}</h2><table><thead><tr><th>欄位</th><th>內容</th></tr></thead><tbody>'
        + "".join(f"<tr><td>{escape(k)}</td><td>{escape(v)}</td></tr>" for k, v in rows)
        + "</tbody></table>"
    )
    word = Document()
    section = word.sections[0]
    section.page_width = Inches(8.5)
    section.page_height = Inches(11)
    section.top_margin = section.bottom_margin = Inches(0.7)
    section.left_margin = section.right_margin = Inches(0.8)
    for name in ["Normal", "Title", "Heading 1", "Heading 2"]:
        style = word.styles[name]
        style.font.name = "Noto Sans CJK TC"
        style.font.color.rgb = RGBColor(0, 0, 0)
        style.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "Noto Sans CJK TC")
    # Remove theme font overrides and the default Word Title bottom border.
    for node in word.styles.element.xpath(".//w:pBdr"):
        node.getparent().remove(node)
    for fonts in word.styles.element.xpath(".//w:rFonts"):
        for attr in list(fonts.attrib):
            if "theme" in attr.lower():
                del fonts.attrib[attr]
        fonts.set(qn("w:eastAsia"), "Noto Sans CJK TC")
    for name in ["Normal", "Title", "Heading 1", "Heading 2"]:
        word.styles[name].paragraph_format.left_indent = Inches(0)
        word.styles[name].paragraph_format.first_line_indent = Inches(0)
    word.styles["Normal"].font.size = Pt(11)
    word.styles["Normal"].paragraph_format.line_spacing = 1.25
    word.styles["Normal"].paragraph_format.space_after = Pt(7)
    word.styles["Title"].font.size = Pt(23)
    word.styles["Heading 1"].font.size = Pt(15)
    word.add_paragraph(title, "Title")
    word.add_paragraph(metadata)
    word.add_paragraph(intro)
    word.add_heading(facts_title, level=1)
    table = word.add_table(rows=1, cols=2)
    table.autofit = False
    col_widths = (Inches(2.1), Inches(4.8))
    table.columns[0].width, table.columns[1].width = col_widths
    table.rows[0].cells[0].text = "欄位"
    table.rows[0].cells[1].text = "內容"
    for k, v in rows:
        cells = table.add_row().cells
        cells[0].text = k
        cells[1].text = v
    for i, row in enumerate(table.rows):
        for col_idx, cell in enumerate(row.cells):
            cell.width = col_widths[col_idx]
            props = cell._tc.get_or_add_tcPr()
            borders = OxmlElement("w:tcBorders")
            for side in ["top", "left", "bottom", "right"]:
                el = OxmlElement("w:" + side)
                el.set(qn("w:val"), "single")
                el.set(qn("w:sz"), "4")
                el.set(qn("w:color"), "D9D9D9")
                borders.append(el)
            props.append(borders)
            margins = OxmlElement("w:tcMar")
            for side in ["top", "left", "bottom", "right"]:
                el = OxmlElement("w:" + side)
                el.set(qn("w:w"), "100")
                el.set(qn("w:type"), "dxa")
                margins.append(el)
            props.append(margins)
            if i == 0:
                fill = OxmlElement("w:shd")
                fill.set(qn("w:fill"), "E8EDF0")
                props.append(fill)
        tr_pr = row._tr.get_or_add_trPr()
        tr_pr.append(OxmlElement("w:cantSplit"))
        if i == 0:
            tr_pr.append(OxmlElement("w:tblHeader"))
    word.add_paragraph()
    for item in c["sections"]:
        title_clean = item["title"].replace(":", " ").replace("：", " ")
        md += (
            f"\n## {title_clean}\n\n{item['text']}\n\n"
            + " ".join(f"[{i}]" for i in item["evidence_chunk_ids"])
            + "\n"
        )
        body += (
            f'<h2>{escape(title_clean)}</h2><p>{escape(item["text"])}</p><p class="refs">'
            + escape(" ".join(item["evidence_chunk_ids"]))
            + "</p>"
        )
        word.add_heading(title_clean, 1)
        word.add_paragraph(item["text"])
        p = word.add_paragraph("來源 " + ", ".join(item["evidence_chunk_ids"]))
        for run in p.runs:
            run.font.size = Pt(10)
    if full_product:
        md += "\n## 原文出處對照\n\n"
        body += "<h2>原文出處對照</h2>"
        word.add_heading("原文出處對照", 1)
        claims = {item.get("section_index", index): item for index, item in enumerate(getattr(doc, "validation", {}).get("claim_evidence", []), 1)}
        grouped_quotes = {}
        for index, item in enumerate(c["sections"], 1):
            sources = [citation for citation in c["citations"] if citation["id"] in item["evidence_chunk_ids"]]
            quotes = []
            for proof in claims.get(index, {}).get("proof", []):
                for support in proof.get("evidence", []):
                    ref = support.get("source_ref", "")
                    if ref.startswith("S") and ref[1:].isdigit() and 0 < int(ref[1:]) <= len(sources):
                        quotes.append((sources[int(ref[1:]) - 1], support["quote"]))
            if not quotes:
                quotes = [(source, source["text"]) for source in sources]
            for source, quote in quotes:
                key = (source["id"], quote)
                entry = grouped_quotes.setdefault(key, {"source": source, "quote": quote, "chapters": []})
                if item["title"] not in entry["chapters"]:
                    entry["chapters"].append(item["title"])
        for entry in grouped_quotes.values():
            source, quote = entry["source"], entry["quote"]
            line = "、".join(entry["chapters"]) + "｜" + source["title"] + "｜" + source["page_or_anchor"] + "｜" + source["id"]
            md += line + "\n\n> " + quote.replace("\n", "\n> ") + "\n\n"
            body += '<p class="refs">' + escape(line) + "</p><blockquote>" + escape(quote) + "</blockquote>"
            word.add_paragraph(line)
            word.add_paragraph(quote)
    disclosure = c.get("disclosure", FULL_PRODUCT_DISCLOSURE if full_product else DISCLOSURE)
    md += "\n## 使用揭露\n\n" + disclosure + "\n\n## 來源紀錄\n\n"
    body += "<h2>使用揭露</h2><p>" + escape(disclosure) + "</p><h2>來源紀錄</h2>"
    word.add_heading("使用揭露", 1)
    word.add_paragraph(disclosure)
    if automatic and not full_product:
        # A separate break paragraph can itself overflow, creating a blank page.
        word.add_heading("來源紀錄", 1).paragraph_format.page_break_before = True
    elif full_product:
        word.add_heading("來源紀錄", 1)
    else:
        word.add_page_break()
        word.add_heading("來源紀錄", 1)
    for e in c["citations"] + c.get("fact_citations", []):
        line = f"{e['title']}｜revision {e['source_revision']}｜{e['page_or_anchor']}｜{e['id']}"
        if full_product and e.get("source_url"):
            line += "｜" + e["source_url"]
        md += line + "\n\n"
        body += '<p class="refs">' + escape(line) + "</p>"
        word.add_paragraph(line)
    word.core_properties.title = title
    word.core_properties.author = "BondScribe"
    word.core_properties.created = word.core_properties.modified = datetime(
        2026, 1, 1, tzinfo=UTC
    )
    html = (
        '<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>'
        + escape(title)
        + "</title><style>body{max-width:780px;margin:40px auto;padding:0 24px;font:16px/1.7 system-ui;color:#111}h1{font-size:28px}h2{font-size:21px;margin-top:30px}table{border-collapse:collapse;width:100%}td,th{border:1px solid #d9d9d9;padding:8px;text-align:left}th{background:#e8edf0}.refs,.meta{font-size:13px;color:#444;overflow-wrap:anywhere}@media print{body{margin:0}}</style>"
        + body
        + "</html>"
    )
    data = {"md": md.encode(), "html": html.encode(), "docx": deterministic_docx(word)}
    refs = {}
    for ext, content in data.items():
        relative = (
            f"artifacts/{doc.dataset}/{doc.bond_id}/{doc.id}/{folder}/document.{ext}"
        )
        atomic_bytes(safe_path(settings.resolved_data_dir, relative), content)
        refs[ext] = {"path": relative, "sha256": sha256(content).hexdigest()}
    return refs
