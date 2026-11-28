"""Build release approval searches and normalize Prowlarr results."""

from __future__ import annotations

import logging
import re
from typing import Any

from django.conf import settings

from app import release_approval
from app.release_approval import clean_title, release_identity

logger = logging.getLogger(__name__)

MOVIE_SOURCE = "prowlarr_movie"
TV_FALLBACK_SOURCE = "prowlarr_generic"


def build_title_queries(
    *,
    title: str | None,
    original_title: str | None,
    localized_title: str | None,
    year: int | None,
    max_queries: int,
) -> list[str]:
    """Return distinct title queries in priority order up to the configured limit."""
    queries = {}
    for value in (title, original_title, localized_title):
        name = (value or "").strip()
        if name:
            query = f"{name} {year}" if year else name
            queries.setdefault(clean_title(name) or name.casefold(), query)
    return list(queries.values())[:max_queries]


def parse_quality_name(title: str) -> str:
    """Return the resolution stated in the release title, if any."""
    for name, pattern in (
        ("2160p", r"\b(?:2160p|4k|uhd)\b"),
        ("1080p", r"\b1080p\b"),
        ("720p", r"\b720p\b"),
    ):
        if re.search(pattern, title.replace("_", " "), re.IGNORECASE):
            return name
    return ""


def infer_languages(title: str) -> list[dict[str, str]]:
    """Infer the Russian language tag from Cyrillic text in a release title."""
    return [{"name": "Russian"}] if re.search(r"[\u0400-\u052f]", title) else []


def normalize_prowlarr_release(raw: dict[str, Any], *, source: str) -> dict[str, Any]:
    """Return a copy of a Prowlarr release in the candidate format."""
    title = raw.get("title") or ""
    info_url = raw.get("infoUrl") or raw.get("commentUrl") or ""
    if not info_url.lower().startswith(("http://", "https://")):
        info_url = ""
    imdb_id = raw.get("imdbId")
    if isinstance(imdb_id, int):
        imdb_id = f"tt{imdb_id:07d}" if imdb_id > 0 else ""
    inferred_languages = infer_languages(title)
    languages = raw.get("languages") or inferred_languages
    if source == MOVIE_SOURCE and inferred_languages:
        languages = inferred_languages
    return {
        **raw,
        "title": title,
        "indexer": raw.get("indexer") or "",
        "infoUrl": info_url,
        "imdbId": imdb_id or "",
        "guid": raw.get("guid") or "",
        "downloadUrl": raw.get("downloadUrl"),
        "magnetUrl": raw.get("magnetUrl"),
        "size": int(raw.get("size") or 0),
        "seeders": int(raw.get("seeders") or 0),
        "publishDate": raw.get("publishDate"),
        "quality": {"quality": {"name": parse_quality_name(title)}},
        "languages": languages,
        "rejected": False,
        "rejections": [],
        "source": source,
        "categories": raw.get("categories") or [],
    }


def movie_release_key(release: dict[str, Any]) -> tuple[str, int] | None:
    """Return the mirror key when both title and size are known."""
    title = clean_title(release.get("title"))
    size = int(release.get("size") or 0)
    return (title, size) if title and size > 0 else None


def movie_candidate_identity(release: dict[str, Any]) -> str:
    """Return a movie candidate identity that survives a change of mirror."""
    if key := movie_release_key(release):
        title, size = key
        return f"{MOVIE_SOURCE}:{size}:{title}"
    return release_identity(release)


def dedupe_releases(releases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate releases, keeping the most seeded mirror."""
    by_identity = {}
    for release in releases:
        identity = release_identity(release)
        existing = by_identity.get(identity)
        if existing is None or (
            int(release.get("seeders") or 0),
            int(release.get("size") or 0),
        ) > (int(existing.get("seeders") or 0), int(existing.get("size") or 0)):
            by_identity[identity] = release

    by_mirror = {}
    for identity, release in by_identity.items():
        key = movie_release_key(release) or identity
        existing = by_mirror.get(key)
        if existing is None or int(release.get("seeders") or 0) > int(
            existing.get("seeders") or 0,
        ):
            by_mirror[key] = release
    return list(by_mirror.values())


def localized_movie_title(tmdb_id: int) -> str:
    """Return the cached TMDB title in the configured language when available."""
    from app.providers import tmdb  # noqa: PLC0415

    try:
        title = tmdb.movie(tmdb_id, retry_rate_limit=False)["title"]
    except Exception as error:  # noqa: BLE001
        logger.warning(
            "TMDB title unavailable for tmdb:%s (%s)",
            tmdb_id,
            type(error).__name__,
        )
        return ""
    if not title:
        logger.warning("TMDB title unavailable for tmdb:%s (empty title)", tmdb_id)
        return ""
    return title


def search_movie_releases(
    media: dict[str, Any],
    localized_title: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Return merged torrent results, whose completeness Prowlarr cannot guarantee."""
    queries = build_title_queries(
        title=media.get("title"),
        original_title=media.get("originalTitle"),
        localized_title=localized_title,
        year=media.get("year"),
        max_queries=settings.RELEASE_APPROVAL_MAX_QUERIES,
    )
    releases = []
    successful = 0
    last_error = None
    for query in queries:
        try:
            results = release_approval.prowlarr_search(
                query,
                categories=settings.RELEASE_APPROVAL_MOVIE_CATEGORIES,
            )
        except release_approval.ReleaseApprovalError as error:
            last_error = error
            logger.warning(
                "Prowlarr movie search failed for tmdb:%s: %s",
                media.get("tmdbId"),
                error,
            )
            continue
        successful += 1
        releases.extend(
            normalize_prowlarr_release(result, source=MOVIE_SOURCE)
            for result in results
            if result.get("protocol") in {None, "torrent"}
        )

    deduped = dedupe_releases(releases)
    logger.info(
        "Prowlarr movie tmdb:%s: %s queries (%s successful), %s/%s unique releases",
        media.get("tmdbId"),
        len(queries),
        successful,
        len(deduped),
        len(releases),
    )
    if not successful and last_error is not None:
        raise last_error
    return deduped, False
