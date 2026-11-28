import logging
from collections import Counter
from datetime import timedelta
from http import HTTPStatus

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from app import release_approval, release_approval_search
from app.models import ReleaseApprovalCandidate, ReleaseApprovalItem, UserMessage
from users.models import User

logger = logging.getLogger(__name__)


class ExpiredRadarrReleaseError(release_approval.ReleaseApprovalError):
    """Indicate that a legacy candidate must be replaced with a fresh result."""


@shared_task(name="Cleanup user messages")
def cleanup_user_messages():
    """Delete shown user messages older than the configured retention window."""
    cutoff = timezone.now() - timedelta(days=settings.USER_MESSAGE_RETENTION_DAYS)
    deleted_count, _ = UserMessage.objects.filter(
        shown_at__isnull=False,
        shown_at__lt=cutoff,
    ).delete()

    logger.info("Deleted %s old shown user messages.", deleted_count)

    return deleted_count


@shared_task(name="Sync release approval")
def sync_release_approval():
    """Sync Seerr requests and a bounded number of release candidate sets."""
    if not release_approval.is_configured():
        logger.info("Release approval sync skipped: not configured.")
        return {"items": 0, "candidates": 0}

    items = sync_release_approval_items()
    candidates = sync_release_approval_candidates()
    logger.info(
        "Release approval sync completed: %s items, %s candidate sets.",
        items,
        candidates,
    )
    return {"items": items, "candidates": candidates}


@shared_task(name="Grab release approval candidate")
def grab_release_approval_candidate(candidate_id, user_id=None):
    """Send the approved release to its download path outside the request."""
    candidate = ReleaseApprovalCandidate.objects.select_related("item").get(
        id=candidate_id,
    )

    try:
        grab_release_approval_candidate_payload(candidate)
    except Exception as error:
        source = (candidate.release_data or {}).get("source")
        if (
            source not in {
                release_approval_search.MOVIE_SOURCE,
                release_approval_search.TV_FALLBACK_SOURCE,
            }
            and not isinstance(error, ExpiredRadarrReleaseError)
            and release_approval_candidate_was_grabbed(candidate)
        ):
            mark_release_approval_candidate_approved(candidate, user_id)
            return {"candidate": candidate.id, "status": "approved"}

        logger.exception(
            "Release approval grab failed for candidate %s",
            candidate.id,
        )
        candidate.status = ReleaseApprovalCandidate.Status.FAILED
        candidate.grab_error = str(error)[:4000]
        candidate.save(update_fields=["status", "grab_error", "synced_at"])
        return {"candidate": candidate.id, "status": "failed", "error": str(error)}

    mark_release_approval_candidate_approved(candidate, user_id)
    return {"candidate": candidate.id, "status": "approved"}


def mark_release_approval_candidate_approved(candidate, user_id=None):
    """Mark a candidate as successfully sent to its Arr app."""
    candidate.status = ReleaseApprovalCandidate.Status.APPROVED
    candidate.approved_by = User.objects.filter(id=user_id).first() if user_id else None
    candidate.approved_at = timezone.now()
    candidate.grab_error = ""
    candidate.save(
        update_fields=[
            "status",
            "approved_by",
            "approved_at",
            "grab_error",
            "synced_at",
        ],
    )


def release_approval_candidate_was_grabbed(candidate):
    """Return whether the relevant Arr app already queued/grabbed the candidate."""
    item = candidate.item
    if not item.radarr_movie_id:
        return False

    if item.media_type == ReleaseApprovalItem.MediaType.TV:
        queue = release_approval.sonarr_request(
            "GET",
            "queue",
            params={"seriesId": item.radarr_movie_id},
        )
        records = queue.get("records", []) if isinstance(queue, dict) else queue
        if any(record.get("seriesId") == item.radarr_movie_id for record in records):
            return True

        history = release_approval.sonarr_request(
            "GET",
            "history/series",
            params={
                "seriesId": item.radarr_movie_id,
                "page": 1,
                "pageSize": 20,
                "sortKey": "date",
                "sortDirection": "descending",
            },
        )
        records = history.get("records", []) if isinstance(history, dict) else history
        return any(
            record.get("eventType") == "grabbed"
            and record.get("seriesId") == item.radarr_movie_id
            for record in records
        )

    queue = release_approval.radarr_request(
        "GET",
        "queue/details",
        params={"movieId": item.radarr_movie_id},
    )
    records = queue.get("records", []) if isinstance(queue, dict) else queue
    if any(record.get("movieId") == item.radarr_movie_id for record in records):
        return True

    history = release_approval.radarr_request(
        "GET",
        "history/movie",
        params={
            "movieId": item.radarr_movie_id,
            "page": 1,
            "pageSize": 20,
            "sortKey": "date",
            "sortDirection": "descending",
        },
    )
    return any(
        record.get("eventType") == "grabbed"
        and record.get("movieId") == item.radarr_movie_id
        for record in history.get("records", [])
    )


def grab_release_approval_candidate_payload(candidate):
    """Grab a release, refreshing the Arr release cache when needed."""
    source = (candidate.release_data or {}).get("source")
    if source in {
        release_approval_search.MOVIE_SOURCE,
        release_approval_search.TV_FALLBACK_SOURCE,
    }:
        return grab_release_approval_candidate_release(candidate)

    try:
        return grab_release_approval_candidate_release(candidate)
    except release_approval.ReleaseApprovalError as error:
        if "find requested release in cache" not in str(error).lower():
            raise
        if (
            candidate.item.media_type == ReleaseApprovalItem.MediaType.MOVIE
            and settings.RELEASE_APPROVAL_MOVIE_SEARCH == "prowlarr"
        ):
            msg = "Radarr cache expired. Refresh the movie candidates and retry."
            raise ExpiredRadarrReleaseError(msg) from None

    fresh_release = find_fresh_release_for_candidate(candidate)
    if fresh_release is None:
        app_name = (
            "Sonarr"
            if candidate.item.media_type == ReleaseApprovalItem.MediaType.TV
            else "Radarr"
        )
        msg = (
            f"{app_name} release cache expired and the release was not found "
            "after a fresh search."
        )
        raise release_approval.ReleaseApprovalError(msg)

    update_release_approval_candidate_payload(candidate, fresh_release)
    return grab_release_approval_candidate_release(candidate)


def grab_release_approval_candidate_release(candidate):
    """Grab a candidate via its original search source's download path."""
    source = (candidate.release_data or {}).get("source")
    if candidate.item.media_type == ReleaseApprovalItem.MediaType.TV:
        if source == release_approval_search.TV_FALLBACK_SOURCE:
            download_urls = release_approval.prowlarr_release_download_urls(
                candidate.release_data,
            )
            if not download_urls:
                msg = "Prowlarr candidate has no download URL."
                raise release_approval.ReleaseApprovalError(msg)

            last_error = None
            for download_url in download_urls:
                try:
                    return release_approval.qbit_add_torrent_url(
                        download_url,
                        settings.QBIT_SONARR_CATEGORY,
                    )
                except release_approval.ReleaseApprovalError as error:
                    last_error = error

            raise last_error
        return release_approval.grab_sonarr_release(candidate.release_data)
    if source == release_approval_search.MOVIE_SOURCE:
        return release_approval.grab_prowlarr_movie_release(candidate.release_data)
    return release_approval.grab_release(candidate.release_data)


def find_fresh_release_for_candidate(candidate):
    """Find a current Arr release matching a stored approval candidate."""
    item = candidate.item
    if not item.radarr_movie_id:
        return None

    releases = release_approval_candidate_releases(candidate)
    candidate_values = release_match_values(candidate.release_data)
    for release in releases:
        if candidate_values & release_match_values(release):
            return release
    return None


def release_approval_candidate_releases(candidate):
    """Fetch live releases for a stored approval item."""
    item = candidate.item
    if item.media_type == ReleaseApprovalItem.MediaType.TV:
        if (candidate.release_data or {}).get("source") == "prowlarr_generic":
            return []
        releases = []
        season_numbers = release_approval_search_seasons(item, item.movie_data)
        if season_numbers:
            for season_number in season_numbers:
                releases.extend(
                    release_approval.sonarr_releases(
                        item.radarr_movie_id,
                        season_number,
                    ),
                )
            return releases
        return release_approval.sonarr_releases(item.radarr_movie_id)
    return release_approval.radarr_releases(item.radarr_movie_id)


def release_match_values(release):
    """Return stable release values suitable for matching cached/live releases."""
    release = release or {}
    return {
        str(release.get(key))
        for key in ("guid", "infoUrl", "downloadUrl")
        if release.get(key)
    }


def update_release_approval_candidate_payload(candidate, release):
    """Persist a refreshed Radarr release payload before grabbing it."""
    quality = ((release.get("quality") or {}).get("quality") or {}).get("name") or ""
    candidate.release_data = release
    candidate.identity = release_approval.release_identity(release)
    candidate.title = release.get("title") or candidate.title
    candidate.indexer = release.get("indexer") or candidate.indexer
    candidate.info_url = release.get("infoUrl") or candidate.info_url
    candidate.quality = quality
    candidate.size = int(release.get("size") or 0)
    candidate.seeders = int(release.get("seeders") or 0)
    candidate.save(
        update_fields=[
            "release_data",
            "identity",
            "title",
            "indexer",
            "info_url",
            "quality",
            "size",
            "seeders",
            "synced_at",
        ],
    )


def sync_release_approval_items():
    """Sync Seerr movie and TV requests into Yamtrack."""
    seerr_requests = release_approval.seerr_requests()
    radarr_movies = release_approval.radarr_movies_by_tmdb()
    sonarr_series = release_approval.sonarr_series_by_tmdb()
    synced = 0

    for seerr_request in seerr_requests:
        media = seerr_request.get("media") or {}
        tmdb_id = media.get("tmdbId")
        if not tmdb_id:
            continue

        media_type = media.get("mediaType")
        if media_type == ReleaseApprovalItem.MediaType.MOVIE:
            item_media_type = ReleaseApprovalItem.MediaType.MOVIE
            media_data = radarr_movies.get(int(tmdb_id), {})
            arr_id = media_data.get("id")
            title = (
                media_data.get("title")
                or media.get("title")
                or media.get("originalTitle")
                or f"tmdb:{tmdb_id}"
            )
            year = media_data.get("year")
            has_file = bool(media_data.get("hasFile"))
        elif media_type == ReleaseApprovalItem.MediaType.TV:
            item_media_type = ReleaseApprovalItem.MediaType.TV
            media_data = sonarr_series.get(int(tmdb_id), {})
            arr_id = media_data.get("id")
            title = (
                media_data.get("title")
                or media.get("name")
                or media.get("title")
                or f"tmdb:{tmdb_id}"
            )
            year = media_data.get("year")
            has_file = media.get("status") == 5
        else:
            continue

        ReleaseApprovalItem.objects.update_or_create(
            seerr_request_id=seerr_request["id"],
            defaults={
                "media_type": item_media_type,
                "tmdb_id": int(tmdb_id),
                "title": title,
                "year": year,
                "seerr_status": release_approval.request_status_label(seerr_request),
                "radarr_movie_id": arr_id,
                "has_file": has_file,
                "request_data": seerr_request,
                "movie_data": media_data,
            },
        )
        synced += 1

    return synced


def sync_release_approval_candidates():
    """Refresh candidates for a bounded set of relevant requests."""
    items = ReleaseApprovalItem.objects.filter(
        radarr_movie_id__isnull=False,
    ).filter(Q(has_file=False) | Q(media_type=ReleaseApprovalItem.MediaType.TV))
    eligible = release_approval_search_due(timezone.now())
    ordering = (
        (F("candidates_searched_at").asc(nulls_first=True), "candidate_count")
        if eligible
        else ("candidate_count", "synced_at")
    )
    items = items.filter(eligible).annotate(candidate_count=Count("candidates"))
    limit = settings.RELEASE_APPROVAL_SYNC_CANDIDATES_LIMIT
    items = items.order_by(*ordering, "pk")[:limit]
    synced = 0

    for item in items:
        try:
            media = release_approval_item_media(item)
        except release_approval.ReleaseApprovalError as error:
            if (
                error.status_code == HTTPStatus.NOT_FOUND
                or "404 client error" in str(error).lower()
            ):
                logger.warning(
                    "Clearing missing Arr id for release approval %s tmdb:%s arr:%s.",
                    item.media_type,
                    item.tmdb_id,
                    item.radarr_movie_id,
                )
                item.radarr_movie_id = None
                item.save(update_fields=["radarr_movie_id", "synced_at"])
                continue
            logger.warning(
                "Release approval media lookup failed for %s tmdb:%s arr:%s: %s",
                item.media_type,
                item.tmdb_id,
                item.radarr_movie_id,
                error,
            )
            continue

        item.movie_data = media
        item.has_file = release_approval_item_has_file(item, media)
        item.save(update_fields=["movie_data", "has_file", "synced_at"])
        try:
            if sync_release_approval_item_candidates(item, media, background=True):
                synced += 1
        except release_approval.ReleaseApprovalError:
            logger.exception(
                "Candidate sync failed for release approval %s tmdb:%s arr:%s",
                item.media_type,
                item.tmdb_id,
                item.radarr_movie_id,
            )

    return synced


def release_approval_search_due(now):
    """Return the filter for background searches outside the backoff window."""
    hours = settings.RELEASE_APPROVAL_CANDIDATE_RESEARCH_HOURS
    if not hours:
        return Q()
    cutoff = now - timedelta(hours=hours)
    return Q(candidates_searched_at__isnull=True) | Q(candidates_searched_at__lt=cutoff)


def release_approval_item_media(item):
    """Fetch current Arr media payload for an approval item."""
    if item.media_type == ReleaseApprovalItem.MediaType.TV:
        return release_approval.sonarr_series(item.radarr_movie_id)
    return release_approval.radarr_movie(item.radarr_movie_id)


def release_approval_item_has_file(item, media):
    """Return whether the item already has downloaded media."""
    if item.media_type == ReleaseApprovalItem.MediaType.TV:
        return bool((media.get("statistics") or {}).get("episodeFileCount"))
    return bool(media.get("hasFile"))


def release_approval_requested_seasons(item):
    """Return requested season numbers from a Seerr TV request."""
    seasons = (item.request_data or {}).get("seasons") or []
    return [
        season.get("seasonNumber")
        for season in seasons
        if season.get("seasonNumber") is not None
    ]


def release_approval_search_seasons(item, media):
    """Return requested TV seasons that still need files and should be searched."""
    if item.media_type != ReleaseApprovalItem.MediaType.TV:
        return []

    requested = {
        season
        for season in release_approval_requested_seasons(item)
        if season and season > 0
    }
    if not requested:
        return []

    seasons_by_number = {
        season.get("seasonNumber"): season
        for season in (media or {}).get("seasons", [])
    }
    missing = []
    for season_number in sorted(requested):
        stats = (seasons_by_number.get(season_number) or {}).get("statistics") or {}
        episode_count = int(stats.get("episodeCount") or 0)
        file_count = int(stats.get("episodeFileCount") or 0)
        if episode_count <= 0 or file_count < episode_count:
            missing.append(season_number)
    return missing


def sync_release_approval_item_candidates(item, media, *, background=False):
    """Search and synchronize candidates, recording the attempt before any requests."""
    searched_at = timezone.now()
    items = ReleaseApprovalItem.objects.filter(pk=item.pk)
    if background:
        items = items.filter(release_approval_search_due(searched_at))
    if not items.update(candidates_searched_at=searched_at):
        return False
    item.candidates_searched_at = searched_at

    prowlarr_movie = (
        item.media_type == ReleaseApprovalItem.MediaType.MOVIE
        and settings.RELEASE_APPROVAL_MOVIE_SEARCH == "prowlarr"
    )
    localized_title = ""
    if prowlarr_movie:
        localized_title = release_approval_search.localized_movie_title(item.tmdb_id)
    releases, complete = release_approval_item_releases(item, media, localized_title)
    scoring_media = media
    if localized_title:
        scoring_media = {
            **media,
            "alternateTitles": [
                *(media.get("alternateTitles") or []),
                {"title": localized_title},
            ],
        }
    scored = release_approval.score_releases(scoring_media, releases)
    if item.media_type == ReleaseApprovalItem.MediaType.MOVIE:
        counts = Counter(
            entry["release"].get("indexer") or ""
            for entry in scored
            if entry["score"].score >= release_approval.REVIEW_SCORE_THRESHOLD
        )
        logger.info(
            "Movie candidate scores >=40 for tmdb:%s via %s: %s",
            item.tmdb_id,
            settings.RELEASE_APPROVAL_MOVIE_SEARCH,
            dict(counts),
        )

    with transaction.atomic():
        locked_items = ReleaseApprovalItem.objects.select_for_update()
        current = locked_items.filter(pk=item.pk).first()
        if current is not None and current.candidates_searched_at == searched_at:
            save_release_approval_candidates(
                current,
                scoring_media,
                scored,
                complete=complete,
            )
    return True


def save_release_approval_candidates(item, media, scored, *, complete):
    """Save results and prune stale pending candidates when safe."""
    seen = set()
    has_prowlarr_movie = False
    locked_candidates = item.candidates.select_for_update()
    for entry in scored:
        release = entry["release"]
        score = entry["score"]
        identity = entry["identity"]
        prowlarr_movie = release.get("source") == release_approval_search.MOVIE_SOURCE
        if prowlarr_movie:
            identity = release_approval_search.movie_candidate_identity(release)
            has_prowlarr_movie = True

        candidate = locked_candidates.filter(identity=identity).first()
        if candidate is None and prowlarr_movie:
            candidate = release_approval_incomplete_mirror(locked_candidates, release)
        if candidate is None:
            candidate = ReleaseApprovalCandidate(item=item)
        if candidate.status not in {
            ReleaseApprovalCandidate.Status.GRABBING,
            ReleaseApprovalCandidate.Status.APPROVED,
        }:
            candidate.identity = identity
            candidate.title = release_approval.release_display_title(media, release)
            candidate.indexer = release.get("indexer") or ""
            candidate.info_url = release.get("infoUrl") or ""
            quality = (release.get("quality") or {}).get("quality") or {}
            candidate.quality = quality.get("name") or ""
            candidate.size = int(release.get("size") or 0)
            candidate.seeders = int(release.get("seeders") or 0)
            candidate.score = score.score
            candidate.verdict = score.verdict
            candidate.score_reasons = score.reasons
            candidate.score_warnings = score.warnings
            candidate.release_data = release
            candidate.save()
        seen.add(candidate.identity)

    pending = item.candidates.filter(status=ReleaseApprovalCandidate.Status.PENDING)
    stale = pending.exclude(identity__in=seen)
    if complete:
        stale.delete()
    elif has_prowlarr_movie:
        stale.filter(
            Q(release_data__source__isnull=True)
            | ~Q(release_data__source=release_approval_search.MOVIE_SOURCE),
        ).delete()


def release_approval_incomplete_mirror(candidates, release):
    """Reuse the same GUID and indexer when one result omits its size or title."""
    if not release.get("guid"):
        return None
    matching = candidates.filter(
        release_data__source=release_approval_search.MOVIE_SOURCE,
        release_data__guid=release["guid"],
        indexer=release["indexer"],
    )
    if release_approval_search.movie_release_key(release):
        identity = release_approval.release_identity(release)
        matching = matching.filter(identity=identity)
    return matching.first()


def release_approval_item_releases(item, media, localized_title=""):
    """Fetch candidates and indicate whether missing results can be pruned."""
    if item.media_type == ReleaseApprovalItem.MediaType.MOVIE:
        if settings.RELEASE_APPROVAL_MOVIE_SEARCH == "prowlarr":
            return release_approval_search.search_movie_releases(media, localized_title)
        return release_approval.radarr_releases(media["id"]), True

    releases = []
    complete = True
    season_numbers = release_approval_search_seasons(item, media)
    if not season_numbers:
        return releases, complete

    for season_number in season_numbers:
        try:
            releases.extend(
                release_approval.sonarr_releases(
                    media["id"],
                    season_number,
                    timeout=20,
                ),
            )
        except release_approval.ReleaseApprovalError as error:
            complete = False
            logger.warning(
                "Sonarr search failed for tmdb:%s season:%s: %s",
                item.tmdb_id,
                season_number,
                error,
            )
    if releases:
        return releases, complete
    fallback_releases, fallback_complete = release_approval_prowlarr_fallback_releases(
        item,
        media,
    )
    return fallback_releases, complete and fallback_complete


def release_approval_prowlarr_fallback_releases(item, media):
    """Fetch generic Prowlarr TV candidates if the Sonarr season search is empty."""
    queries = release_approval_search.build_title_queries(
        title=media.get("title"),
        original_title=media.get("originalTitle"),
        localized_title=item.title,
        year=None,
        max_queries=settings.RELEASE_APPROVAL_MAX_QUERIES,
    )
    releases = []
    complete = True
    for query in queries:
        try:
            results = release_approval.prowlarr_search(query)
        except release_approval.ReleaseApprovalError as error:
            complete = False
            logger.warning(
                "Prowlarr TV fallback failed for tmdb:%s: %s",
                item.tmdb_id,
                error,
            )
            continue
        releases.extend(
            release_approval_search.normalize_prowlarr_release(
                result,
                source=release_approval_search.TV_FALLBACK_SOURCE,
            )
            for result in results
        )
    return release_approval_search.dedupe_releases(releases), complete
