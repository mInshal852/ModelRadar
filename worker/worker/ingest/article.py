"""Read one official article page and a company's sitemap.

Only what the page states in machine-readable form is used: title, publication date and summary
(schema.org JSON-LD, Open Graph, or the single main heading). Nothing is guessed from the text,
and a page without a date gives no date.
"""

import json
import re
from collections.abc import Iterator
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from worker.ingest.dates import parse_entry_date
from worker.ingest.entries import (
    MAX_DESCRIPTION_CHARS,
    ParsedEntry,
    announcement_url_key,
    compute_content_hash,
    html_to_text,
)

_ARTICLE_TYPES = frozenset({"article", "newsarticle", "blogposting", "techarticle", "report"})
_LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", re.DOTALL)


def sitemap_urls(content: bytes, sitemap_url: str, patterns: list[str]) -> list[str] | None:
    """Pages of the sitemap's own host that match a pattern. None: not a list of pages."""
    text = content.decode("utf-8", errors="replace")
    if "<urlset" not in text:
        return None
    host = urlparse(sitemap_url).hostname
    wanted = [re.compile(p, re.IGNORECASE) for p in patterns]
    found: dict[str, str] = {}
    for raw in _LOC.findall(text):
        url = unescape(raw)
        if urlparse(url).hostname == host and any(p.search(url) for p in wanted):
            found.setdefault(announcement_url_key(url), url)
    return list(found.values())


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.json_ld: list[str] = []
        self.headings: list[str] = []
        self._buffer: list[str] | None = None
        self._until = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "meta":
            name = (values.get("property") or values.get("name") or "").lower()
            if name and values.get("content"):
                self.meta.setdefault(name, values["content"] or "")
        elif tag == "h1" or (tag == "script" and values.get("type") == "application/ld+json"):
            self._buffer, self._until = [], tag

    def handle_endtag(self, tag: str) -> None:
        if self._buffer is not None and tag == self._until:
            text = "".join(self._buffer)
            (self.headings if tag == "h1" else self.json_ld).append(text)
            self._buffer = None

    def handle_data(self, data: str) -> None:
        if self._buffer is not None:
            self._buffer.append(data)


def _objects(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, list):
        for item in value:
            yield from _objects(item)
    elif isinstance(value, dict):
        yield value
        yield from _objects(value.get("@graph"))


def _article(blocks: list[str]) -> dict[str, Any]:
    for block in blocks:
        try:
            data = json.loads(block, strict=False)
        except ValueError:
            continue
        for item in _objects(data):
            kinds = item.get("@type")
            names = kinds if isinstance(kinds, list) else [kinds]
            if any(str(k).lower() in _ARTICLE_TYPES for k in names):
                return item
    return {}


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return re.sub(r"\s+", " ", unescape(value)).strip() or None


def parse_article(content: bytes, url: str, *, use_description: bool = True) -> ParsedEntry | None:
    """The announcement on this page, or None when the page does not state a title."""
    page = _Page()
    page.feed(content.decode("utf-8", errors="replace"))
    page.close()
    article = _article(page.json_ld)
    heading = _text(page.headings[0]) if len(page.headings) == 1 else None
    title = _text(article.get("headline")) or heading or _text(page.meta.get("og:title"))
    if title is None:
        return None
    description = None
    if use_description:
        raw = (
            article.get("description")
            or page.meta.get("og:description")
            or page.meta.get("description")
        )
        description = html_to_text(raw)[:MAX_DESCRIPTION_CHARS] if isinstance(raw, str) else None
    date = article.get("datePublished") or page.meta.get("article:published_time")
    published_at, precision = parse_entry_date(date if isinstance(date, str) else None)
    return ParsedEntry(
        title=title,
        url=url,
        description=description or None,
        published_at=published_at,
        published_precision=precision,
        content_hash=compute_content_hash(title, url, description or None),
        metadata=None,
    )
