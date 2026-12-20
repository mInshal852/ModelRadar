"""Older announcements: article pages, sitemaps and paged feeds. All input here is synthetic."""

import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.feeds import ScriptedServer, ok, rss, rss_item
from tests.test_config_validation import HUB, assert_error, company, errors_for, source
from tests.test_ingest_db import rows, setup_sources
from worker.ingest.article import parse_article, sitemap_urls
from worker.ingest.history import read_history, run_history
from worker.ingest.runner import ingest_source

Builder = Callable[..., Path]
SITEMAP = "https://acme.test/sitemap.xml"
PATTERN = r"^https://acme\.test/news/[^/]+$"


def sitemap(*urls: str) -> bytes:
    body = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    return f'<?xml version="1.0"?><urlset>{body}</urlset>'.encode()


def page(title: str = "Acme 1", date: str | None = "2024-03-04T00:00:00.000Z") -> bytes:
    stated = f', "datePublished": "{date}"' if date else ""
    return (
        "<html><head><script type='application/ld+json'>"
        f'{{"@graph": [{{"@type": "Organization", "name": "Acme"}}, {{"@type": "NewsArticle", '
        f'"headline": "{title}", "description": "About &amp; more"{stated}}}]}}</script>'
        "</head><body><h1>Other heading</h1></body></html>"
    ).encode()


# --- pages ----------------------------------------------------------------------------------


def test_structured_data_is_used_as_published() -> None:
    entry = parse_article(page(), "https://acme.test/news/1")
    assert entry is not None
    assert (entry.title, entry.description) == ("Acme 1", "About & more")
    assert entry.published_at == dt.datetime(2024, 3, 4, tzinfo=dt.UTC)


def test_heading_and_meta_tags_are_the_fallback_and_a_missing_date_stays_unknown() -> None:
    html = (
        b"<meta property=og:title content='Acme 2 | Acme'><meta content='Text' name=description>"
        b"<script type='application/ld+json'>not json</script><h1>Acme <b>2</b></h1>"
    )
    entry = parse_article(html, "https://acme.test/news/2")
    assert entry is not None
    assert (entry.title, entry.description, entry.published_at) == ("Acme 2", "Text", None)
    without = parse_article(html, "https://acme.test/news/2", use_description=False)
    assert without is not None and without.description is None


def test_a_page_without_a_title_is_not_an_announcement() -> None:
    assert parse_article(b"<html><body>Loading</body></html>", "https://acme.test/news/3") is None


def test_sitemap_keeps_matching_pages_of_its_own_host_once() -> None:
    content = sitemap(
        "https://acme.test/news/a",
        "https://acme.test/news/a/",
        "https://acme.test/about",
        "https://other.test/news/b",
    )
    assert sitemap_urls(content, SITEMAP, [PATTERN + "|/news/a/$"]) == ["https://acme.test/news/a"]
    assert sitemap_urls(b"<sitemapindex></sitemapindex>", SITEMAP, [PATTERN]) is None


# --- configuration --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"kind": "sitemap", "extractor_config": {"url_patterns": [PATTERN]}}, None),
        ({"kind": "sitemap"}, "url_patterns"),
        ({"kind": "sitemap", "extractor_config": {"url_patterns": ["("]}}, "regular expression"),
        ({"history_page_param": "paged"}, None),
        ({"history_from": "2020-01-01"}, "needs history_page_param"),
        ({"history_page_param": "offset"}, "history_page_param"),
    ],
)
def test_history_options(
    make_config: Builder, overrides: dict[str, Any], error: str | None
) -> None:
    errors = errors_for(make_config, acme=company(sources=[source(**overrides)]))
    if error is None:
        assert errors == []
    else:
        assert_error(errors, error)


# --- collecting -----------------------------------------------------------------------------


class Site:
    """Answers by URL and remembers what was requested."""

    def __init__(self, pages: dict[str, httpx.Response]) -> None:
        self.pages = pages
        self.server = ScriptedServer(httpx.Response(404))
        self.server.handler = self.handler  # type: ignore[method-assign]
        self.requested: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if not url.endswith("/robots.txt"):
            self.requested.append(url)
        return self.pages.get(url, httpx.Response(404))


async def titles(engine: AsyncEngine) -> list[str]:
    return [r.title for r in await rows(engine, "SELECT title FROM announcements ORDER BY title")]


async def page_states(engine: AsyncEngine) -> list[str]:
    return [r.status for r in await rows(engine, "SELECT status FROM source_pages ORDER BY id")]


async def test_every_article_of_a_sitemap_is_read_exactly_once(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    feed = source(slug="acme-feed", url="https://acme.test/feed.xml")
    listing = source(
        slug="acme-all", kind="sitemap", url=SITEMAP, extractor_config={"url_patterns": [PATTERN]}
    )
    acme = company(sources=[feed, listing])
    feed_row, map_row = await setup_sources(worker_engine, make_config, acme=acme)
    base = "https://acme.test/news/"
    site = Site(
        {
            feed_row.url: ok(rss(rss_item(title="Known", link=base + "known"))),
            SITEMAP: ok(sitemap(*(base + n for n in ("known", "one", "gone", "empty", "two")))),
            base + "one": ok(page("One")),
            base + "empty": ok(b"<html></html>"),
            base + "two": ok(page("Two", None)),
        }
    )
    fetcher = site.server.fetcher()
    await ingest_source(worker_engine, fetcher, feed_row)
    report = await ingest_source(worker_engine, fetcher, map_row)
    assert (report.outcome, report.found, report.queued) == ("success", 5, 4)  # "known" is stored

    first = await read_history(worker_engine, fetcher, map_row, limit=1)
    assert (first.read, first.inserted, first.remaining) == (1, 1, 3)
    rest = await read_history(worker_engine, fetcher, map_row, limit=10)
    assert (rest.read, rest.inserted, rest.failed, rest.remaining) == (3, 0, 2, 0)
    assert await titles(worker_engine) == ["Known", "One"]  # "Two" states no date
    assert await page_states(worker_engine) == ["done", "failed", "failed", "done"]

    before = len(site.requested)
    assert (await ingest_source(worker_engine, fetcher, map_row)).queued == 0
    assert (await read_history(worker_engine, fetcher, map_row, limit=10)).read == 0
    assert site.requested[before:] == [SITEMAP]


async def test_a_paged_feed_is_followed_to_its_end(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    acme = company(sources=[source(history_page_param="paged")])
    (row,) = await setup_sources(worker_engine, make_config, acme=acme)
    site = Site(
        {
            f"{row.url}?paged={n}": ok(
                rss(rss_item(title=f"Post {n}", link=f"https://acme.test/p/{n}"))
            )
            for n in (2, 3)
        }
    )
    (report,) = await run_history(worker_engine, site.server.fetcher(), limit=10)
    assert (report.read, report.inserted, report.failed, report.remaining) == (3, 2, 0, 0)
    assert await titles(worker_engine) == ["Post 2", "Post 3"]
    assert await run_history(worker_engine, site.server.fetcher(), limit=10) == []


async def test_history_from_ends_the_reading(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    feed = source(history_page_param="paged", history_from="2020-01-01")
    (row,) = await setup_sources(worker_engine, make_config, acme=company(sources=[feed]))

    def item(year: int) -> str:
        return rss_item(title=str(year), link=f"https://acme.test/{year}", date=f"{year}-05-01")

    site = Site(
        {
            f"{row.url}?paged=2": ok(rss(item(2021), item(2020), item(2019))),
            f"{row.url}?paged=3": ok(rss(item(2018), item(2017))),
            f"{row.url}?paged=4": ok(rss(item(2016))),
        }
    )
    (report,) = await run_history(worker_engine, site.server.fetcher(), limit=10)
    assert (report.read, report.inserted, report.remaining) == (2, 2, 0)
    assert await titles(worker_engine) == ["2020", "2021"]


async def test_model_lists_follow_the_next_link_of_the_same_api_only(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    url = HUB.format("acme-ai")
    accounts = {"huggingface": ["acme-ai"], "evidence": "linked"}
    api = source(kind="api", url=url, hosting="official_third_party", hosting_notes="API")
    (row,) = await setup_sources(
        worker_engine, make_config, acme=company(accounts=accounts, sources=[api])
    )
    second = "https://huggingface.co/api/models?author=acme-ai&cursor=abc"

    def models(name: str, next_url: str) -> httpx.Response:
        body = f'[{{"id": "acme-ai/{name}", "createdAt": "2023-01-01T00:00:00.000Z"}}]'.encode()
        return ok(body, link=f'<{next_url}>; rel="next"')

    first = str(httpx.URL(url))
    site = Site({first: models("A", second), second: models("B", "https://evil.test/api/models")})
    (report,) = await run_history(worker_engine, site.server.fetcher(), limit=10)
    assert (report.read, report.inserted, report.remaining) == (2, 2, 0)
    assert site.requested == [first, second]


async def test_a_refusal_stops_the_round_and_is_given_up_after_three_tries(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    acme = company(sources=[source(history_page_param="paged")])
    (row,) = await setup_sources(worker_engine, make_config, acme=acme)
    site = Site({f"{row.url}?paged=2": httpx.Response(403)})
    for remaining in (1, 1, 0):
        report = await read_history(worker_engine, site.server.fetcher(), row, limit=5)
        assert (report.read, report.failed, report.remaining) == (1, 1, remaining)
        assert report.error == "HTTP 403"
    assert await page_states(worker_engine) == ["failed"]
