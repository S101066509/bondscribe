import re
from io import BytesIO

from bs4 import BeautifulSoup
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from bond_agent.errors import AppError
from bond_agent.rag.limits import (
    MAX_PAGES,
    MAX_PARSED_CHARS,
    MAX_RAW_BYTES,
    require_budget,
)


def _inline_hidden(style):
    """Handle explicit inline hiding, not stylesheets or accessibility labels."""
    declarations = {}
    for declaration in re.sub(r"/\*.*?\*/", "", style, flags=re.DOTALL).split(";"):
        name, separator, value = declaration.partition(":")
        name = name.strip().lower()
        if not separator or name not in {"display", "visibility"}:
            continue
        important = bool(re.search(r"!\s*important\s*$", value, re.IGNORECASE))
        value = (
            re.sub(r"!\s*important\s*$", "", value, flags=re.IGNORECASE).strip().lower()
        )
        previous = declarations.get(name)
        if previous is None or important or not previous[1]:
            declarations[name] = (value, important)
    return (
        declarations.get("display", (None, False))[0] == "none"
        or declarations.get("visibility", (None, False))[0] == "hidden"
    )


def visible_html(data):
    """Share visible SEC DOM filtering without flattening structural table cells."""
    soup = BeautifulSoup(data, "html.parser")
    for el in list(soup.find_all(True)):
        if el.name is None or el.attrs is None:
            continue
        if (
            el.name.lower()
            in {
                "script",
                "style",
                "iframe",
                "object",
                "noscript",
                "ix:header",
                "ix:hidden",
            }
            or el.has_attr("hidden")
            or _inline_hidden(el.get("style", ""))
        ):
            el.decompose()
    return soup


def parse_document(data, media_type):
    require_budget("raw_bytes", len(data), MAX_RAW_BYTES)
    if "pdf" in media_type:
        try:
            reader = PdfReader(BytesIO(data))
            require_budget("pages", len(reader.pages), MAX_PAGES)
            pages = []
            total = 0
            for i, page in enumerate(reader.pages, 1):
                text = page.extract_text() or ""
                total += len(text)
                require_budget("parsed_characters", total, MAX_PARSED_CHARS)
                pages.append({"anchor": f"page:{i}", "text": text})
        except (ValueError, TypeError, OSError, PyPdfError) as e:
            raise AppError("DOCUMENT_PARSE_FAILED", "PDF 無法解析。", 422) from e
        if not any(p["text"].strip() for p in pages):
            raise AppError("NEEDS_OCR", "PDF 沒有文字層，需要 OCR。", 422)
        return pages
    if "html" in media_type:
        soup = visible_html(data)
        for row in soup.find_all("tr"):
            if row.find("table") is None:
                # Source formatting can itself contain newline-space-newline
                # text nodes. Collapse a leaf row before adding our paragraph
                # boundaries, so its label, values and conditions stay together.
                # Outer rows keep their nested table/paragraph boundaries.
                row_text = " ".join(row.get_text(" ").split())
                row.clear()
                row.append(row_text)
        for block in soup.find_all(
            [
                "p",
                "div",
                "section",
                "article",
                "h1",
                "h2",
                "h3",
                "h4",
                "li",
                "tr",
                "pre",
            ]
        ):
            # Formatting paragraphs inside a leaf table row belong to that row.
            # Keep label/value/conditions together; do not spend a chunk per cell.
            row = block.find_parent("tr")
            if block.name != "tr" and row is not None and row.find("table") is None:
                continue
            block.insert_before("\n\n")
            block.insert_after("\n\n")
        text = "\n\n".join(
            " ".join(part.split())
            for part in re.split(r"\n\s*\n", soup.get_text(" "))
            if part.strip()
        )
    else:
        text = data.decode("utf-8-sig", errors="replace")
    require_budget("parsed_characters", len(text), MAX_PARSED_CHARS)
    if not text.strip():
        raise AppError("EMPTY_DOCUMENT", "文件無可用文字。", 422)
    return [{"anchor": "document", "text": text}]
