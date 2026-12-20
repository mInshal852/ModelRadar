"""Hugging Face model lists and GitHub releases. All input here is synthetic."""

import datetime as dt
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import REPO_ROOT
from tests.feeds import ScriptedServer, atom, atom_entry, ok
from tests.test_config_validation import HUB, RELEASES, company, source
from tests.test_ingest_db import one, rows, setup_sources
from worker.derive import DerivationRules, derive
from worker.ingest.hub import parse_hub
from worker.ingest.runner import ingest_source
from worker.sources.loader import load_config
from worker.sources.schema import RelevanceRules, SourceConfig
from worker.sources.verify import inspect_feed

Builder = Callable[..., Path]
URL = HUB.format("acme-ai")


def model(name: str, **extra: Any) -> dict[str, Any]:
    return {"id": f"acme-ai/{name}", "createdAt": "2026-11-02T10:00:00.000Z", **extra}


def listing(*models: dict[str, Any]) -> bytes:
    return json.dumps(models).encode()


def names(*models: dict[str, Any], rules: RelevanceRules | None = None) -> list[str]:
    return [e.title for e in parse_hub(listing(*models), URL, rules).entries]


def test_a_repository_becomes_an_entry_with_only_what_the_api_states() -> None:
    result = parse_hub(listing(model("Acme-2-7B", pipeline_tag="text-generation")), URL, None)
    assert result.recognised
    (entry,) = result.entries
    assert (entry.title, entry.url) == ("Acme-2-7B", "https://huggingface.co/acme-ai/Acme-2-7B")
    assert entry.description is None
    assert entry.published_at == dt.datetime(2026, 11, 2, 10, tzinfo=dt.UTC)
    assert entry.metadata == {
        "date_basis": "repository_created",
        "feed_categories": ["text-generation"],
    }


@pytest.mark.parametrize(
    "name",
    ["A-1-GGUF", "A-1-FP8", "A-1-BF16", "A-1-4bit", "A-1-W4A16", "A-1-AWQ", "A-1-mlx-4bit"]
    + ["A-1-NVFP4", "A-1-int4", "A-1-ONNX", "A-1-DFlash", "A-tokenizer"],
)
def test_repackaged_copies_are_filtered(name: str) -> None:
    result = parse_hub(listing(model("A-1"), model(name)), URL, None)
    assert [e.title for e in result.entries] == ["A-1"]
    assert (result.found, result.filtered) == (2, 1)


@pytest.mark.parametrize("name", ["DeepSeek-V4-Flash", "GOT-OCR2_0", "A.X-4.0-VL-Light", "Hy4-8B"])
def test_real_model_names_are_kept(name: str) -> None:
    assert names(model(name)) == [name]


def test_private_foreign_and_malformed_items_are_left_out() -> None:
    foreign = {"id": "someone/Acme-2", "createdAt": "2026-11-02T10:00:00.000Z"}
    broken: list[Any] = [{"id": None}, "text", {}]
    assert names(model("A"), model("B", private=True), foreign, *broken) == ["A"]


def test_rules_apply_and_a_missing_date_stays_unknown() -> None:
    rules = RelevanceRules(exclude_title_patterns=["-base$"])
    assert names(model("A"), model("A-Base"), rules=rules) == ["A"]
    (entry,) = parse_hub(listing({"id": "acme-ai/A"}), URL, None).entries
    assert (entry.published_at, entry.published_precision) == (None, None)


@pytest.mark.parametrize("content", [b"<html></html>", b'{"error": "x"}', b""])
def test_anything_else_is_not_a_model_list(content: bytes) -> None:
    assert not parse_hub(content, URL, None).recognised


def hub_source(**extra: Any) -> dict[str, Any]:
    return source(kind="api", url=URL, hosting="official_third_party", hosting_notes="API", **extra)


def test_verification_reads_model_lists() -> None:
    now = dt.datetime(2026, 11, 10, tzinfo=dt.UTC)
    config = SourceConfig.model_validate(hub_source())
    report = inspect_feed(listing(model("A"), model("B")), config, set(), now=now)
    assert report.verdict != "fail"
    assert report.stats is not None
    assert (report.stats.entries, report.stats.off_domain_links) == (2, 0)
    assert inspect_feed(b"<html></html>", config, set(), now=now).verdict == "fail"


async def test_model_lists_are_ingested_classified_and_detected(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    accounts = {"huggingface": ["acme-ai"], "evidence": "linked"}
    acme = company(accounts=accounts, sources=[hub_source()])
    (row,) = await setup_sources(worker_engine, make_config, acme=acme)
    body = listing(model("Acme-2-7B", pipeline_tag="text-generation"), model("Acme-2-7B-GGUF"))
    report = await ingest_source(worker_engine, ScriptedServer(ok(body)).fetcher(), row)
    assert (report.outcome, report.filtered) == ("success", 1)
    stored = await rows(
        worker_engine, "SELECT title, metadata->>'date_basis' AS basis FROM announcements"
    )
    assert [(r.title, r.basis) for r in stored] == [("Acme-2-7B", "repository_created")]

    config = load_config(REPO_ROOT / "config")
    async with worker_engine.begin() as conn:
        await derive(conn, DerivationRules(config.classification, config.models))
    assert (await one(worker_engine, "SELECT kind FROM announcements")).kind == "model_release"


async def test_github_releases_are_ingested(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    url = RELEASES.format("acme-labs")
    accounts = {"github": ["acme-labs"], "evidence": "linked"}
    acme = company(accounts=accounts, sources=[source(kind="github", url=url)])
    (row,) = await setup_sources(worker_engine, make_config, acme=acme)
    link = "https://github.com/acme-labs/model/releases/tag/v2"
    server = ScriptedServer(ok(atom(atom_entry("v2", link))))
    assert (await ingest_source(worker_engine, server.fetcher(), row)).outcome == "success"
    stored = await one(worker_engine, "SELECT original_url FROM announcements")
    assert stored.original_url == link
