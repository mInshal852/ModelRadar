"""Read the public Hugging Face API: the models an organisation has published.

Each repository becomes one entry whose title is the repository name, exactly as published. The
API has no text and no publication date, only the date the repository was created, which can be
earlier than the public release. That is recorded as `date_basis` and shown as such.
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from worker.ingest.dates import parse_entry_date
from worker.ingest.entries import ParsedEntry, ParseResult, compute_content_hash
from worker.sources.relevance import is_relevant
from worker.sources.schema import RelevanceRules

DATE_BASIS = "repository_created"

# The same model saved in another file format or precision, or a helper file: not a new model.
_REPACKAGED = re.compile(
    r"(?:^|[-_.])(?:b?fp?\d+|mxfp\d+|nvfp\d+|w\d+a(?:fp)?\d+|int\d+|\d+[- ]?bits?|gguf|gptq|awq"
    r"|mlx|litert|onnx|openvino|exl\d|d(?:flash|spark)\d*|eagle\d*|vllm|comfy|npu|paddle|hf"
    r"|diffusers|tokenizer|processor|checkpoints?|api_doc)(?:$|[-_.])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HubModel:
    name: str
    url: str
    created_at: str | None
    task: str | None


def organisation_of(api_url: str) -> str | None:
    values = parse_qs(urlparse(api_url).query).get("author", [])
    return values[0] if len(values) == 1 else None


def hub_models(content: bytes, api_url: str) -> list[HubModel] | None:
    """Public models of the organisation in `api_url`, without repackaged copies.

    None means the response is not a model list.
    """
    try:
        data: Any = json.loads(content)
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    return list(_models(data, organisation_of(api_url)))


def _models(data: list[Any], organisation: str | None) -> Iterator[HubModel]:
    for item in data:
        repo = item.get("id") if isinstance(item, dict) else None
        if not isinstance(repo, str) or repo.count("/") != 1 or item.get("private"):
            continue
        owner, name = repo.split("/")
        if owner != organisation or _REPACKAGED.search(name):
            continue
        yield HubModel(
            name=name,
            url=f"https://huggingface.co/{repo}",
            created_at=item.get("createdAt"),
            task=item.get("pipeline_tag"),
        )


def parse_hub(content: bytes, api_url: str, rules: RelevanceRules | None) -> ParseResult:
    result = ParseResult()
    models = hub_models(content, api_url)
    if models is None:
        result.problems.append("not a Hugging Face model list")
        return result
    result.recognised = True
    result.found = len(json.loads(content))
    result.filtered = result.found - len(models)
    for model in models:
        terms = [model.task] if model.task else []
        if not is_relevant(rules, title=model.name, url=model.url, categories=terms):
            result.filtered += 1
            continue
        published_at, precision = parse_entry_date(model.created_at)
        metadata: dict[str, Any] = {"date_basis": DATE_BASIS}
        if terms:
            metadata["feed_categories"] = terms
        result.entries.append(
            ParsedEntry(
                title=model.name,
                url=model.url,
                description=None,
                published_at=published_at,
                published_precision=precision,
                content_hash=compute_content_hash(model.name, model.url, None),
                metadata=metadata,
            )
        )
    return result
