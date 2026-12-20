"""Classification rules: the real config against real published titles, and the database writes."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import REPO_ROOT
from tests.feeds import ScriptedServer, ok, rss, rss_item
from tests.test_ingest_db import setup_sources
from worker.classify.apply import classify_announcements
from worker.classify.rules import ClassificationRules
from worker.config import Settings
from worker.derive import DerivationRules
from worker.ingest.runner import ingest_source
from worker.ingest.service import derive_all, load_rules
from worker.sources.loader import load_config, validate_config_dir

Builder = Callable[..., Path]
NOTES = "Claude Platform release notes — December 1, 2026"


@pytest.fixture(scope="module")
def rules() -> ClassificationRules:
    return load_config(REPO_ROOT / "config").classification


# --- the real rules against real published titles -------------------------------------------


@pytest.mark.parametrize(
    ("company", "title", "description", "tags", "kind"),
    [
        (
            "openai",
            "Introducing GPT‑6.3 Astra",
            "Our new flagship model.",
            ["Product"],
            "model_release",
        ),
        (
            "openai",
            "GPT-5.6: Frontier intelligence that scales with your ambition",
            None,
            [],
            "model_release",
        ),
        ("google-deepmind", "Genie 4 is now available", None, [], "model_release"),
        (
            "google-deepmind",
            "Nano Banana 3 brings precise creative control to your images",
            None,
            [],
            "model_release",
        ),
        ("mistral-ai", "Devstral", None, [], "model_release"),
        ("mistral-ai", "Voxtral 3", None, [], "model_release"),
        (
            "allen-ai",
            "Molmo 3: Bringing 3D understanding to an open model",
            None,
            [],
            "model_release",
        ),
        (
            "voyage-ai",
            "voyage-code-4: code retrieval built for coding agents",
            None,
            [],
            "model_release",
        ),
        (
            "anthropic",
            NOTES,
            "We’ve launched Claude Opus 5.5 (claude-opus-5-5), a model for…",
            [],
            "model_release",
        ),
        # Features around a model are updates, not releases.
        (
            "anthropic",
            NOTES,
            "We’ve launched fast mode for Claude Fable 5.2 in Messages API",
            [],
            "update",
        ),
        (
            "anthropic",
            NOTES,
            "You can now set an expiration when you create an API key.",
            [],
            "update",
        ),
        ("openai", "Introducing the ChatGPT app for iOS", None, ["Product"], "update"),
        ("openai", "Fine-tuning now available for GPT-4o", None, ["Product"], "update"),
        ("google-deepmind", "Introducing computer use in Gemini 3.5 Flash", None, [], "update"),
        ("anthropic", NOTES, "We’ve retired the Claude Haiku 3 model.", [], "deprecation"),
        (
            "anthropic",
            NOTES,
            "We announced the deprecation of the Claude 1 models.",
            [],
            "deprecation",
        ),
        (
            "openai",
            "Retiring GPT-4o and OpenAI o4-mini in ChatGPT",
            None,
            ["Product"],
            "deprecation",
        ),
        ("openai", "GPT-4o System Card", None, ["Safety & Alignment"], "research"),
        ("openai", "Proximal Policy Optimization", None, ["Research"], "research"),
        ("allen-ai", "StateBench: Testing how language models track state", None, [], "research"),
        # Uncertain or company news: never promoted.
        ("mistral-ai", "Mistral raises €3B to make sovereign AI", None, [], "other"),
        ("openai", "Superalignment Fast Grants", None, ["Safety & Alignment"], "other"),
        (
            "openai",
            "How GPT-5.6 fuses frontier intelligence with frontier efficiency",
            None,
            ["Engineering"],
            "other",
        ),
        (
            "google-deepmind",
            "How Gemini 4 is helping scientists accelerate their research",
            None,
            [],
            "other",
        ),
        ("pika", "Pika vs Runway: pricing compared", None, ["Research"], "other"),
        # Older posts.
        ("anthropic", "Introducing Claude 2.1", None, [], "model_release"),
        ("anthropic", "Claude 3.5 Sonnet on GitHub Copilot", None, [], "other"),
        ("anthropic", "Introducing Claude Pro", None, [], "update"),
        ("stability-ai", "Stable Diffusion 2.0 Release", None, [], "model_release"),
        ("openai", "Introducing ChatGPT Images 2.5", None, [], "model_release"),
        ("openai", "Introducing ChatGPT Pro", None, [], "update"),
        (
            "black-forest-labs",
            "FLUX.1 Kontext now in Adobe Photoshop: Powering Every Pixel",
            None,
            [],
            "update",
        ),
    ],
)
def test_kind_of_real_titles(
    rules: ClassificationRules,
    company: str,
    title: str,
    description: str | None,
    tags: list[str],
    kind: str,
) -> None:
    result = rules.classify(
        company=company, title=title, description=description, feed_categories=tags
    )
    assert result.kind == kind, f"matched rule {result.rule}"


@pytest.mark.parametrize(
    ("title", "expected", "unexpected"),
    [
        ("Introducing GPT-5.3-Codex", {"coding-models"}, {"frontier-llms"}),
        ("Introducing GPT-5.5", {"frontier-llms"}, {"coding-models"}),
        ("Lyria 4: Evolving music generation", {"music-generation"}, set()),
        ("Gemini Robotics 2 brings whole body intelligence", {"robotics-embodied"}, set()),
        ("GPT-4o System Card", {"safety-evaluation"}, {"frontier-llms"}),
        ("Introducing WeatherNext 3", {"weather-climate"}, set()),
        ("FLUX.2: Frontier Visual Intelligence", {"image-generation"}, set()),
        ("Introducing FLUX 3.1 Video", set(), {"image-generation"}),
        ("HunyuanImage-3.0-Instruct", {"image-generation"}, set()),
        ("Introducing ChatGPT Images 2.5", {"image-generation"}, set()),
        ("Introducing Stable Diffusion 3.5", {"image-generation", "diffusion-models"}, set()),
        ("Mistral x HUMAIN", set(), {"frontier-llms", "open-weight-llms"}),
    ],
)
def test_categories_of_real_titles(
    rules: ClassificationRules, title: str, expected: set[str], unexpected: set[str]
) -> None:
    found = set(rules.classify(company="openai", title=title).categories)
    assert expected <= found
    assert not (unexpected & found)


def test_a_model_repository_is_a_release_with_the_category_of_its_task(
    rules: ClassificationRules,
) -> None:
    args = {"company": "deepseek", "title": "DeepSeek-OCR-2"}
    repo = "https://huggingface.co/deepseek-ai/DeepSeek-OCR-2"
    found = rules.classify(**args, url=repo, feed_categories=["image-text-to-text"])
    assert found.kind == "model_release"
    assert "vision-language" in found.categories
    assert rules.classify(**args, url="https://example.test/x").kind == "other"


def test_only_the_start_of_a_description_counts(rules: ClassificationRules) -> None:
    late = "x " * 250 + "text-to-speech"
    assert rules.classify(company="openai", title="News", description=late).categories == ()


# --- rule semantics and validation ----------------------------------------------------------


def make(**data: Any) -> ClassificationRules:
    return ClassificationRules.model_validate(data)


def test_first_matching_kind_wins_and_conditions_are_combined() -> None:
    r = make(
        kinds=[
            {"name": "a", "kind": "research", "title": ["new"], "description": ["paper"]},
            {"name": "b", "kind": "update", "title": ["new"], "unless_title": ["old"]},
        ]
    )
    assert r.classify(company="x", title="New", description="A paper").rule == "a"
    assert r.classify(company="x", title="New", description="A tool").rule == "b"
    assert r.classify(company="x", title="New and old").kind == "other"


@pytest.mark.parametrize(
    "data",
    [
        {"kinds": [{"name": "a", "kind": "update", "title": ["("]}]},
        {"kinds": [{"name": "a", "kind": "update", "title": [""]}]},
        {"kinds": [{"name": "a", "kind": "update"}]},
        {"kinds": [{"name": "a", "kind": "other", "title": ["x"]}]},
        {"kinds": [{"name": "a", "kind": "update", "title": ["{model}"]}]},
        {"kinds": [{"name": "a", "kind": "update", "title": ["x"]}] * 2},
        {"categories": [{"category": "c"}]},
        {"categories": [{"category": "c", "title": ["x"]}] * 2},
    ],
)
def test_invalid_rules_are_rejected(data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ClassificationRules.model_validate(data)


def test_unknown_references_are_config_errors(make_config: Builder) -> None:
    root = make_config()
    (root / "classification.yaml").write_text(
        yaml.safe_dump(
            {
                "kinds": [{"name": "a", "kind": "update", "companies": ["nope"], "title": ["x"]}],
                "categories": [{"category": "missing", "title": ["x"]}],
            }
        ),
        encoding="utf-8",
    )
    config, errors = validate_config_dir(root, expected_top_level=None)
    assert config is None
    assert any("unknown company 'nope'" in e for e in errors)
    assert any("unknown category 'missing'" in e for e in errors)


def test_real_config_requires_the_file(make_config: Builder) -> None:
    _, errors = validate_config_dir(make_config())
    assert "classification.yaml: file not found" in errors


def test_invalid_config_turns_classification_off(tmp_path: Path) -> None:
    settings = Settings(database_url="unused", config_dir=tmp_path / "missing")
    assert load_rules(settings) is None


# --- database -------------------------------------------------------------------------------

RULES = make(
    kinds=[{"name": "launch", "kind": "model_release", "title": ["^Introducing"]}],
    categories=[
        {"category": "cat-one-a", "title": ["Alpha"]},
        {"category": "cat-two", "title": ["Beta"]},
    ],
)


async def state(engine: AsyncEngine) -> dict[str, tuple[str, list[str]]]:
    async with engine.connect() as conn:
        found = await conn.execute(
            text(
                "SELECT a.title, a.kind, ARRAY(SELECT c.slug FROM announcement_categories ac "
                "JOIN categories c ON c.id = ac.category_id WHERE ac.announcement_id = a.id "
                "ORDER BY c.slug) AS cats FROM announcements a"
            )
        )
        return {r.title: (r.kind, list(r.cats)) for r in found}


async def test_ingestion_classifies_new_and_changed_entries(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    [src] = await setup_sources(worker_engine, make_config)
    link = "https://acme.test/p/1"
    server = ScriptedServer(
        ok(rss(rss_item(title="Introducing Alpha", link=link))),
        ok(rss(rss_item(title="About Beta", link=link))),
    )
    fetcher = server.fetcher()
    await ingest_source(worker_engine, fetcher, src, DerivationRules(RULES))
    assert await state(worker_engine) == {"Introducing Alpha": ("model_release", ["cat-one-a"])}

    report = await ingest_source(worker_engine, fetcher, src, DerivationRules(RULES))
    assert report.store.updated == 1
    assert await state(worker_engine) == {"About Beta": ("other", ["cat-two"])}


async def test_reclassifying_follows_rule_changes_and_is_repeatable(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    [src] = await setup_sources(worker_engine, make_config)
    server = ScriptedServer(
        ok(rss(rss_item(title="Introducing Alpha Beta", link="https://acme.test/p/1")))
    )
    await ingest_source(worker_engine, server.fetcher(), src)
    assert await state(worker_engine) == {"Introducing Alpha Beta": ("other", [])}

    assert await derive_all(worker_engine, DerivationRules(RULES))
    expected = {"Introducing Alpha Beta": ("model_release", ["cat-one-a", "cat-two"])}
    assert await state(worker_engine) == expected

    async with worker_engine.begin() as conn:
        again = await classify_announcements(conn, RULES)
    assert (again.checked, again.changed) == (1, 0)

    assert await derive_all(worker_engine, DerivationRules())
    assert await state(worker_engine) == {"Introducing Alpha Beta": ("other", [])}


async def test_categories_missing_from_the_database_are_reported(
    worker_engine: AsyncEngine, make_config: Builder
) -> None:
    [src] = await setup_sources(worker_engine, make_config)
    server = ScriptedServer(ok(rss(rss_item(title="Gamma", link="https://acme.test/p/1"))))
    await ingest_source(worker_engine, server.fetcher(), src)
    async with worker_engine.begin() as conn:
        result = await classify_announcements(
            conn, make(categories=[{"category": "not-synced", "title": ["Gamma"]}])
        )
    assert result.unknown_categories == {"not-synced"}
    assert (await state(worker_engine))["Gamma"] == ("other", [])
