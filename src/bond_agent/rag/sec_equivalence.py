"""Exact-byte comparison of nonfinancial SEC script-resource observations."""

import re
from html import unescape
from html.parser import HTMLParser

from bond_agent.errors import AppError
from bond_agent.ingestion.sec import SecEdgarProvider
from bond_agent.rag.limits import MAX_RAW_BYTES

POLICY = "sec-script-src-equivalence-1"
MAX_SCRIPT_TAGS = 64
MAX_TAGS = 50_000
MAX_SCRIPT_TAG_CHARS = 8192
MAX_SRC_CHARS = 4096
MAX_LINE_BREAKS = 100_000
TEXT_CONTEXTS = {
    "textarea",
    "title",
    "xmp",
    "iframe",
    "noembed",
    "noframes",
    "noscript",
    "plaintext",
}
SPACE = " \t\r\n\f"
ATTRIBUTE = re.compile(r"[A-Za-z_:][A-Za-z0-9_:.-]*", re.ASCII)


def official_sec_url(url):
    if (
        not isinstance(url, str)
        or not url
        or "#" in url
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
    ):
        return False
    try:
        SecEdgarProvider.check_url(url)
        return True
    except (AppError, ValueError):
        return False


class _RefuseEquivalence(Exception):
    pass


def _script_attributes(raw):
    """Lex the real attributes, never src-looking text inside another value."""
    start = re.match(r"<script(?=[ \t\r\n\f/>])", raw, re.IGNORECASE | re.ASCII)
    if not start or len(raw) > MAX_SCRIPT_TAG_CHARS or "\x00" in raw:
        raise _RefuseEquivalence
    position, attributes, spans, names = start.end(), [], [], set()
    while position < len(raw):
        before = position
        while position < len(raw) and raw[position] in SPACE:
            position += 1
        if raw[position:] in {">", "/>"}:
            return attributes, spans
        if position == before:
            raise _RefuseEquivalence
        name_match = ATTRIBUTE.match(raw, position)
        if not name_match:
            raise _RefuseEquivalence
        name = name_match.group().lower()
        if name in names:
            raise _RefuseEquivalence
        names.add(name)
        position = name_match.end()
        name_end = position
        while position < len(raw) and raw[position] in SPACE:
            position += 1
        value = None
        if position < len(raw) and raw[position] == "=":
            position += 1
            while position < len(raw) and raw[position] in SPACE:
                position += 1
            if position >= len(raw):
                raise _RefuseEquivalence
            quoted = raw[position] in {"'", '"'}
            if quoted:
                quote = raw[position]
                begin = position + 1
                end = raw.find(quote, begin)
                if end < 0:
                    raise _RefuseEquivalence
                value = raw[begin:end]
                position = end + 1
            else:
                begin = position
                while position < len(raw) and raw[position] not in SPACE + ">":
                    if raw[position] in "'\"=<>`":
                        raise _RefuseEquivalence
                    position += 1
                end = position
                value = raw[begin:end]
                if not value:
                    raise _RefuseEquivalence
            if name == "src":
                if not quoted or not value.strip() or len(value) > MAX_SRC_CHARS:
                    raise _RefuseEquivalence
                spans.append((begin, end))
        elif name == "src":
            raise _RefuseEquivalence
        else:
            # Whitespace consumed while looking for '=' belongs to the next
            # attribute when this is a valid boolean attribute such as defer.
            position = name_end
        attributes.append((name, unescape(value) if value is not None else None))
    raise _RefuseEquivalence


class _ScriptLocations(HTMLParser):
    def __init__(self, data):
        super().__init__(convert_charrefs=False)
        # Latin1 is one code point per byte; HTMLParser counts only LF lines.
        self.original = data.decode("latin1")
        self.lines = [0]
        for match in re.finditer("\n", self.original):
            if len(self.lines) > MAX_LINE_BREAKS:
                raise _RefuseEquivalence
            self.lines.append(match.end())
        self.spans = []
        self.tags = self.scripts = 0
        self.raw_tag = None
        self.text_context = None

    def _start(self, tag, attrs):
        self.tags += 1
        if self.tags > MAX_TAGS:
            raise _RefuseEquivalence
        if tag != "script":
            return
        if self.text_context is not None:
            raise _RefuseEquivalence
        self.scripts += 1
        if self.scripts > MAX_SCRIPT_TAGS:
            raise _RefuseEquivalence
        raw = self.get_starttag_text()
        line, column = self.getpos()
        offset = self.lines[line - 1] + column
        if not self.original.startswith(raw, offset):
            raise _RefuseEquivalence
        attributes, spans = _script_attributes(raw)
        if attributes != attrs:
            raise _RefuseEquivalence
        self.spans.extend((offset + start, offset + end) for start, end in spans)

    def handle_starttag(self, tag, attrs):
        if tag in TEXT_CONTEXTS and self.text_context is None:
            self.text_context = tag
        self._start(tag, attrs)
        if tag in {"script", "style"}:
            self.raw_tag = tag

    def handle_startendtag(self, tag, attrs):
        if tag in {"script", "style"} | TEXT_CONTEXTS:
            # These are nonvoid raw-text elements in HTML. Treating '/>' as a
            # close could misread inline src-looking text as real attributes.
            raise _RefuseEquivalence
        self._start(tag, attrs)

    def handle_endtag(self, tag):
        ending_context = self.text_context == tag and tag != "plaintext"
        if tag == "script" or ending_context:
            line, column = self.getpos()
            offset = self.lines[line - 1] + column
            end = self.original.find(">", offset)
            if end < 0 or not re.fullmatch(
                r"</" + re.escape(tag) + r"[ \t\r\n\f]*>",
                self.original[offset : end + 1],
                re.IGNORECASE | re.ASCII,
            ):
                raise _RefuseEquivalence
        if ending_context:
            self.text_context = None
        if self.raw_tag == tag:
            self.raw_tag = None

    def handle_data(self, data):
        if self.raw_tag is None and re.search(
            r"<script\b", data, re.IGNORECASE | re.ASCII
        ):
            raise _RefuseEquivalence

    def masked(self):
        self.feed(self.original)
        self.close()
        if self.raw_tag is not None or self.text_context is not None or not self.spans:
            raise _RefuseEquivalence
        parts, last = [], 0
        for start, end in self.spans:
            if not last <= start < end <= len(self.original):
                raise _RefuseEquivalence
            parts.extend((self.original[last:start], "__SEC_SCRIPT_LOCATION__"))
            last = end
        parts.append(self.original[last:])
        return "".join(parts).encode("latin1"), len(self.spans)


def equivalent_sec_html(original, observed, original_pages, observed_pages):
    """Only exact src-value differences AND identical protected parser pages pass."""
    if (
        not isinstance(original, bytes)
        or not isinstance(observed, bytes)
        or original == observed
        or max(len(original), len(observed)) > MAX_RAW_BYTES
        or not original_pages
        or original_pages != observed_pages
    ):
        return False
    try:
        old, count = _ScriptLocations(original).masked()
        new, new_count = _ScriptLocations(observed).masked()
        return count == new_count and old == new
    except (_RefuseEquivalence, ValueError, AssertionError):
        return False
