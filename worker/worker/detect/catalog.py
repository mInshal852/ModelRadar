"""Schema and matching of config/models.yaml (pure functions, no database)."""

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property

from pydantic import ConfigDict, Field, field_validator, model_validator

from worker.classify.rules import DESCRIPTION_CHARS, normalise
from worker.sources.schema import Slug, StrictModel

NAME_PLACEHOLDER = "{name}"

# In "Claude Opus 5, an improvement over Claude Opus 4.8" only the first name is released.
_COMPARISON = re.compile(
    r"\b(?:over|than|compared (?:to|with)|successor to|update to|updates? of|replac\w+|from"
    r"|built on|based on|powered by|like)\b",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"(?<=[a-z)\]\d])\.\s+(?=[A-Z])")


@dataclass(frozen=True)
class Found:
    family: str
    name: str  # display name
    matched_text: str  # literal (normalised) text

    @property
    def key(self) -> str:
        """Spelling variants such as "Falcon-H1R" and "Falcon H1R" are one model."""
        return re.sub(r"[-\s]+", " ", self.name).casefold()


def _compile(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"invalid regular expression {pattern!r}: {exc}") from exc


_MONTHS = "January February March April May June July August September October November December"
_DATED_TITLE = re.compile(
    r"(?:^|\brelease notes \S )(?:(?P<iso>\d{4}-\d\d-\d\d)"
    rf"|(?P<month>{_MONTHS.replace(' ', '|')}) (?P<day>\d{{1,2}}), (?P<year>\d{{4}}))$"
)
_MONTH_TITLE = re.compile(r"^\d{4}\u5e74\d{1,2}\u6708$")


def title_date(title: str) -> tuple[bool, dt.date | None]:
    """(True, date) when the title itself states when the entry is from.

    Some changelog feeds give many old entries the same wrong feed date, while the title has the
    real one. A title naming only a month returns (True, None): the day is not known.
    """
    title = normalise(title)
    if _MONTH_TITLE.match(title):
        return True, None
    m = _DATED_TITLE.search(title)
    if m is None:
        return False, None
    try:
        if m["iso"]:
            return True, dt.date.fromisoformat(m["iso"])
        return True, dt.date(int(m["year"]), _MONTHS.split().index(m["month"]) + 1, int(m["day"]))
    except ValueError:
        return False, None


class ModelFamilyRule(StrictModel):
    # Prefixes such as 'Gemini ' end with a space on purpose.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False, frozen=True)

    slug: Slug
    name: str = Field(min_length=1)
    pattern: str = Field(min_length=1)
    variants: list[str] = Field(default_factory=list)
    prefix: str = ""
    announced: list[str] = Field(default_factory=list)

    @field_validator("announced")
    @classmethod
    def _has_placeholder(cls, patterns: list[str]) -> list[str]:
        if any(NAME_PLACEHOLDER not in p for p in patterns):
            raise ValueError(f"every 'announced' pattern needs {NAME_PLACEHOLDER}")
        return patterns

    @model_validator(mode="after")
    def _compiles(self) -> "ModelFamilyRule":
        if self._regex.search(""):
            raise ValueError("pattern must not match empty text")
        _ = self._announced
        return self

    @cached_property
    def _variant(self) -> str:
        # Longest first, so that "Flash-Lite" is not read as "Flash".
        return "(?:" + "|".join(sorted(self.variants, key=len, reverse=True)) + r")\b"

    @cached_property
    def _full(self) -> str:
        if not self.variants:
            return f"(?:{self.pattern})"
        return f"(?:{self.pattern})(?:[ -]{self._variant})*"

    @cached_property
    def _regex(self) -> re.Pattern[str]:
        if not self.variants:
            return _compile(self._full)
        base = f"(?P<base>{self.pattern})(?:[ -]{self._variant})*"
        return _compile(rf"{base}(?P<more>(?:(?:, (?:and )?| and | & ){self._variant})*)")

    @cached_property
    def _announced(self) -> list[re.Pattern[str]]:
        return [_compile(p.replace(NAME_PLACEHOLDER, f"(?:{self._full})")) for p in self.announced]

    def _display(self, text: str) -> str:
        text = text.strip().rstrip(".")
        if self.prefix and not text.casefold().startswith(self.prefix.strip().casefold()):
            text = self.prefix + text
        return text

    def find(self, text: str) -> list[Found]:
        out: list[Found] = []
        for m in self._regex.finditer(text):
            more = m.group("more") if self.variants else ""
            first = m.group(0)[: len(m.group(0)) - len(more)]
            out.append(Found(self.slug, self._display(first), first.strip().rstrip(".")))
            for part in re.split(r", (?:and )?| and | & ", more):
                if part:
                    out.append(Found(self.slug, self._display(f"{m.group('base')} {part}"), part))
        return out

    def find_announced(self, text: str) -> list[Found]:
        return [f for p in self._announced for m in p.finditer(text) for f in self.find(m.group(0))]


class ModelCatalog(StrictModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    companies: dict[Slug, list[ModelFamilyRule]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _unique_families(self) -> "ModelCatalog":
        for company, families in self.companies.items():
            slugs = [f.slug for f in families]
            if len(set(slugs)) != len(slugs):
                raise ValueError(f"{company}: duplicate family slug")
        return self

    def family_names(self, company: str) -> dict[str, str]:
        return {f.slug: f.name for f in self.companies.get(company, [])}

    def mentioned(self, company: str, title: str, description: str | None) -> dict[str, Found]:
        """Every model of this company named in the title or the start of the description."""
        text = f"{normalise(title)} | {normalise(description)[:DESCRIPTION_CHARS]}"
        return _by_key(f for rule in self.companies.get(company, []) for f in rule.find(text))

    def released(
        self, company: str, title: str, description: str | None, *, is_release: bool
    ) -> dict[str, Found]:
        """Models this announcement releases.

        For a model_release announcement: the names in its title or, when the title names none
        (dated release notes), in the first sentence of the description, up to a comparison.
        """
        rules = self.companies.get(company, [])
        title, description = normalise(title), normalise(description)
        found: list[Found] = [f for rule in rules for f in rule.find_announced(title)]
        found += [f for rule in rules for f in rule.find_announced(description)]
        if is_release:
            for text in (title, _SENTENCE_END.split(description, maxsplit=1)[0]):
                head = _COMPARISON.split(text, maxsplit=1)[0]
                names = [f for rule in rules for f in rule.find(head)]
                if names:
                    found += names
                    break
        return _by_key(found)


def _by_key(found: Iterable[Found]) -> dict[str, Found]:
    out: dict[str, Found] = {}
    for f in found:
        out.setdefault(f.key, f)
    return out
