# Model detection

The Models page lists the AI models that companies released, found by the patterns in
`config/models.yaml`. No AI is used and no model is ever typed in by hand: every entry comes from
the text of a collected announcement and links to it.

Code: `worker/worker/detect/` (`catalog.py` matches names, `apply.py` writes the result).

## When a model is listed

A model appears only when the company's **own** announcement releases it:

- the announcement's kind is `model_release` (see [CLASSIFICATION.md](CLASSIFICATION.md)) and the
  name is in its title, or, when the title names no model (dated release notes), in the first
  sentence of its description. Text after a comparison is ignored, so "Claude Opus 5, an
  improvement over Claude Opus 4.8" releases only Claude Opus 5; or
- the text matches one of the family's `announced` patterns.

A model that is only mentioned, for example in a retirement notice, is not added. Once a model is
listed, every announcement of that company naming it is linked to it.

## Dates

The date is that of the **earliest release announcement collected**. Feeds often hold only recent
posts, so for older models it can be later than the real release. When a title is itself a date
("December 9, 2026"), that date is used instead of the feed's, because some changelog feeds give
all their old entries one wrong date. A title naming only a month gives no date.

Models found on Hugging Face show the date their repository was created, labelled as such.

## Adding a family

Add it under the company in `config/models.yaml` (fields are explained at the top of the file),
preview the effect, and add a real title to `worker/tests/test_models.py`:

```bash
docker compose run --rm worker python -m worker.cli classify --dry-run
```

Changes take effect when the worker restarts, or with the same command without `--dry-run`.
Models the rules no longer support are removed; announcements are never changed.
