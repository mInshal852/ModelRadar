"""Schema and evaluation of config/classification.yaml (pure functions, no database)."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from worker.sources.schema import Slug, StrictModel

# 'other' means "no rule matched" and therefore cannot be assigned by a rule.
Kind = Literal["model_release", "update", "deprecation", "research"]
UNCLASSIFIED = "other"
MODEL_PLACEHOLDER = "{model}"
DESCRIPTION_CHARS = 400  # later text often mentions unrelated topics

_PLAIN = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u2010": "-", "\u2011": "-", "\u00a0": " ", "\u202f": " "}
)


def normalise(text: str | None) -> str:
    """Plain apostrophes, hyphens and single spaces, for matching only (never stored)."""
    return re.sub(r"\s+", " ", (text or "").translate(_PLAIN)).strip()


def _terms(values: Iterable[str]) -> frozenset[str]:
    return frozenset(v.strip().casefold() for v in values)


class KindRule(StrictModel):
    name: Slug
    kind: Kind
    companies: list[Slug] = Field(default_factory=list)
    title: list[str] = Field(default_factory=list)
    description: list[str] = Field(default_factory=list)
    url: list[str] = Field(default_factory=list)
    feed_categories: list[str] = Field(default_factory=list)
    unless_title: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _has_condition(self) -> "KindRule":
        if not (self.title or self.description or self.url or self.feed_categories):
            raise ValueError("needs at least one of title, description, url, feed_categories")
        return self


class CategoryRule(StrictModel):
    category: Slug
    title: list[str] = Field(default_factory=list)
    text: list[str] = Field(default_factory=list)
    feed_categories: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _has_condition(self) -> "CategoryRule":
        if not (self.title or self.text or self.feed_categories):
            raise ValueError("needs at least one of title, text or feed_categories")
        return self


@dataclass(frozen=True)
class Classification:
    kind: str
    categories: tuple[str, ...]
    rule: str | None  # name of the kind rule that matched, for explaining a result


@dataclass(frozen=True)
class _CompiledKind:
    rule: KindRule
    companies: frozenset[str]
    title: re.Pattern[str] | None
    description: re.Pattern[str] | None
    url: re.Pattern[str] | None
    feed_categories: frozenset[str]
    unless_title: re.Pattern[str] | None


@dataclass(frozen=True)
class _CompiledCategory:
    slug: str
    title: re.Pattern[str] | None
    text: re.Pattern[str] | None
    feed_categories: frozenset[str]


class ClassificationRules(StrictModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)

    model_names: list[str] = Field(default_factory=list)
    kinds: list[KindRule] = Field(default_factory=list)
    categories: list[CategoryRule] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> "ClassificationRules":
        for what, values in (
            ("kind rule name", [r.name for r in self.kinds]),
            ("category rule", [r.category for r in self.categories]),
        ):
            duplicates = sorted({v for v in values if values.count(v) > 1})
            if duplicates:
                raise ValueError(f"duplicate {what}: {', '.join(duplicates)}")
        for pattern in [
            *self.model_names,
            *(p for k in self.kinds for p in [*k.title, *k.description, *k.url, *k.unless_title]),
            *(p for c in self.categories for p in [*c.title, *c.text]),
        ]:
            self._compile_one(pattern)
        return self

    def _compile_one(self, pattern: str) -> re.Pattern[str]:
        if not pattern:
            raise ValueError("patterns must not be blank")
        if MODEL_PLACEHOLDER in pattern and not self.model_names:
            raise ValueError(f"{pattern!r} uses {MODEL_PLACEHOLDER} but model_names is empty")
        names = "(?:" + "|".join(self.model_names) + ")"
        try:
            return re.compile(pattern.replace(MODEL_PLACEHOLDER, names), re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"invalid regular expression {pattern!r}: {exc}") from exc

    def _compile(self, patterns: list[str]) -> re.Pattern[str] | None:
        if not patterns:
            return None
        return self._compile_one("|".join(f"(?:{p})" for p in patterns))

    @cached_property
    def _kinds(self) -> list[_CompiledKind]:
        return [
            _CompiledKind(
                rule=r,
                companies=frozenset(r.companies),
                title=self._compile(r.title),
                description=self._compile(r.description),
                url=self._compile(r.url),
                feed_categories=_terms(r.feed_categories),
                unless_title=self._compile(r.unless_title),
            )
            for r in self.kinds
        ]

    @cached_property
    def _categories(self) -> list[_CompiledCategory]:
        return [
            _CompiledCategory(
                r.category,
                self._compile(r.title),
                self._compile(r.text),
                _terms(r.feed_categories),
            )
            for r in self.categories
        ]

    def classify(
        self,
        *,
        company: str,
        title: str,
        description: str | None = None,
        url: str = "",
        feed_categories: Iterable[str] = (),
    ) -> Classification:
        title = normalise(title)
        summary = normalise(description)[:DESCRIPTION_CHARS]
        text = f"{title} {summary}"
        terms = _terms(feed_categories)

        kind, rule_name = UNCLASSIFIED, None
        for k in self._kinds:
            if k.companies and company not in k.companies:
                continue
            if k.title and not k.title.search(title):
                continue
            if k.description and not k.description.search(summary):
                continue
            if k.url and not k.url.search(url):
                continue
            if k.feed_categories and not (k.feed_categories & terms):
                continue
            if k.unless_title and k.unless_title.search(title):
                continue
            kind, rule_name = k.rule.kind, k.rule.name
            break

        categories = tuple(
            c.slug
            for c in self._categories
            if (c.title and c.title.search(title))
            or (c.text and c.text.search(text))
            or (c.feed_categories & terms)
        )
        return Classification(kind=kind, categories=categories, rule=rule_name)
