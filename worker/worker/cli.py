"""Command line tools for source configuration.

    python -m worker.cli validate-config [--config-dir DIR]
    python -m worker.cli verify-sources  [--config-dir DIR] [--slug SLUG ...] [--include-disabled]
    python -m worker.cli sync-config     [--config-dir DIR]
    python -m worker.cli ingest          [--company SLUG] [--url URL] [--due-only]
    python -m worker.cli history         [--company SLUG] [--pages N] [--all]
    python -m worker.cli classify        [--config-dir DIR] [--dry-run]
    python -m worker.cli sync-status

`validate-config` and `verify-sources` need no database. The others use DATABASE_URL (the
worker role) and never delete data. `ingest` stores real announcements from enabled RSS/Atom
sources; run `sync-config` first so the sources exist in the database.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from worker.sources.loader import LoadedConfig, validate_config_dir
from worker.sources.schema import INGESTIBLE_KINDS, SourceConfig
from worker.sources.verify import VerificationReport, make_client, verify_source

DEFAULT_CONFIG_DIR = Path("/config")


def _load(config_dir: Path) -> LoadedConfig | None:
    config, errors = validate_config_dir(config_dir)
    if config is None:
        for error in errors:
            print(f"ERROR: {error}")
        print(f"{len(errors)} configuration error(s)")
    return config


def cmd_validate(args: argparse.Namespace) -> int:
    config = _load(args.config_dir)
    if config is None:
        return 1
    sources = [s for c in config.companies for s in c.sources]
    enabled = sum(1 for s in sources if s.enabled)
    print(
        f"config OK: {len(config.categories)} categories, {len(config.companies)} companies, "
        f"{len(sources)} sources ({enabled} enabled, {len(sources) - enabled} disabled)"
    )
    return 0


def _print_report(report: VerificationReport, source: SourceConfig) -> None:
    state = "enabled" if source.enabled else "DISABLED"
    print(f"\n[{report.verdict.upper()}] {source.slug} ({state})")
    print(f"  {report.url}")
    print(f"  HTTP {report.http_status}  {report.content_type}")
    stats = report.stats
    if stats:
        newest = f"{stats.newest:%Y-%m-%d}" if stats.newest else "n/a"
        oldest = f"{stats.oldest:%Y-%m-%d}" if stats.oldest else "n/a"
        print(
            f"  entries={stats.entries} title={stats.with_title} link={stats.with_link} "
            f"date={stats.with_date} description={stats.with_summary} "
            f"dates={oldest}..{newest}"
        )
        print(
            f"  relevance rules: keep={stats.kept_by_rules} filter={stats.filtered_by_rules}; "
            f"hosts={stats.link_hosts}"
        )
    for problem in report.problems:
        print(f"  PROBLEM: {problem}")
    for warning in report.warnings:
        print(f"  warning: {warning}")


def cmd_verify(args: argparse.Namespace) -> int:
    config = _load(args.config_dir)
    if config is None:
        return 1
    selected = 0
    failed = 0
    with make_client() as client:
        for company in config.companies:
            for source in company.sources:
                if args.slug and source.slug not in args.slug:
                    continue
                if source.kind not in INGESTIBLE_KINDS:
                    continue
                if not source.enabled and not (args.include_disabled or args.slug):
                    continue
                selected += 1
                report = verify_source(client, source, company.domains())
                _print_report(report, source)
                if report.verdict == "fail" and source.enabled:
                    failed += 1
    print(f"\nverified {selected} source(s); {failed} enabled source(s) failed")
    return 1 if failed or selected == 0 else 0


async def _sync(config: LoadedConfig) -> int:
    from sqlalchemy.ext.asyncio import create_async_engine

    from worker.config import get_settings
    from worker.sources.sync import sync_config

    engine = create_async_engine(get_settings().database_url)
    try:
        async with engine.begin() as conn:  # one transaction: all or nothing
            summary = await sync_config(conn, config)
    finally:
        await engine.dispose()
    for line in summary.lines():
        print(line)
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    config = _load(args.config_dir)
    if config is None:
        return 1
    return asyncio.run(_sync(config))


async def _ingest(args: argparse.Namespace, config: LoadedConfig) -> int:
    from sqlalchemy.ext.asyncio import create_async_engine

    from worker.config import get_settings
    from worker.derive import DerivationRules
    from worker.ingest.runner import run_sources
    from worker.ingest.service import make_fetcher

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    try:
        async with make_fetcher(settings) as fetcher:
            reports = await run_sources(
                engine,
                fetcher,
                only_due=args.due_only,
                company=args.company,
                url=args.url,
                derivation=DerivationRules(config.classification, config.models),
            )
    finally:
        await engine.dispose()

    totals = {"found": 0, "inserted": 0, "updated": 0, "filtered": 0, "invalid": 0, "failed": 0}
    for r in reports:
        extra = f" error={r.error}" if r.error else ""
        print(
            f"[{r.outcome.upper()}] {r.company} {r.url} http={r.http_status} found={r.found} "
            f"inserted={r.store.inserted} updated={r.store.updated} unchanged={r.store.unchanged} "
            f"filtered={r.filtered} invalid={r.invalid} dup_in_feed={r.duplicates_in_feed}{extra}"
        )
        totals["found"] += r.found
        totals["inserted"] += r.store.inserted
        totals["updated"] += r.store.updated
        totals["filtered"] += r.filtered
        totals["invalid"] += r.invalid
        totals["failed"] += r.outcome == "failed"
    print(f"\n{len(reports)} source(s) processed: {totals}")
    return 1 if totals["failed"] else 0


async def _history(args: argparse.Namespace, config: LoadedConfig) -> int:
    from sqlalchemy.ext.asyncio import create_async_engine

    from worker.config import get_settings
    from worker.derive import DerivationRules
    from worker.ingest.history import run_history
    from worker.ingest.service import make_fetcher

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    rules = DerivationRules(config.classification, config.models)
    inserted = 0
    try:
        async with make_fetcher(settings) as fetcher:
            while True:
                reports = await run_history(
                    engine, fetcher, rules, limit=args.pages, company=args.company
                )
                for r in reports:
                    inserted += r.inserted
                    print(
                        f"{r.company:<20} read={r.read} inserted={r.inserted} "
                        f"filtered={r.filtered} failed={r.failed} remaining={r.remaining}"
                        + (f" error={r.error}" if r.error else ""),
                        flush=True,
                    )
                if not args.all or not any(r.remaining and r.read for r in reports):
                    break
    finally:
        await engine.dispose()
    print(f"\n{inserted} older announcement(s) added")
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    config = _load(args.config_dir)
    if config is None:
        return 1
    return asyncio.run(_history(args, config))


def cmd_ingest(args: argparse.Namespace) -> int:
    config = _load(args.config_dir)
    if config is None:
        return 1
    return asyncio.run(_ingest(args, config))


async def _classify(config: LoadedConfig, *, dry_run: bool) -> int:
    from sqlalchemy.ext.asyncio import create_async_engine

    from worker.config import get_settings
    from worker.derive import DerivationRules, derive

    engine = create_async_engine(get_settings().database_url)
    try:
        async with engine.connect() as conn, conn.begin() as transaction:
            result, detected = await derive(
                conn, DerivationRules(config.classification, config.models)
            )
            if dry_run:
                await transaction.rollback()
    finally:
        await engine.dispose()
    print(f"{'DRY RUN, nothing saved: ' if dry_run else ''}checked={result.checked}", end=" ")
    print(f"changed={result.changed} with_own_categories={result.with_categories}")
    for kind, count in sorted(result.kinds.items()):
        print(f"  {kind:<14} {count}")
    print(f"models: {detected.versions} versions, {detected.links} mentions")
    for label, names in (("added", detected.added), ("removed", detected.removed)):
        if names:
            print(f"  {label} ({len(names)}): {', '.join(sorted(names, key=str.casefold))}")
    if result.unknown_categories:
        missing = ", ".join(sorted(result.unknown_categories))
        print(f"WARNING: not in the database, run sync-config first: {missing}")
        return 1
    return 0


def cmd_classify(args: argparse.Namespace) -> int:
    config = _load(args.config_dir)
    if config is None:
        return 1
    return asyncio.run(_classify(config, dry_run=args.dry_run))


async def _status() -> int:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from worker.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    query = text(
        "SELECT c.slug AS company, s.url, coalesce(s.status, 'never-synced') AS status, "
        "s.consecutive_failures AS failures, s.last_synced_at, s.last_error, "
        "(SELECT count(*) FROM announcements a WHERE a.source_id = s.id) AS announcements, "
        "r.status AS run_status, r.http_status, r.items_found, r.items_new, r.items_filtered "
        "FROM sources s JOIN companies c ON c.id = s.company_id "
        "LEFT JOIN LATERAL (SELECT * FROM sync_runs x WHERE x.source_id = s.id "
        "ORDER BY x.started_at DESC LIMIT 1) r ON true ORDER BY c.slug, s.id"
    )
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(query)).mappings().all()
    finally:
        await engine.dispose()
    for r in rows:
        print(
            f"{r['company']:<16} {r['status']:<13} failures={r['failures']} "
            f"announcements={r['announcements']} last_run={r['run_status']} "
            f"http={r['http_status']} found={r['items_found']} new={r['items_new']} "
            f"filtered={r['items_filtered']}  {r['url']}"
            + (f"\n    last_error: {r['last_error']}" if r["last_error"] else "")
        )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    return asyncio.run(_status())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m worker.cli", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    for name, func, help_text in (
        ("validate-config", cmd_validate, "validate config/ (no network, no database)"),
        ("verify-sources", cmd_verify, "fetch feeds and inspect their real content"),
        ("sync-config", cmd_sync, "idempotently load config into the database"),
        ("ingest", cmd_ingest, "synchronise enabled RSS/Atom sources now"),
        ("history", cmd_history, "collect older announcements, page by page"),
        (
            "classify",
            cmd_classify,
            "re-apply the kind, category and model rules",
        ),
        ("sync-status", cmd_status, "show source status and the last run of each source"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
        p.set_defaults(func=func)
        if name == "ingest":
            p.add_argument("--company", help="only this company slug")
            p.add_argument("--url", help="only the source with this exact URL")
            p.add_argument(
                "--due-only", action="store_true", help="only sources whose poll interval elapsed"
            )
        if name == "history":
            p.add_argument("--company", help="only this company slug")
            p.add_argument("--pages", type=int, default=10, help="pages per source and round")
            p.add_argument("--all", action="store_true", help="continue until nothing is left")
        if name == "classify":
            p.add_argument("--dry-run", action="store_true", help="show the result, save nothing")
        if name == "verify-sources":
            p.add_argument("--slug", action="append", help="only this source slug (repeatable)")
            p.add_argument("--include-disabled", action="store_true")

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
