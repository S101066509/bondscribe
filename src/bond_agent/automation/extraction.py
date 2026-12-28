"""Conservative structural pricing-table extraction; source quotes remain mandatory."""

import re
from datetime import datetime
from decimal import Decimal
from hashlib import sha256

from bond_agent.rag.parsers import visible_html

MONTH = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
DATE = re.compile(MONTH + r"\s+\d{1,2},\s+\d{4}", re.IGNORECASE)
TITLE = re.compile(
    r"(?P<rate>\d{1,2}\.\d{1,18}%|Floating Rate)\s+(?:(?:Fixed Rate|Senior|Unsecured)\s+)*Notes\s+due\s+(?:"
    + MONTH
    + r"\s+\d{1,2},?\s+)?(?P<year>\d{4})",
    re.IGNORECASE,
)
NOTE_ALIAS = re.compile(
    r"\b\d{4}\s+(?:(?:Floating Rate|Fixed Rate|Senior)\s+)?Notes\s*:", re.IGNORECASE
)


def norm(value):
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def valid_isin(value):
    if not value or not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}\d", value):
        return None
    expanded = "".join(str(int(ch, 36)) if ch.isalpha() else ch for ch in value)
    digits = [int(x) for x in expanded]
    total = sum(
        (2 * n // 10 + 2 * n % 10) if i % 2 else n
        for i, n in enumerate(reversed(digits))
    )
    return value if total % 10 == 0 else None


def dates(value):
    return [
        (m.group(), datetime.strptime(m.group(), "%B %d, %Y").date().isoformat())
        for m in DATE.finditer(norm(value))
    ]


def _key(match):
    rate = match.group("rate")
    return (
        "floating" if rate.lower().startswith("floating") else Decimal(rate[:-1]),
        match.group("year"),
    )


def _row_scopes(soup):
    current, scopes = None, {}
    for node in soup.find_all(True):
        if node.name == "tr":
            scopes[id(node)] = current
        elif node.name in {
            "p",
            "div",
            "h1",
            "h2",
            "h3",
            "h4",
            "center",
            "u",
            "b",
            "strong",
        } and not node.find_parent(["table", "td", "th", "tr"]):
            text = norm(node.get_text(" ", strip=True))
            title = TITLE.match(text) if len(text) < 300 else None
            if title and len(list(TITLE.finditer(text))) == 1:
                current = _key(title)
            elif title:
                current = None
    return scopes


def _proof(block, source_hash):
    return {
        "quote": block.get("quote") or norm(block["label"] + " " + block["value"]),
        "anchor": block["anchor"],
        "raw_sha256": source_hash,
    }


def _note_group_header(row, cells):
    """A shared header may also list its tranches inside the same table cell."""
    if len(cells) != 1:
        return None
    headings = [
        cells[0],
        *(norm(h.get_text(" ")) for h in row.find_all(["u", "b", "strong"])),
    ]
    for heading in headings:
        if heading.casefold() not in {"fixed rate notes", "floating rate notes"}:
            continue
        kind = "floating" if heading.casefold().startswith("floating") else "fixed"
        members = {_key(t) for t in TITLE.finditer(cells[0])}
        if members and any(
            (k[0] == "floating") != (kind == "floating") for k in members
        ):
            return None
        return kind, members
    return None


def _shared_preamble(blocks, titles, target):
    """Common fields need a declared universe covering every explicit group."""
    first_group = next(
        (i for i, block in enumerate(blocks) if block["key"] == "_notegroup"), None
    )
    if first_group is None:
        return set()
    declarations = [
        (i, block, {_key(t) for t in TITLE.finditer(block["value"])})
        for i, block in enumerate(blocks[:first_group])
        if block["key"]
        in {"title", "titleofsecurities", "securities", "descriptionofsecurities"}
    ]
    if len(declarations) != 1:
        return set()
    position, declaration, universe = declarations[0]
    members = set().union(
        *(
            block.get("members")
            or {
                _key(t)
                for t in titles
                if (_key(t)[0] == "floating") == (block["value"] == "floating")
            }
            for block in blocks
            if block["key"] == "_notegroup"
        )
    )
    if target not in universe or universe != members:
        return set()
    return {
        id(block)
        for block in blocks[position + 1 : first_group]
        if block["scope"] == declaration["scope"]
        and block["key"].startswith(
            (
                "ranking",
                "seniority",
                "expectedratings",
                "creditratings",
                "ratings",
                "tradedate",
            )
        )
        and not TITLE.search(block["value"])
    }


def _selected_rows(blocks, own, match, text, titles):
    target = _key(match)
    aliases = {}
    for title in titles:
        found = re.match(
            r"\s*\((?:the\s+)?[\"“](\d{4}\s+(?:(?:Floating Rate|Fixed Rate|Senior)\s+)?Notes)[\"”]",
            text[title.end() : title.end() + 140],
            re.IGNORECASE,
        )
        if found:
            aliases.setdefault(norm(found.group(1)).casefold(), set()).add(_key(title))
    structural = _verified_alias_group(blocks, titles)
    for alias, keys in structural.items():
        aliases.setdefault(alias, set()).update(keys)
    own_ids = {id(block) for block in own}
    selected, group = [], set().union(*structural.values()) if structural else set()
    common = _shared_preamble(blocks, titles, target)
    for block in blocks:
        if block["key"] == "_notegroup":
            group = block.get("members") or {
                _key(t)
                for t in titles
                if (_key(t)[0] == "floating") == (block["value"] == "floating")
            }
        if block["key"] in {
            "title",
            "titleofsecurities",
            "securities",
            "descriptionofsecurities",
        }:
            group = {_key(t) for t in TITLE.finditer(block["value"])}
        tags = list(NOTE_ALIAS.finditer(block["value"]))
        if tags:
            for i, tag in enumerate(tags):
                alias = norm(tag.group()[:-1]).casefold()
                targets = aliases.get(alias)
                if targets is None and group:
                    floating_alias = "floating rate" in alias
                    targets = {
                        k
                        for k in group
                        if k[1] == alias[:4] and (k[0] == "floating") == floating_alias
                    }
                if targets == {target}:
                    stop = (
                        tags[i + 1].start()
                        if i + 1 < len(tags)
                        else len(block["value"])
                    )
                    selected.append(
                        {
                            **block,
                            "value": block["value"][tag.end() : stop].strip(),
                            "quote": norm(block["label"] + " " + block["value"]),
                            "selected_key": target,
                        }
                    )
        elif id(block) in common or (
            target in group and len({key[0] == "floating" for key in group}) == 1
            if group
            else id(block) in own_ids or block["scope"] == target
        ):
            selected.append(block)
    return selected


def _alias_values(value):
    tags = list(NOTE_ALIAS.finditer(value))
    return [
        (
            norm(tag.group()[:-1]).casefold(),
            value[
                tag.end() : tags[i + 1].start() if i + 1 < len(tags) else len(value)
            ].strip(),
        )
        for i, tag in enumerate(tags)
    ]


def _verified_alias_group(blocks, titles):
    """A shared term-sheet group needs a complete coupon/maturity alias join."""
    universe = {_key(title) for title in titles}
    if len(universe) < 2 or any(key[0] == "floating" for key in universe):
        return {}
    if any(block["key"] == "_notegroup" for block in blocks):
        return {}
    declarations = [
        block
        for block in blocks
        if block["key"] == "issue"
        and block["value"].casefold() in {"senior notes", "fixed rate notes"}
    ]
    coupon_rows = [
        block
        for block in blocks
        if block["key"] in {"couponinterestrate", "interestrate", "coupon"}
        and NOTE_ALIAS.search(block["value"])
    ]
    maturity_rows = [block for block in blocks if block["key"].startswith("maturity")]
    if len(declarations) != 1 or len(coupon_rows) != 1 or len(maturity_rows) != 1:
        return {}
    result = {}
    for alias, value in _alias_values(coupon_rows[0]["value"]):
        coupon = re.fullmatch(r"(\d{1,2}\.\d{1,18})%", value)
        if not coupon or alias in result:
            return {}
        key = (Decimal(coupon.group(1)), alias[:4])
        if key not in universe:
            return {}
        result[alias] = {key}
    if len(result) < 2 or len(set().union(*result.values())) != len(result):
        return {}
    maturities = _alias_values(maturity_rows[0]["value"])
    if len(maturities) != len(result) or {alias for alias, _ in maturities} != set(
        result
    ):
        return {}
    if any(
        len(dates(value)) != 1 or dates(value)[0][1][:4] != alias[:4]
        for alias, value in maturities
    ):
        return {}
    return result


def _one_field(rows, keys, parse, field, issues, evidence, source_hash):
    selected = [b for b in rows if b["key"].startswith(keys)]
    found = [(value, b) for b in selected for value in parse(b["value"])]
    unique = {value for value, _ in found}
    if len(unique) == 1:
        value = next(iter(unique))
        evidence[field] = _proof(next(b for v, b in found if v == value), source_hash)
        return value
    issues[field] = (
        "AMBIGUOUS_SOURCE_FIELD"
        if len(unique) > 1
        else "UNSUPPORTED_SOURCE_FIELD"
        if selected
        else "SOURCE_FIELD_NOT_DISCLOSED"
    )
    return None


def _frequencies(value):
    value = value.casefold()
    result = set()
    for pattern, frequency in (
        (r"\bsemi[ -]?annual(?:ly)?\b", 2),
        (r"\bquarterly\b", 4),
        (r"\bmonthly\b", 12),
    ):
        if re.search(pattern, value):
            result.add(frequency)
    remainder = re.sub(r"\bsemi[ -]?annual(?:ly)?\b", "", value)
    if re.search(r"\bannual(?:ly)?\b", remainder):
        result.add(1)
    annual_dates = re.match(r"(?P<dates>.+?)\s+of each year\b", value)
    if annual_dates:
        calendar = {
            (m.group(1).casefold(), int(m.group(2)))
            for m in re.finditer(
                "(" + MONTH + r")\s+(\d{1,2})(?!\d)",
                annual_dates["dates"],
                re.IGNORECASE,
            )
        }
        if len(calendar) in {1, 2, 4, 12}:
            result.add(len(calendar))
    commencing = re.fullmatch(
        r"("
        + MONTH
        + r"\s+\d{1,2})\s+and\s+("
        + MONTH
        + r"\s+\d{1,2}),\s+commencing\s+(?:on\s+)?"
        + MONTH
        + r"\s+\d{1,2},\s+\d{4}[.]?",
        value,
        re.IGNORECASE,
    )
    if commencing:
        try:
            first, second = (
                datetime.strptime(day + " 2000", "%B %d %Y")
                for day in commencing.groups()
            )
        except ValueError:
            return result
        if first.day == second.day and abs(first.month - second.month) == 6:
            result.add(2)
    return result


def _day_counts(value):
    result = set()
    for match in re.finditer(
        r"\b(30E|30|Actual|Act)\s*/\s*(360|365)\b", value, re.IGNORECASE
    ):
        unit, denominator = match.groups()
        unit = "Actual" if unit.casefold() in {"actual", "act"} else unit.upper()
        result.add(unit + "/" + denominator)
    return result


def _redemption(value):
    lower = value.casefold()
    negative = bool(
        re.fullmatch(r"not redeemable prior to maturity[.]?", lower)
        or re.search(r"\bnot redeemable\b.{0,100}\b(?:issuer|our|us)\b", lower)
        or re.search(
            r"\b(?:issuer|we)\b.{0,80}\b(?:may not|cannot)\b.{0,40}\bredeem\b", lower
        )
    )
    positive = bool(
        re.search(r"\b(?:issuer|we|company)\b.{0,100}\bmay\b.{0,100}\bredeem\b", lower)
        or re.match(r"at (?:the )?(?:company|issuer)[’']s option\b", lower)
        or re.fullmatch(
            r"at any time prior to "
            + MONTH
            + r"\s+\d{1,2},\s+\d{4},\s+make-whole call at the treasury rate\s*"
            r"\([^)]{0,200}\)\s+plus\s+\d{1,3}\s+basis points;\s+par call at any time on or after\s+"
            + MONTH
            + r"\s+\d{1,2},\s+\d{4}[.]?",
            lower,
            re.IGNORECASE,
        )
    )
    return (
        {True, False}
        if positive and negative
        else {True}
        if positive
        else {False}
        if negative
        else set()
    )


def _prices(value):
    return {
        m.group(1)
        for m in re.finditer(r"(?<![\w.])(\d{1,3}(?:\.\d{1,18})?)\s*%", value)
    }


def _source_date(rows, text):
    matches = list(
        re.finditer(
            r"(?:Free Writing Prospectus|Pricing (?:Term Sheet|Supplement))\s+dated\s+("
            + MONTH
            + r"\s+\d{1,2},\s+\d{4})",
            text,
            re.IGNORECASE,
        )
    )
    values = {
        datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat() for m in matches
    }
    if len(values) == 1:
        return next(iter(values)), "source_disclosure_date", matches[0].group()
    trade = [
        (day, b)
        for b in rows
        if b["key"].startswith("tradedate")
        for _, day in dates(b["value"])
    ]
    if not matches and len({day for day, _ in trade}) == 1:
        return (
            trade[0][0],
            "trade_date",
            norm(trade[0][1]["label"] + " " + trade[0][1]["value"]),
        )
    return None, "unknown", None


def _ratings(rows, source_hash, issues):
    pattern = re.compile(
        r"\b(?P<rating>[A-Za-z][A-Za-z0-9+\-]*)\s*(?:\((?P<outlook>[^)]+)\))?\s+by\s+(?P<agency>Moody[’']s(?: Investors Service,? Inc\.?)?|Standard\s*&\s*Poor[’']s(?: Ratings Services)?|S&P(?: Global Ratings)?|Fitch(?: Ratings)?)",
        re.IGNORECASE,
    )
    agency_first = re.compile(
        r"(?P<agency>Moody[’']s|S&P|Fitch(?: Ratings)?)\s*:\s*(?P<rating>[A-Za-z][A-Za-z0-9+\-]*)\s*(?:\((?P<outlook>[^)]+)\))?",
        re.IGNORECASE,
    )
    slash_agency = re.compile(
        r"(?P<rating>[A-Za-z][A-Za-z0-9+\-]*)\s*/\s*"
        r"(?P<outlook>Stable|Positive|Negative|Developing)\s*\("
        r"(?P<agency>Moody[’']s(?: Investors Service,? Inc\.?)?|"
        r"Standard\s*&\s*Poor[’']s(?: Ratings Services)?|S&P(?: Global Ratings)?|Fitch(?: Ratings)?)\)",
        re.IGNORECASE,
    )
    found = {}
    for block in rows:
        if not block["key"].startswith(("ratings", "expectedratings", "creditratings")):
            continue
        for match in [
            *pattern.finditer(block["value"]),
            *agency_first.finditer(block["value"]),
            *slash_agency.finditer(block["value"]),
        ]:
            original_agency = match.group("agency").strip()
            agency = (
                "Moody's"
                if "moody" in original_agency.casefold()
                else "Fitch"
                if "fitch" in original_agency.casefold()
                else "S&P"
            )
            value = {
                "agency": agency,
                "agency_original": original_agency,
                "rating": match.group("rating"),
                "outlook": norm(match.group("outlook"))
                .casefold()
                .removesuffix(" outlook")
                if match.group("outlook")
                else None,
                "nature": "expected"
                if block["key"].startswith("expected")
                else "disclosed",
                "rating_effective_at": None,
                **_proof(block, source_hash),
            }
            key = (agency.casefold(), value["rating"], value["outlook"])
            found.setdefault(key, value)
    by_agency = {}
    for agency, rating, outlook in found:
        by_agency.setdefault(agency, set()).add((rating, outlook))
    if any(len(values) > 1 for values in by_agency.values()):
        issues["issuance_disclosures.issue_ratings"] = "AMBIGUOUS_SOURCE_FIELD"
        return []
    return list(found.values())


def _product_fields(rows, text, currency, source_hash):
    issues, evidence = {}, {}
    fields = {
        "payment_frequency": _one_field(
            rows,
            (
                "interestpaymentdate",
                "floatingrateinterestpaymentdate",
                "paymentfrequency",
                "couponfrequency",
            ),
            _frequencies,
            "payment_frequency",
            issues,
            evidence,
            source_hash,
        ),
        "day_count": _one_field(
            rows, ("daycount",), _day_counts, "day_count", issues, evidence, source_hash
        ),
        "callable": _one_field(
            rows,
            ("redemption", "noredemption", "optionalredemption"),
            _redemption,
            "callable",
            issues,
            evidence,
            source_hash,
        ),
        "seniority": _one_field(
            rows,
            ("ranking", "seniority"),
            lambda value: (
                {norm(value).casefold()}
                if norm(value).casefold()
                in {"senior unsecured", "senior secured", "subordinated"}
                else set()
            ),
            "seniority",
            issues,
            evidence,
            source_hash,
        ),
    }
    price = _one_field(
        rows,
        ("pricetopublic", "publicofferingprice", "issueprice", "offeringprice"),
        _prices,
        "issuance_disclosures.offering_price",
        issues,
        evidence,
        source_hash,
    )
    ratings = _ratings(rows, source_hash, issues)
    if price is not None or ratings:
        disclosed_on, kind, date_quote = _source_date(rows, text)
        fields["issuance_disclosures"] = {
            "schema_version": 1,
            "disclosed_on": disclosed_on,
            "as_of_kind": kind,
            "issue_ratings": ratings,
            "offering_price": {
                "price_pct_of_par": price,
                "currency": currency,
                "quote_type": "offering_price",
                **evidence["issuance_disclosures.offering_price"],
            }
            if price is not None
            else None,
            "source_evidence": {"date_quote": date_quote, "raw_sha256": source_hash},
        }
    return fields, evidence, issues


def parse_pricing(html, as_of=None, *, source_sha256=None):
    as_of = as_of or datetime.now().date().isoformat()
    soup = visible_html(html)
    source_sha256 = (
        source_sha256
        or sha256(html if isinstance(html, bytes) else html.encode()).hexdigest()
    )
    scopes = _row_scopes(soup)
    text = norm(soup.get_text(" ", strip=True))
    blocks = []
    current = previous = None
    for ti, table in enumerate(soup.find_all("table")):
        if table.find("table"):
            continue
        current = None
        first_row = True
        for row_index, tr in enumerate(table.find_all("tr")):
            cells = [
                norm(c.get_text(" ", strip=True))
                for c in tr.find_all(["td", "th"], recursive=False)
            ]
            cells = [c for c in cells if c]
            if not cells:
                continue
            if (
                first_row
                and len(cells) == 1
                and NOTE_ALIAS.match(cells[0])
                and previous
                and previous["key"].startswith(("optionalredemption", "redemption"))
            ):
                current = {
                    **previous,
                    "table": ti,
                    "label": "",
                    "value": cells[0],
                    "anchor": f"html:table:{ti}/row:{row_index}",
                }
                blocks.append(current)
                first_row = False
                continue
            first_row = False
            group_header = _note_group_header(tr, cells)
            if group_header:
                blocks.append(
                    {
                        "table": ti,
                        "key": "_notegroup",
                        "label": cells[0],
                        "value": group_header[0],
                        "members": group_header[1],
                        "scope": None,
                        "anchor": f"html:table:{ti}/row:{row_index}",
                    }
                )
                current = None
                continue
            first = cells[0]
            key = re.sub(r"[^a-z]", "", first.lower())
            alias = bool(
                re.match(
                    r"^\d{4}\s+(?:Floating Rate |Fixed Rate |Senior )?Notes",
                    first,
                    re.IGNORECASE,
                )
            )
            is_label = (
                len(cells) > 1
                and len(first) < 120
                and not alias
                and (
                    ":" in first
                    or key.startswith(
                        (
                            "maturity",
                            "settlement",
                            "closing",
                            "issuedate",
                            "coupon",
                            "cusip",
                            "isin",
                            "principalamount",
                            "aggregateprincipal",
                            "interest",
                            "daycount",
                            "optionalredemption",
                            "redemption",
                        )
                    )
                )
            )
            if is_label:
                current = {
                    "table": ti,
                    "key": key,
                    "label": first,
                    "value": " ".join(cells[1:]),
                    "scope": scopes.get(id(tr)),
                    "anchor": f"html:table:{ti}/row:{row_index}",
                }
                blocks.append(current)
            elif current:
                current["value"] += " " + " ".join(cells)
        previous = current
    title_matches = list(TITLE.finditer(text))
    seen = set()
    output = []
    for match in title_matches:
        title = norm(match.group())
        rate = match.group("rate")
        year = match.group("year")
        floating = rate.lower().startswith("floating")
        key = (floating, None if floating else str(Decimal(rate[:-1])), year)
        if key in seen:
            continue
        seen.add(key)
        maturity_blocks = [b for b in blocks if b["key"].startswith("maturity")]
        maturity_quotes = [
            (q, d, b)
            for b in maturity_blocks
            for q, d in dates(b["value"])
            if d[:4] == year
        ]
        maturity_values = {d for _, d, _ in maturity_quotes}
        maturity = next(iter(maturity_values)) if len(maturity_values) == 1 else None
        date_blocks = [
            b
            for b in blocks
            if b["key"].startswith(
                ("settlementdate", "closingdate", "issuedate", "deliverydate")
            )
        ]
        settlements = [(q, d, b) for b in date_blocks for q, d in dates(b["value"])]
        settlement_values = {d for _, d, _ in settlements}
        issue = next(iter(settlement_values)) if len(settlement_values) == 1 else None
        # Standalone tranche tables (Apple) can directly associate every field.
        tranche_tables = []
        if not floating:
            for b in blocks:
                if b["key"].startswith(("interest", "coupon")) and re.fullmatch(
                    re.escape(rate) + r"(?: per annum)?", b["value"], re.IGNORECASE
                ):
                    tranche_tables.append(b["table"])
        if floating:
            for b in blocks:
                if b["key"] not in {
                    "interest",
                    "interestrate",
                    "coupon",
                    "couponinterestrate",
                } or not any(x in b["value"] for x in ["SOFR", "EURIBOR"]):
                    continue
                years = {
                    d[:4]
                    for mb in maturity_blocks
                    if mb["table"] == b["table"]
                    for _, d in dates(mb["value"])
                }
                if years == {year}:
                    tranche_tables.append(b["table"])
        own = (
            [b for b in blocks if b["table"] in tranche_tables]
            if tranche_tables
            else []
        )
        scoped = _selected_rows(blocks, own, match, text, title_matches)
        local_dates = [
            (q, d, b)
            for b in own
            if b["key"].startswith("maturity")
            for q, d in dates(b["value"])
            if d[:4] == year
        ]
        if len({d for _, d, _ in local_dates}) == 1:
            maturity_quotes = local_dates
            maturity = local_dates[0][1]
        principal = [
            b["value"]
            for b in (own or blocks)
            if b["key"].startswith(
                ("principalamount", "aggregateprincipal", "issuesize")
            )
        ]
        cue = " ".join(principal) or text[:2000]
        detected = {
            code
            for code, found in {
                "CAD": "C$" in cue or "CAD" in cue,
                "GBP": "£" in cue or "GBP" in cue,
                "JPY": "¥" in cue or "JPY" in cue,
                "CHF": "CHF" in cue or "Swiss franc" in cue,
                "EUR": "€" in cue or "EUR" in cue,
                "USD": "$" in cue.replace("C$", "") or "USD" in cue,
            }.items()
            if found
        }
        currency = next(iter(detected)) if len(detected) == 1 else None
        aliases = [
            year + " " + ("Floating Rate Notes" if floating else "Notes"),
            year + " " + ("Floating Rate Notes" if floating else "Fixed Rate Notes"),
            year + " Senior Notes",
        ]
        isin_candidates = []
        for b in scoped or blocks:
            if not (b["key"].startswith("cusip") or b["key"].startswith("isin")):
                continue
            value = b["value"]
            for alias in aliases:
                m = re.search(
                    re.escape(alias)
                    + r"\s*:\s*(.*?)(?=\b\d{4}\s+(?:Floating Rate |Fixed Rate |Senior )?Notes\s*:|$)",
                    value,
                    re.IGNORECASE,
                )
                if m:
                    isin_candidates.extend(
                        re.findall(r"\b[A-Z]{2}[A-Z0-9]{9}\d\b", m.group(1))
                    )
            if own or b.get("selected_key") == _key(match):
                isin_candidates.extend(re.findall(r"\b[A-Z]{2}[A-Z0-9]{9}\d\b", value))
        isin = (
            next(iter(set(isin_candidates))) if len(set(isin_candidates)) == 1 else None
        )
        formula_blocks = []
        if floating:
            candidates = [
                b["value"]
                for b in own or blocks
                if b["key"]
                in {"interest", "interestrate", "coupon", "couponinterestrate"}
                and any(x in b["value"] for x in ["SOFR", "EURIBOR"])
            ]
            for value in candidates:
                matched = False
                for alias in aliases[:2]:
                    fm = re.search(
                        re.escape(alias)
                        + r"\s*:\s*(.*?)(?=\b\d{4}\s+(?:Floating Rate |Fixed Rate |Senior )?Notes\s*:|$)",
                        value,
                        re.IGNORECASE,
                    )
                    if fm:
                        formula_blocks.append(fm.group(1))
                        matched = True
                        break
                if not matched and (own or len(candidates) == 1):
                    formula_blocks.append(value)
        fields, field_evidence, field_issues = _product_fields(
            scoped, text, currency, source_sha256
        )
        if not scoped:
            for name in (
                "payment_frequency",
                "day_count",
                "callable",
                "issuance_disclosures.offering_price",
            ):
                field_issues[name] = "SOURCE_SCOPE_UNCONFIRMED"
        output.append(
            {
                "title": title,
                "coupon_type": "floating" if floating else "fixed",
                "coupon_rate_pct": None if floating else rate[:-1],
                "coupon_formula": " ".join(formula_blocks) if floating else None,
                "maturity_date": maturity,
                "issue_date": issue,
                "currency": currency,
                "isin": isin,
                **fields,
                "timing_status": "date_unconfirmed"
                if not issue
                else "future_settlement"
                if issue > as_of
                else "settlement_on_or_before_asof",
                "evidence": {
                    "title_quote": match.group(),
                    "maturity_quote": next(
                        (q for q, d, _ in maturity_quotes if d == maturity), None
                    ),
                    "issue_date_quote": next(
                        (q for q, d, _ in settlements if d == issue), None
                    ),
                    "currency_quote": cue[:500],
                    "fields": field_evidence,
                    "field_issues": field_issues,
                },
                "extraction_status": "complete_terms"
                if maturity and issue and currency
                else "requires_review",
            }
        )
    return output


def candidates(data, media_type, *, as_of=None):
    from bond_agent.rag.parsers import parse_document

    # Run the production resource/parse checks before structural extraction.
    pages = parse_document(data, media_type)
    if "html" in media_type:
        return parse_pricing(data, as_of, source_sha256=sha256(data).hexdigest())
    from html import escape

    text = "\n\n".join(p["text"] for p in pages)
    # Plain/PDF text is retained but cannot invent missing table associations.
    return parse_pricing(
        "<p>" + escape(text) + "</p>", as_of, source_sha256=sha256(data).hexdigest()
    )


def supplement_fields(row, data, media_type, *, issuer_name):
    """Read common terms only after joining an explicit same-issuance series.

    This is a deliberately supported prospectus layout, not a fallback to the
    generic accompanying prospectus. Callers must still authorize/register the
    exact raw source, enforce source policy and validate the returned evidence.
    """
    from bond_agent.rag.parsers import parse_document

    empty = {
        "fields": {},
        "evidence": {},
        "field_issues": {"_scope": "SUPPLEMENT_SCOPE_UNCONFIRMED"},
        "scope_proof": {},
    }
    if (
        "html" not in media_type.lower()
        or not isinstance(issuer_name, str)
        or not issuer_name.strip()
    ):
        return empty
    pages = parse_document(data, media_type)
    text = norm(" ".join(page["text"] for page in pages))
    soup = visible_html(data)
    paragraphs = [norm(node.get_text(" ", strip=True)) for node in soup.find_all("p")]
    declarations = [
        value
        for value in paragraphs
        if value.startswith("We are offering ") and TITLE.search(value)
    ]
    if len(declarations) != 1:
        return empty
    declaration = declarations[0]
    cover = text[: text.find(declaration)]
    if (
        norm(issuer_name).casefold() not in cover[:5000].casefold()
        or "PROSPECTUS SUPPLEMENT" not in cover
        or row.get("coupon_type") != "fixed"
        or row.get("currency") != "USD"
        or "$" not in cover
        or re.search(r"[€£¥]|\b(?:EUR|GBP|CAD|JPY|CHF)\b", cover)
        or "together with" not in declaration
        or not re.search(r'the [“"]notes[”"]', declaration)
    ):
        return empty
    try:
        expected_coupon = Decimal(str(row["coupon_rate_pct"]))
        expected_maturity = (
            datetime.strptime(row["maturity_date"], "%Y-%m-%d").date().isoformat()
        )
        expected_issue = (
            datetime.strptime(row["issue_date"], "%Y-%m-%d").date().isoformat()
        )
    except (KeyError, ValueError, TypeError):
        return empty
    aliases = {}
    for title in TITLE.finditer(declaration):
        alias_match = re.match(
            r'\s*\(the [“"](\d{4}\s+notes)[”"]',
            declaration[title.end() :],
            re.IGNORECASE,
        )
        if not alias_match or title["rate"].casefold().startswith("floating"):
            return empty
        alias = norm(alias_match[1]).casefold()
        key = _key(title)
        if alias[:4] != key[1] or alias in aliases:
            return empty
        aliases[alias] = key
    matching = [
        alias
        for alias, key in aliases.items()
        if key == (expected_coupon, expected_maturity[:4])
    ]
    if len(aliases) < 2 or len(matching) != 1:
        return empty
    alias = matching[0]
    alias_pattern = re.escape(alias)
    maturity_pattern = re.compile(
        r"\bThe " + alias_pattern + r":\s*(" + MONTH + r"\s+\d{1,2},\s+\d{4})[.]",
        re.IGNORECASE,
    )
    maturities = list(maturity_pattern.finditer(text))
    if not maturities or {
        datetime.strptime(m[1], "%B %d, %Y").date().isoformat() for m in maturities
    } != {expected_maturity}:
        return empty
    coupon_pattern = re.compile(
        r"\bThe " + alias_pattern + r":\s*(?P<rate>\d{1,2}\.\d{1,18})% per annum, from "
        r"(?P<day>" + MONTH + r"\s+\d{1,2},\s+\d{4}), payable "
        r"(?P<frequency>semi-annually|quarterly|monthly|annually) in arrears[.]",
        re.IGNORECASE,
    )
    coupons = list(coupon_pattern.finditer(text))
    if not coupons or {
        (
            Decimal(m["rate"]),
            datetime.strptime(m["day"], "%B %d, %Y").date().isoformat(),
        )
        for m in coupons
    } != {(expected_coupon, expected_issue)}:
        return empty
    delivery = re.findall(
        r"We expect that delivery of the notes will be made[^.]{0,300}on or about\s+("
        + MONTH
        + r"\s+\d{1,2},\s+\d{4})[.]",
        text,
        re.IGNORECASE,
    )
    if not delivery or {
        datetime.strptime(day, "%B %d, %Y").date().isoformat() for day in delivery
    } != {expected_issue}:
        return empty
    headings = [
        i for i, value in enumerate(paragraphs) if value == "DESCRIPTION OF NOTES"
    ]
    if len(headings) != 1:
        return empty
    heading = headings[0]
    section_start = text.find("DESCRIPTION OF NOTES")
    following = next(
        (
            value
            for value in paragraphs[heading + 1 :]
            if len(value.split()) >= 3 and len(value) <= 120 and value.isupper()
        ),
        None,
    )
    section_end = text.find(following, section_start + 1) if following else -1
    if section_start < 0 or section_end <= section_start:
        return empty
    section = text[section_start:section_end]
    raw_hash = sha256(data).hexdigest()
    result = {
        "fields": {},
        "evidence": {},
        "field_issues": {},
        "scope_proof": {
            "issuer_name": norm(issuer_name),
            "coupon_rate_pct": coupons[0]["rate"],
            "maturity_date": expected_maturity,
            "issue_date": expected_issue,
            "currency": "USD",
            "series_alias": alias,
            "declaration_quote": declaration,
            "maturity_quote": maturities[0].group(),
            "coupon_quote": coupons[0].group(),
            "raw_sha256": raw_hash,
        },
    }

    def add(field, value, quote, *, start=0):
        position = text.find(quote, start)
        if position < 0 or not 0 < len(quote) <= 2048:
            result["field_issues"][field] = "SOURCE_FIELD_EVIDENCE_BUDGET"
            return
        result["fields"][field] = value
        result["evidence"][field] = {
            "quote": quote,
            "anchor": f"html:supplement:{field}:{position}-{position + len(quote)}",
            "raw_sha256": raw_hash,
        }

    frequency = set().union(*(_frequencies(m["frequency"]) for m in coupons))
    for match in re.finditer(
        r"Interest on the notes will be paid\s+(semi-annually|quarterly|monthly|annually)\b",
        section,
        re.IGNORECASE,
    ):
        frequency.update(_frequencies(match[1]))
    if len(frequency) == 1:
        add("payment_frequency", next(iter(frequency)), coupons[0].group())
    else:
        result["field_issues"]["payment_frequency"] = "AMBIGUOUS_SOURCE_FIELD"
    basis_matches = list(
        re.finditer(
            r"Interest on the notes will be (?:paid|computed|calculated) on the basis of (?P<basis>[^.]{1,180})[.]",
            section,
            re.IGNORECASE,
        )
    )
    basis = set()
    for match in basis_matches:
        value = match["basis"]
        basis.update(_day_counts(value))
        if re.fullmatch(
            r"a 360-day year consisting of twelve 30-day months", value, re.IGNORECASE
        ):
            basis.add("30/360")
    if len(basis) == 1 and len(basis_matches) == 1:
        add(
            "day_count",
            next(iter(basis)),
            basis_matches[0].group(),
            start=section_start,
        )
    else:
        result["field_issues"]["day_count"] = (
            "AMBIGUOUS_SOURCE_FIELD" if len(basis) > 1 else "SOURCE_FIELD_NOT_DISCLOSED"
        )
    ranking = re.search(
        r"The notes will be our unsecured and unsubordinated debt and will rank equally(?: and ratably among themselves and)? with our existing and future unsecured and unsubordinated debt[.]",
        section,
        re.IGNORECASE,
    )
    contrary_rank = re.search(
        r"The notes (?:will not be|are not) our unsecured and unsubordinated debt"
        r"|The notes (?:will be|are) (?:our )?(?:senior secured|subordinated) (?:debt|obligations)",
        section,
        re.IGNORECASE,
    )
    if ranking and not contrary_rank:
        add("seniority", "senior unsecured", ranking.group(), start=section_start)
    else:
        result["field_issues"]["seniority"] = (
            "AMBIGUOUS_SOURCE_FIELD" if ranking else "SOURCE_FIELD_NOT_DISCLOSED"
        )
    redemption = re.search(
        r"Each series of notes will be redeemable as a whole or in part, at our option at any time and from time to time prior to the applicable Par Call Date\s*\(as set forth in the table below\)",
        section,
        re.IGNORECASE,
    )
    contrary_redemption = re.search(
        r"Each series of notes (?:will not be|is not) redeemable",
        section,
        re.IGNORECASE,
    )
    if redemption and not contrary_redemption:
        add("callable", True, redemption.group(), start=section_start)
    else:
        result["field_issues"]["callable"] = (
            "AMBIGUOUS_SOURCE_FIELD" if redemption else "SOURCE_FIELD_NOT_DISCLOSED"
        )
    return result


def closing_seniority(row, data, media_type):
    """Accept common Notes ranking only inside a proven same-issuance closing."""
    from bond_agent.rag.parsers import parse_document

    if not closing_proof(row, data, media_type):
        return None
    text = norm(" ".join(p["text"] for p in parse_document(data, media_type)))
    matches = list(
        re.finditer(
            r"\bThe Notes (?:will be|are)\b[^.]{0,160}\bsenior unsecured obligations\b[^.]*\.",
            text,
            re.IGNORECASE,
        )
    )
    quotes = [m for m in matches if not re.search(r"\bnot\b", m.group(), re.IGNORECASE)]
    if len(quotes) != 1:
        return None
    match = quotes[0]
    return {
        "value": "senior unsecured",
        "quote": match.group(),
        "anchor": f"document:chars:{match.start()}-{match.end()}",
        "raw_sha256": sha256(data).hexdigest(),
        "scope": "same_issuance_notes",
    }


def closing_proof(row, data, media_type):
    from bond_agent.rag.parsers import parse_document

    text = norm(" ".join(p["text"] for p in parse_document(data, media_type)))
    title = norm(row["title"]).casefold()
    quote = row.get("evidence", {}).get("issue_date_quote")
    issued = re.search(
        r"(?:completed (?:an?|its) offering|consummated the issuance and sale|notes (?:have been|were|are being|was) issued|were issued pursuant|were sold pursuant)",
        text,
        re.IGNORECASE,
    )
    if quote and quote in text and title in text.casefold() and issued:
        start = max(0, text.find(quote) - 120)
        return text[start : start + 800]
    return None
