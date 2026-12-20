"""Wiring: build a fetcher from settings and run the recurring ingestion loop."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from worker.config import Settings
from worker.derive import DerivationRules, derive
from worker.ingest.fetcher import FeedFetcher, FetchSettings
from worker.ingest.history import HistoryReport, run_history
from worker.ingest.runner import IngestReport, run_sources
from worker.sources.loader import validate_config_dir

logger = logging.getLogger("modelradar.ingest")


@asynccontextmanager
async def make_fetcher(settings: Settings) -> AsyncIterator[FeedFetcher]:
    async with httpx.AsyncClient(follow_redirects=True, max_redirects=5) as client:
        yield FeedFetcher(
            client,
            FetchSettings(
                timeout_seconds=settings.http_timeout_seconds,
                max_attempts=settings.http_max_attempts,
                backoff_base_seconds=settings.http_backoff_base_seconds,
                domain_min_interval_seconds=settings.http_domain_min_interval_seconds,
            ),
        )


def log_report(report: IngestReport) -> None:
    logger.info(
        "%s [%s] %s found=%d inserted=%d updated=%d filtered=%d invalid=%d%s",
        report.company,
        report.url,
        report.outcome,
        report.found,
        report.store.inserted,
        report.store.updated,
        report.filtered,
        report.invalid,
        f" error={report.error}" if report.error else "",
    )


def log_history(report: HistoryReport) -> None:
    logger.info(
        "%s [%s] older posts: read=%d inserted=%d filtered=%d failed=%d remaining=%d%s",
        report.company,
        report.url,
        report.read,
        report.inserted,
        report.filtered,
        report.failed,
        report.remaining,
        f" error={report.error}" if report.error else "",
    )


def load_rules(settings: Settings) -> DerivationRules | None:
    """The rules, or None when the configuration is invalid (ingestion then continues without)."""
    config, errors = validate_config_dir(settings.config_dir)
    if config is None:
        logger.error(
            "classification is off, invalid configuration: %s",
            "; ".join(errors),
        )
        return None
    return DerivationRules(config.classification, config.models)


async def derive_all(engine: AsyncEngine, rules: DerivationRules) -> bool:
    """Bring stored announcements in line with the current rules. False when it must be retried."""
    try:
        async with engine.begin() as conn:
            classified, detected = await derive(conn, rules)
    except Exception:
        logger.exception("classification or model detection failed; will retry next tick")
        return False
    logger.info(
        "announcements: checked=%d changed=%d unclassified=%d; models: %d (added %d, removed %d)",
        classified.checked,
        classified.changed,
        classified.unclassified,
        detected.versions,
        len(detected.added),
        len(detected.removed),
    )
    return True


async def ingestion_loop(engine: AsyncEngine, settings: Settings, stop: asyncio.Event) -> None:
    """Every tick, synchronise the sources whose poll interval has elapsed, then read a few
    pages of older announcements.

    Once after starting, kinds, categories and models are recomputed with the current rules, so a
    rule change takes effect when the worker restarts.
    """
    rules = load_rules(settings)
    up_to_date = rules is None
    logger.info("ingestion loop started (tick=%ss)", settings.ingestion_tick_seconds)
    while not stop.is_set():
        if rules is not None and not up_to_date:
            up_to_date = await derive_all(engine, rules)
        try:
            async with make_fetcher(settings) as fetcher:
                for report in await run_sources(engine, fetcher, only_due=True, derivation=rules):
                    log_report(report)
                if settings.history_pages_per_round > 0:
                    limit = settings.history_pages_per_round
                    for history in await run_history(engine, fetcher, rules, limit=limit):
                        log_history(history)
        except Exception:
            logger.exception("ingestion round failed; will retry next tick")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.ingestion_tick_seconds)
    logger.info("ingestion loop stopped")
