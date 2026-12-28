"""Map whitespace-equivalent quotations to immutable original source spans."""

import re


def verbatim_spans(quote, source):
    """Only runs of whitespace may differ; every other character is literal."""
    if not isinstance(quote, str) or not isinstance(source, str):
        return []
    tokens = quote.split()
    if not tokens:
        return []
    pattern = re.compile(r"\s+".join(re.escape(token) for token in tokens))
    return [
        {"start": match.start(), "end": match.end(), "quote": match[0]}
        for match in pattern.finditer(source)
    ]
