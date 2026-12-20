# Classification

Every announcement gets a **kind** and, when its text is clear enough, its own **categories**.
Both come from fixed rules in `config/classification.yaml`, reviewed through pull requests. No AI
is used, and titles, descriptions, dates and URLs are never changed.

Code: `worker/worker/classify/` (`rules.py` evaluates the rules, `apply.py` writes the result).

## Kinds

| Kind | Shown as | Meaning |
|---|---|---|
| `model_release` | Model release | A named model is announced or becomes available |
| `update` | Update | A product, feature, API or availability change |
| `deprecation` | Deprecation | A model or feature is deprecated, retired or removed |
| `research` | Research | Papers, benchmarks, system cards and safety reports |
| `other` | Unclassified | No rule matched. Company news and engineering posts usually end up here |

Rules are checked from top to bottom and **the first match wins**. Within a rule, every condition
that is present must hold; within a list, one match is enough; `unless_title` blocks the rule.

| Field | Matched against |
|---|---|
| `companies` | the company slug |
| `title`, `unless_title` | the title |
| `description` | the first 400 characters of the description |
| `feed_categories` | the feed's own tags (exact, ignoring case) |

`{model}` in a pattern stands for any name in `model_names`. **When a company uses a new naming
style, add it there**, otherwise its releases stay unclassified.

## Categories

Every category rule that matches is assigned. `title` looks at the title only, `text` at the title
and the first 400 characters of the description. An announcement without a match has no categories
of its own, and the API then shows those of its company.

## When rules are applied

- New announcements, and ones whose text changed, are classified in the same transaction that
  stores them.
- When the worker starts, all stored announcements are classified again, so a rule change takes
  effect after `docker compose restart worker`.
- To do it by hand, or to preview a change without saving it:

```bash
docker compose run --rm worker python -m worker.cli classify --dry-run
docker compose run --rm worker python -m worker.cli classify
```

Prefer missing a match over making a wrong one, and add a real title to
`worker/tests/test_classification.py` for every rule you change.
