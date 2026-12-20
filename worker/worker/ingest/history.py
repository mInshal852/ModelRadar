"""Collect older announcements, one page at a time.

A feed usually holds only the newest posts. Older ones are reached in three ways:

- feeds that support it are followed page by page (`history_page_param` in the config);
- Hugging Face model lists are followed through the API's own "next" links;
- for `sitemap` sources every article listed in the company's sitemap is read once.

The pages still to be read are kept in `source_pages`, so the work is spread over many small
rounds, survives a restart and is never repeated. All requests go through the same polite
fetcher as everything else (robots.txt, per-site delay, no bypassing of refusals).
"""

import asyncio
import datetime as dt
import re
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from worker.derive import DerivationRules, derive
from worker.ingest.article import parse_article
from worker.ingest.entries import ParseResult, announcement_url_key
from worker.ingest.fetcher import FeedFetcher
from worker.ingest.runner import SourceRow, load_sources, parse_content, source_lock
from worker.ingest.store import store_entries
from worker.sources.relevance import is_relevant

MAX_ATTEMPTS = 3
MAX_FEED_PAGES = 500
PARALLEL_SOURCES = 4  # different websites; requests to one site are never parallel
_PAGE_GONE = frozenset({404, 410})


@dataclass
class HistoryReport:
    company: str
    url: str
    read: int = 0
    inserted: int = 0
    filtered: int = 0
    failed: int = 0
    remaining: int = 0
    error: str | None = None


def _feed_page(source: SourceRow, number: int) -> str:
    joiner = "&" if urlparse(source.url).query else "?"
    param = source.options.get("history_page_param")
    return f"{source.url}{joiner}{urlencode({param: number})}"


async def queue_pages(conn: AsyncConnection, source_id: int, urls: list[str]) -> int:
    """Remember pages to read; those already known are left alone. Returns how many are new."""
    if not urls:
        return 0
    result = await conn.execute(
        text(
            "INSERT INTO source_pages (source_id, url) "
            "SELECT :s, u FROM unnest(CAST(:urls AS text[])) WITH ORDINALITY AS t(u, n) ORDER BY n "
            "ON CONFLICT (source_id, url) DO NOTHING RETURNING id"
        ),
        {"s": source_id, "urls": urls},
    )
    return len(result.all())


async def queue_articles(conn: AsyncConnection, source: SourceRow, urls: list[str]) -> int:
    """Queue the articles of a sitemap that the company's other sources did not deliver."""
    stored = await conn.execute(
        text("SELECT original_url FROM announcements WHERE company_id = :c"),
        {"c": source.company_id},
    )
    known = {announcement_url_key(r.original_url) for r in stored}
    return await queue_pages(
        conn, source.id, [u for u in urls if announcement_url_key(u) not in known]
    )


async def _seed(engine: AsyncEngine, source: SourceRow) -> None:
    """The first older page of a feed or model list; later ones are found while reading."""
    if source.kind == "api":
        first = source.url
    elif source.options.get("history_page_param"):
        first = _feed_page(source, 2)
    else:
        return
    async with engine.begin() as conn:
        started = await conn.execute(
            text("SELECT 1 FROM source_pages WHERE source_id = :s LIMIT 1"), {"s": source.id}
        )
        if started.first() is None:
            await queue_pages(conn, source.id, [first])


def _not_before(source: SourceRow, parsed: ParseResult) -> ParseResult:
    """Apply `history_from`. A page with nothing recent enough counts as the end of the feed."""
    start = source.options.get("history_from")
    if start is None:
        return parsed
    first = dt.datetime.combine(dt.date.fromisoformat(start), dt.time.min, tzinfo=dt.UTC)
    kept = [e for e in parsed.entries if e.published_at is None or e.published_at >= first]
    if parsed.entries and not kept:
        return ParseResult(recognised=True)
    parsed.filtered += len(parsed.entries) - len(kept)
    parsed.entries = kept
    return parsed


def _parse_page(source: SourceRow, url: str, content: bytes) -> ParseResult:
    rules = source.relevance_rules()
    if source.kind != "sitemap":
        return _not_before(source, parse_content(source, content, rules))
    result = ParseResult(recognised=True, found=1)
    entry = parse_article(content, url, use_description=source.options.get("descriptions", True))
    if entry is None:
        return ParseResult(problems=["the page states no title"])
    # Overview pages ("Policy", "Features") state no date; every real article here does.
    dated = entry.published_at is not None
    if dated and is_relevant(rules, title=entry.title, url=url, categories=[]):
        result.entries.append(entry)
    else:
        result.filtered = 1
    return result


def _next_page(
    source: SourceRow, url: str, parsed: ParseResult, next_link: str | None
) -> list[str]:
    if source.kind == "api":
        same_site = next_link and urlparse(next_link)[:3] == urlparse(source.url)[:3]
        return [next_link] if next_link and same_site else []
    if source.kind == "sitemap" or parsed.found == 0:
        return []
    number = int(re.findall(r"\d+$", url)[0]) + 1
    return [_feed_page(source, number)] if number <= MAX_FEED_PAGES else []


async def _finish(
    conn: AsyncConnection, page_id: int, status: str, error: str | None = None
) -> None:
    await conn.execute(
        text(
            "UPDATE source_pages SET status = :st, error = :e, attempts = attempts + 1, "
            "checked_at = now() WHERE id = :id"
        ),
        {"id": page_id, "st": status, "e": error},
    )


async def read_history(
    engine: AsyncEngine,
    fetcher: FeedFetcher,
    source: SourceRow,
    derivation: DerivationRules | None = None,
    *,
    limit: int,
) -> HistoryReport:
    """Read up to `limit` waiting pages of one source, in order. Stops at the first failure."""
    report = HistoryReport(source.company_slug, source.url)
    async with source_lock(engine, source.id) as locked:
        if not locked:
            report.error = "another worker is already synchronising this source"
            return report
        await _seed(engine, source)
        for _ in range(limit):
            if not await _read_one(engine, fetcher, source, derivation, report):
                break
    async with engine.connect() as conn:
        report.remaining = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM source_pages WHERE source_id = :s AND status = 'pending'"
                ),
                {"s": source.id},
            )
        ).scalar_one()
    return report


async def _read_one(
    engine: AsyncEngine,
    fetcher: FeedFetcher,
    source: SourceRow,
    derivation: DerivationRules | None,
    report: HistoryReport,
) -> bool:
    """Read the next waiting page. False when there is none or the site should be left alone."""
    async with engine.connect() as conn:
        page = (
            await conn.execute(
                text(
                    "SELECT id, url, attempts FROM source_pages "
                    "WHERE source_id = :s AND status = 'pending' ORDER BY attempts, id LIMIT 1"
                ),
                {"s": source.id},
            )
        ).first()
    if page is None:
        return False

    outcome = await fetcher.fetch(page.url, ignore_robots=source.ignore_robots_txt)
    report.read += 1
    if outcome.kind != "ok":
        # A feed answers "not found" after its last page; that is the normal end.
        end = source.kind not in {"sitemap", "api"} and outcome.status in _PAGE_GONE
        gone = outcome.status in _PAGE_GONE
        final = gone or page.attempts + 1 >= MAX_ATTEMPTS
        async with engine.begin() as conn:
            status = "done" if end else "failed" if final else "pending"
            await _finish(conn, page.id, status, None if end else outcome.error)
        if end:
            return False
        report.failed += 1
        report.error = outcome.error
        return gone  # one missing article is no reason to stop; anything else is

    try:
        async with engine.begin() as conn:
            parsed = _parse_page(source, page.url, outcome.content)
            if parsed.recognised:
                stored = await store_entries(conn, source.company_id, source.id, parsed.entries)
                if derivation is not None and stored.changed_ids:
                    await derive(conn, derivation, announcement_ids=stored.changed_ids)
                await queue_pages(
                    conn, source.id, _next_page(source, page.url, parsed, outcome.next_link)
                )
                await _finish(conn, page.id, "done")
                report.inserted += stored.inserted
                report.filtered += parsed.filtered
                return True
            problem = parsed.problems[0]
    except Exception as exc:  # rolled back; recorded on the page
        problem = f"processing failed: {type(exc).__name__}: {exc}"[:500]
    async with engine.begin() as conn:
        await _finish(conn, page.id, "failed", problem)
    report.failed += 1
    report.error = problem
    return True


async def run_history(
    engine: AsyncEngine,
    fetcher: FeedFetcher,
    derivation: DerivationRules | None = None,
    *,
    limit: int,
    company: str | None = None,
) -> list[HistoryReport]:
    """One round over all sources. Reports only those where something was read or is waiting."""
    gate = asyncio.Semaphore(PARALLEL_SOURCES)

    async def one(source: SourceRow) -> HistoryReport:
        async with gate:
            return await read_history(engine, fetcher, source, derivation, limit=limit)

    sources = [s for s in await load_sources(engine, company=company) if s.has_history()]
    reports = await asyncio.gather(*(one(s) for s in sources))
    return [r for r in reports if r.read or r.remaining or r.error]
