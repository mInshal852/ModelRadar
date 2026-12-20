"""Model detection: the real patterns against real published texts, and the database writes."""

import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import REPO_ROOT
from tests.feeds import ScriptedServer, ok, rss, rss_item
from tests.test_ingest_db import setup_sources
from worker.classify.rules import ClassificationRules
from worker.derive import DerivationRules, derive
from worker.detect.catalog import ModelCatalog, title_date
from worker.ingest.runner import ingest_source
from worker.sources.loader import load_config

Builder = Callable[..., Path]
NOTES = "Claude Platform release notes — June 9, 2026"


@pytest.fixture(scope="module")
def catalog() -> ModelCatalog:
    return load_config(REPO_ROOT / "config").models


@pytest.mark.parametrize(
    ("company", "title", "description", "expected"),
    [
        ("openai", "Introducing GPT‑6.3 Astra", None, {"GPT-6.3 Astra"}),
        ("openai", "Introducing GPT-6 Sol and Luna", None, {"GPT-6 Sol", "GPT-6 Luna"}),
        ("openai", "Introducing OpenAI o3 and o4-mini", None, {"o3", "o4-mini"}),
        ("openai", "Introducing GPT-5.3-Codex-Spark", None, {"GPT-5.3-Codex-Spark"}),
        ("openai", "Introducing gpt-oss", None, {"gpt-oss"}),
        (
            "google-deepmind",
            "Introducing Gemini 3.6 Flash, 3.5 Flash-Lite, and 3.5 Flash Cyber",
            None,
            {"Gemini 3.6 Flash", "Gemini 3.5 Flash-Lite", "Gemini 3.5 Flash Cyber"},
        ),
        (
            "anthropic",
            NOTES,
            "We’ve launched Claude Fable 5 (claude-fable-5), our most capable model, alongside "
            "Claude Mythos 5. Read about Claude Opus 4.8.",
            {"Claude Fable 5", "Claude Mythos 5"},
        ),
        (
            "anthropic",
            NOTES,
            "We’ve launched Claude Opus 5, a step-change improvement over Claude Opus 4.8.",
            {"Claude Opus 5"},
        ),
        ("sarvam-ai", "Open-Sourcing Sarvam 30B and 105B", None, {"Sarvam 30B", "Sarvam 105B"}),
        ("qwen", "Qwen3.6-35B-A3B: Agentic Coding Power", None, {"Qwen3.6-35B-A3B"}),
        ("suno", "Introducing v6", None, {"Suno v6"}),
        ("openai", "Introducing OpenAI Privacy Filter", None, set()),
        ("anthropic", "Claude 2", None, {"Claude 2"}),
        ("anthropic", "Claude 3.7 Sonnet and Claude Code", None, {"Claude 3.7 Sonnet"}),
        (
            "anthropic",
            "Introducing computer use, a new Claude 3.5 Sonnet, and Claude 3.5 Haiku",
            None,
            {"Claude 3.5 Sonnet", "Claude 3.5 Haiku"},
        ),
        ("black-forest-labs", "FLUX.2: Frontier Visual Intelligence", None, {"FLUX.2"}),
        # Repository names are used whole.
        ("deepseek", "DeepSeek-V4.1-Flash-1214", None, {"DeepSeek-V4.1-Flash-1214"}),
        ("tencent", "Hy-MT3-30B-A3B", None, {"Hy-MT3-30B-A3B"}),
        ("stepfun", "Step-3.7-Flash", None, {"Step-3.7-Flash"}),
        ("sber", "GigaChat3.5-432B-A28B", None, {"GigaChat3.5-432B-A28B"}),
        ("sk-telecom", "A.X-K2", None, {"A.X-K2"}),
        ("preferred-networks", "plamo-2.1-8b-vl", None, {"plamo-2.1-8b-vl"}),
    ],
)
def test_released_models_of_real_titles(
    catalog: ModelCatalog, company: str, title: str, description: str | None, expected: set[str]
) -> None:
    found = catalog.released(company, title, description, is_release=True)
    assert {f.name for f in found.values()} == expected


def test_a_mention_is_not_a_release(catalog: ModelCatalog) -> None:
    args = ("openai", "Better prompt caching for GPT-6", None)
    assert catalog.released(*args, is_release=False) == {}
    assert {f.name for f in catalog.mentioned(*args).values()} == {"GPT-6"}


def test_other_companies_models_are_ignored(catalog: ModelCatalog) -> None:
    assert catalog.mentioned("mistral-ai", "GLM-5.4 is now available on Mistral Cloud", None) == {}


def test_kimi_digest_lists_launches_but_not_other_names(catalog: ModelCatalog) -> None:
    body = "🚀 Kimi K3 上线开放平台 API。请使用 Kimi K2.6 或 kimi-k2.5"
    found = catalog.released("moonshot-ai", "2026年7月", body, is_release=False)
    assert {f.name for f in found.values()} == {"Kimi K3"}


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("2026-08-18", (True, dt.date(2026, 8, 18))),
        ("December 9, 2026", (True, dt.date(2026, 12, 9))),
        ("Claude Platform release notes — June 9, 2026", (True, dt.date(2026, 6, 9))),
        ("2026年7月", (True, None)),
        ("2026-13-45", (False, None)),
        ("Introducing GPT-5", (False, None)),
        ("Everything announced on June 9, 2026", (False, None)),
    ],
)
def test_title_date(title: str, expected: tuple[bool, dt.date | None]) -> None:
    assert title_date(title) == expected


@pytest.mark.parametrize(
    "family",
    [
        {"slug": "a", "name": "A", "pattern": "("},
        {"slug": "a", "name": "A", "pattern": "x*"},
        {"slug": "a", "name": "A", "pattern": "x", "announced": ["released"]},
    ],
)
def test_invalid_families_are_rejected(family: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ModelCatalog.model_validate({"companies": {"acme": [family]}})


# --- database -------------------------------------------------------------------------------

RULES = DerivationRules(
    ClassificationRules.model_validate(
        {
            "kinds": [{"name": "launch", "kind": "model_release", "title": ["^Introducing"]}],
            "categories": [{"category": "cat-two", "title": ["^Introducing"]}],
        }
    ),
    ModelCatalog.model_validate(
        {"companies": {"acme": [{"slug": "alpha", "name": "Alpha", "pattern": r"Alpha \d"}]}}
    ),
)


async def stored(engine: AsyncEngine) -> list[tuple[Any, ...]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT m.family_name, v.display_name, v.first_announced_at::date::text, a.title, "
                "(SELECT count(*) FROM announcement_models am WHERE am.model_version_id = v.id), "
                "(SELECT count(*) FROM model_version_categories c WHERE c.model_version_id = v.id) "
                "FROM model_versions v JOIN models m ON m.id = v.model_id "
                "JOIN announcements a ON a.id = v.first_announcement_id ORDER BY v.display_name"
            )
        )
        return [tuple(r) for r in rows]


async def test_models_follow_the_announcements_and_the_rules(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    [src] = await setup_sources(worker_engine, make_config)

    def item(n: int, title: str, date: str) -> str:
        return rss_item(title=title, link=f"https://acme.test/p/{n}", date=date)

    later = item(1, "Introducing Alpha 1 again", "2026-11-05")
    server = ScriptedServer(
        ok(rss(later, item(2, "Tips for Alpha 1 and Alpha 9", "2026-11-06"))),
        ok(rss(later, item(3, "Introducing Alpha 1", "2026-11-01"))),
    )
    fetcher = server.fetcher()

    await ingest_source(worker_engine, fetcher, src, RULES)
    # Alpha 9 is only mentioned, so it is not a model.
    assert await stored(worker_engine) == [
        ("Alpha", "Alpha 1", "2026-11-05", "Introducing Alpha 1 again", 2, 1)
    ]

    # An older release announcement arriving later becomes the first one.
    await ingest_source(worker_engine, fetcher, src, RULES)
    expected = [("Alpha", "Alpha 1", "2026-11-01", "Introducing Alpha 1", 3, 1)]
    assert await stored(worker_engine) == expected

    async with worker_engine.begin() as conn:
        _, again = await derive(conn, RULES)
    assert (again.versions, again.added, again.removed) == (1, [], [])
    assert await stored(worker_engine) == expected

    async with worker_engine.begin() as conn:
        _, gone = await derive(conn, DerivationRules(RULES.classification))
    assert gone.removed == ["Alpha 1"]
    assert await stored(worker_engine) == []
