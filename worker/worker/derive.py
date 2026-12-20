"""Everything derived from announcement texts: kind, categories and models, in that order."""

from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.classify.apply import ClassifyResult, classify_announcements
from worker.classify.rules import ClassificationRules
from worker.detect.apply import DetectResult, detect_models
from worker.detect.catalog import ModelCatalog


@dataclass(frozen=True)
class DerivationRules:
    classification: ClassificationRules = field(default_factory=ClassificationRules)
    models: ModelCatalog = field(default_factory=ModelCatalog)


async def derive(
    conn: AsyncConnection, rules: DerivationRules, *, announcement_ids: list[int] | None = None
) -> tuple[ClassifyResult, DetectResult]:
    """Recompute derived data for the given announcements, or for all when None.

    Models are always recomputed for whole companies, because the first announcement of a model
    depends on all of them.
    """
    classified = await classify_announcements(conn, rules.classification, announcement_ids)
    if announcement_ids is None:
        return classified, await detect_models(conn, rules.models)
    if not announcement_ids:
        return classified, DetectResult()
    company_ids = (
        await conn.execute(
            text("SELECT DISTINCT company_id FROM announcements WHERE id = ANY(:ids)"),
            {"ids": announcement_ids},
        )
    ).scalars()
    return classified, await detect_models(conn, rules.models, list(company_ids))
