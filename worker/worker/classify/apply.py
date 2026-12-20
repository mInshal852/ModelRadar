"""Write classification results to the database.

Only `announcements.kind` and `announcement_categories` are written. Both are derived data that
can be recomputed from the rules at any time; titles, descriptions, dates and URLs are never
touched, and no announcement is ever deleted.
"""

import json
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.classify.rules import UNCLASSIFIED, ClassificationRules


@dataclass
class ClassifyResult:
    checked: int = 0
    changed: int = 0
    kinds: dict[str, int] = field(default_factory=dict)
    with_categories: int = 0
    unknown_categories: set[str] = field(default_factory=set)  # in the rules, not in the database

    @property
    def unclassified(self) -> int:
        return self.kinds.get(UNCLASSIFIED, 0)


async def classify_announcements(
    conn: AsyncConnection, rules: ClassificationRules, ids: list[int] | None = None
) -> ClassifyResult:
    """Classify the given announcements (all when `ids` is None) in the caller's transaction."""
    result = ClassifyResult()
    if ids is not None and not ids:
        return result

    category_ids: dict[str, int] = {
        r.slug: r.id for r in await conn.execute(text("SELECT id, slug FROM categories"))
    }
    rows = (
        await conn.execute(
            text(
                "SELECT a.id, c.slug AS company, a.title, a.description, a.kind, a.metadata, "
                "a.original_url, "
                "ARRAY(SELECT ac.category_id FROM announcement_categories ac "
                "WHERE ac.announcement_id = a.id) AS category_ids "
                "FROM announcements a JOIN companies c ON c.id = a.company_id "
                "WHERE CAST(:ids AS bigint[]) IS NULL OR a.id = ANY(CAST(:ids AS bigint[])) "
                "ORDER BY a.id"
            ),
            {"ids": ids},
        )
    ).all()

    for row in rows:
        metadata = json.loads(row.metadata) if isinstance(row.metadata, str) else row.metadata
        found = rules.classify(
            company=row.company,
            title=row.title,
            description=row.description,
            url=row.original_url,
            feed_categories=(metadata or {}).get("feed_categories", []),
        )
        wanted = {category_ids[s] for s in found.categories if s in category_ids}
        result.unknown_categories |= {s for s in found.categories if s not in category_ids}
        current = set(row.category_ids)

        result.checked += 1
        result.kinds[found.kind] = result.kinds.get(found.kind, 0) + 1
        result.with_categories += bool(wanted)
        if found.kind == row.kind and wanted == current:
            continue
        result.changed += 1
        if found.kind != row.kind:
            await conn.execute(
                text("UPDATE announcements SET kind = :kind WHERE id = :id"),
                {"kind": found.kind, "id": row.id},
            )
        if current - wanted:
            await conn.execute(
                text(
                    "DELETE FROM announcement_categories "
                    "WHERE announcement_id = :id AND category_id = ANY(:gone)"
                ),
                {"id": row.id, "gone": sorted(current - wanted)},
            )
        if wanted - current:
            await conn.execute(
                text(
                    "INSERT INTO announcement_categories (announcement_id, category_id) "
                    "VALUES (:id, :category) ON CONFLICT DO NOTHING"
                ),
                [{"id": row.id, "category": c} for c in sorted(wanted - current)],
            )
    return result
