"""Keep models, model_versions and announcement_models in line with config/models.yaml.

These tables are derived data: they are recomputed per company from the stored announcements, so
the result does not depend on the order in which announcements arrived. Announcements themselves
are never changed.
"""

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.detect.catalog import Found, ModelCatalog, title_date


@dataclass
class DetectResult:
    versions: int = 0
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    links: int = 0


@dataclass
class _Version:
    found: Found
    announcement_id: int
    announced_at: dt.datetime | None
    precision: str | None


def _announced(row: Any) -> tuple[dt.datetime | None, str | None]:
    stated, date = title_date(row.title)
    if not stated:
        return row.published_at, row.published_precision
    if date is None:
        return None, None
    return dt.datetime.combine(date, dt.time.min, tzinfo=dt.UTC), "day"


_LAST = dt.datetime.max.replace(tzinfo=dt.UTC)


async def detect_models(
    conn: AsyncConnection, catalog: ModelCatalog, company_ids: list[int] | None = None
) -> DetectResult:
    """Recompute the models of the given companies (all when None) in the caller's transaction."""
    result = DetectResult()
    companies = (
        await conn.execute(
            text(
                "SELECT id, slug FROM companies "
                "WHERE CAST(:ids AS bigint[]) IS NULL OR id = ANY(CAST(:ids AS bigint[])) "
                "ORDER BY id"
            ),
            {"ids": company_ids},
        )
    ).all()
    for company in companies:
        await _detect_company(conn, catalog, company.id, company.slug, result)
    return result


async def _detect_company(
    conn: AsyncConnection, catalog: ModelCatalog, company_id: int, slug: str, result: DetectResult
) -> None:
    rows = (
        await conn.execute(
            text(
                "SELECT id, title, description, kind, published_at, published_precision "
                "FROM announcements WHERE company_id = :c ORDER BY id"
            ),
            {"c": company_id},
        )
    ).all()

    versions: dict[str, _Version] = {}
    mentions: dict[int, dict[str, Found]] = {}
    for row in rows:
        at, precision = _announced(row)
        released = catalog.released(
            slug, row.title, row.description, is_release=row.kind == "model_release"
        )
        mentions[row.id] = catalog.mentioned(slug, row.title, row.description) | released
        for key, found in released.items():
            best = versions.get(key)
            if best is None or (at or _LAST) < (best.announced_at or _LAST):
                versions[key] = _Version(found, row.id, at, precision)

    family_names = catalog.family_names(slug)
    used = {v.found.family for v in versions.values()}
    model_ids: dict[str, int] = {}
    for family in sorted(used):
        model_ids[family] = (
            await conn.execute(
                text(
                    "INSERT INTO models (company_id, slug, family_name) VALUES (:c, :s, :n) "
                    "ON CONFLICT (company_id, slug) DO UPDATE SET family_name = :n RETURNING id"
                ),
                {"c": company_id, "s": family, "n": family_names[family]},
            )
        ).scalar_one()

    existing = {
        (r.model_id, r.display_name): r.id
        for r in await conn.execute(
            text(
                "SELECT v.id, v.model_id, v.display_name FROM model_versions v "
                "JOIN models m ON m.id = v.model_id WHERE m.company_id = :c"
            ),
            {"c": company_id},
        )
    }
    version_ids: dict[str, int] = {}
    for key, version in versions.items():
        identity = (model_ids[version.found.family], version.found.name)
        version_ids[key] = (
            await conn.execute(
                text(
                    "INSERT INTO model_versions (model_id, display_name, first_announced_at, "
                    "first_announced_precision, first_announcement_id) "
                    "VALUES (:m, :n, :at, :p, :a) "
                    "ON CONFLICT (model_id, display_name) DO UPDATE SET first_announced_at = :at, "
                    "first_announced_precision = :p, first_announcement_id = :a RETURNING id"
                ),
                {
                    "m": identity[0],
                    "n": identity[1],
                    "at": version.announced_at,
                    "p": version.precision,
                    "a": version.announcement_id,
                },
            )
        ).scalar_one()
        if existing.pop(identity, None) is None:
            result.added.append(version.found.name)

    # Versions and families that the current rules or texts no longer support.
    if existing:
        await conn.execute(
            text("DELETE FROM model_versions WHERE id = ANY(:ids)"),
            {"ids": list(existing.values())},
        )
        result.removed += [name for _, name in existing]
    await conn.execute(
        text(
            "DELETE FROM models m WHERE m.company_id = :c AND NOT EXISTS "
            "(SELECT 1 FROM model_versions v WHERE v.model_id = m.id)"
        ),
        {"c": company_id},
    )

    ids = list(version_ids.values())
    await conn.execute(
        text("DELETE FROM announcement_models WHERE model_version_id = ANY(:ids)"), {"ids": ids}
    )
    links = [
        {"a": announcement_id, "v": version_ids[key], "t": found.matched_text}
        for announcement_id, found_here in mentions.items()
        for key, found in found_here.items()
        if key in version_ids
    ]
    if links:
        await conn.execute(
            text(
                "INSERT INTO announcement_models (announcement_id, model_version_id, matched_text) "
                "VALUES (:a, :v, :t)"
            ),
            links,
        )
    # A version has the categories of the announcement that released it.
    await conn.execute(
        text("DELETE FROM model_version_categories WHERE model_version_id = ANY(:ids)"),
        {"ids": ids},
    )
    await conn.execute(
        text(
            "INSERT INTO model_version_categories (model_version_id, category_id) "
            "SELECT v.id, ac.category_id FROM model_versions v JOIN announcement_categories ac "
            "ON ac.announcement_id = v.first_announcement_id WHERE v.id = ANY(:ids)"
        ),
        {"ids": ids},
    )
    result.versions += len(ids)
    result.links += len(links)
