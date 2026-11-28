"""Release approval helpers for Seerr/Radarr/Sonarr requests."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from html import unescape
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlsplit

import requests
from django.conf import settings

REVIEW_SCORE_THRESHOLD = 40
RELEASE_RESOLUTION = r"(?:2160p|1080p|720p|480p|4k|uhd)"
PROWLARR_RELEASE_SUFFIX = re.compile(
    r"^[)\]]?\s*(?:(?:bdrip|brrip|bluray|web[- .]?dl|webrip)(?:-hevc)?\s+)?"
    rf"{RELEASE_RESOLUTION}(?:-[\w.-]+|\s+от\s+[\w.-]+(?:\s+[\w.-]+){{0,2}})?"
    r"(?:\s*\|\s*(?:[DPA][12]?|3D-Video)(?:\s*,\s*[DPA][12]?)*)?\s*$",
    re.IGNORECASE,
)


class ReleaseApprovalError(Exception):
    """Raised when an upstream release approval API call fails."""

    def __init__(self, message: str, *, status_code: int | None = None):
        """Store a safe message and the upstream HTTP status when available."""
        super().__init__(message)
        self.status_code = status_code


def clean_title(value: str | None) -> str:
    """Return a normalized title for conservative release matching."""
    value = (value or "").lower().replace("&", " and ")
    value = re.sub(r"[\[\]().,:;!?'\"/\\|_+-]+", " ", value)
    value = re.sub(
        r"\b(2160p|1080p|720p|480p|web[- ]?dl|webrip|bdrip|bluray|hdr|dv|"
        r"dolby|vision|hevc|x265|h265|h264|amzn)\b",
        " ",
        value,
    )
    return re.sub(r"\s+", " ", value).strip()


def title_aliases(movie: dict[str, Any]) -> list[str]:
    """Return normalized requested/alternate titles for an Arr media item."""
    titles = [
        movie.get("title"),
        movie.get("originalTitle"),
        *[
            alt.get("title")
            for alt in (movie.get("alternateTitles") or [])
            if alt.get("title")
        ],
    ]
    return [clean_title(value) for value in titles if clean_title(value)]


def strip_mapped_movie_prefix(title: str, movie: dict[str, Any]) -> str:
    """Remove Radarr's mapped movie prefix from a tracker release title.

    Radarr can return a release title as
    "<requested movie> (year) <actual tracker title>" when it has mapped an
    indexer result to a movie search. The tracker did not publish that prefix,
    so we strip it for display and scoring when the remainder looks like a real
    title instead of just quality/source tokens.
    """
    title = title or ""
    normalized_title = clean_title(title)
    aliases = sorted(title_aliases(movie), key=len, reverse=True)
    year = str(movie.get("year") or "")
    quality_tokens = {
        "2160p",
        "1080p",
        "720p",
        "480p",
        "web",
        "webrip",
        "webdl",
        "bdrip",
        "bluray",
        "hdr",
        "dv",
        "uhd",
    }

    for alias in aliases:
        if not normalized_title.startswith(alias):
            continue

        # Work on normalized text to decide whether stripping is appropriate,
        # then strip the human-readable prefix from the original title below.
        remainder = normalized_title[len(alias) :].strip()
        if year and remainder.startswith(year):
            remainder = remainder[len(year) :].strip()
        remainder_words = remainder.split()
        if not remainder_words or remainder_words[0] in quality_tokens:
            continue

        original_pattern = re.compile(
            rf"^\s*{re.escape(movie.get('title') or '')}\s*(?:\({re.escape(year)}\)|{re.escape(year)})?\s*",
            re.I,
        )
        stripped = original_pattern.sub("", title, count=1).strip()
        if stripped and stripped != title:
            return stripped

    return title


def release_display_title(movie: dict[str, Any], release: dict[str, Any]) -> str:
    """Return the title Yamtrack should show and score for a release."""
    title = release.get("title") or ""
    if release.get("source") == "prowlarr_movie":
        return title
    return strip_mapped_movie_prefix(title, movie)


def redact_api_keys(message: str) -> str:
    """Redact API keys in URLs and upstream error bodies."""
    message = re.sub(
        r"(?i)(\bapi[-_]?key(?:=|%3d))[^&\s\"'<>,\\]+",
        r"\1[redacted]",
        message,
    )
    key_settings = (
        "SEERR_API_KEY",
        "RADARR_API_KEY",
        "SONARR_API_KEY",
        "PROWLARR_API_KEY",
    )
    for name in key_settings:
        if key := getattr(settings, name, ""):
            for value in {key, quote(key, safe=""), quote_plus(key, safe="")}:
                message = message.replace(value, "[redacted]")
    return message


def request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    timeout: int = 60,
) -> Any:
    """Perform an HTTP JSON request and normalize errors."""
    try:
        session = requests.Session()
        session.trust_env = False
        response = session.request(
            method,
            url,
            headers=headers,
            params=params,
            json=json,
            timeout=timeout,
        )
        response.raise_for_status()
        return response.json() if response.content else None
    except requests.RequestException as error:
        msg = f"{method} {url} failed: {error}"
        upstream = error.response
        status = upstream.status_code if upstream is not None else None
        if upstream is not None:
            msg += f" {redact_api_keys(upstream.text)[:500]}"
        raise ReleaseApprovalError(redact_api_keys(msg), status_code=status) from None


def is_configured() -> bool:
    """Return whether all required upstream settings are configured."""
    return all(
        [
            settings.SEERR_API_KEY,
            settings.SEERR_URL,
            settings.RADARR_API_KEY,
            settings.RADARR_URL,
            settings.SONARR_API_KEY,
            settings.SONARR_URL,
        ],
    )


def seerr_requests(media_type: str | None = None) -> list[dict[str, Any]]:
    """Fetch recent requests from Seerr."""
    take = settings.RELEASE_APPROVAL_REQUEST_TAKE
    results = []
    skip = 0

    while True:
        params = {
            "take": take,
            "skip": skip,
            "filter": "all",
            "sort": "added",
            "sortDirection": "desc",
        }
        if media_type:
            params["mediaType"] = media_type

        payload = request_json(
            "GET",
            f"{settings.SEERR_URL.rstrip('/')}/api/v1/request",
            headers={"X-Api-Key": settings.SEERR_API_KEY},
            params=params,
        )
        page_results = payload.get("results", [])
        results.extend(page_results)
        if len(page_results) < take:
            return results
        skip += take


def radarr_request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    timeout: int = 60,
) -> Any:
    """Call Radarr API v3."""
    query = {"apikey": settings.RADARR_API_KEY}
    if params:
        query.update(params)
    return request_json(
        method,
        f"{settings.RADARR_URL.rstrip('/')}/api/v3/{path.lstrip('/')}",
        params=query,
        json=json,
        timeout=timeout,
    )


def radarr_movies_by_tmdb() -> dict[int, dict[str, Any]]:
    """Return Radarr movies keyed by TMDB ID."""
    return {
        int(movie["tmdbId"]): movie
        for movie in radarr_request("GET", "movie")
        if movie.get("tmdbId")
    }


def sonarr_request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    timeout: int = 60,
) -> Any:
    """Call Sonarr API v3."""
    query = {"apikey": settings.SONARR_API_KEY}
    if params:
        query.update(params)
    return request_json(
        method,
        f"{settings.SONARR_URL.rstrip('/')}/api/v3/{path.lstrip('/')}",
        params=query,
        json=json,
        timeout=timeout,
    )


def sonarr_series_by_tmdb() -> dict[int, dict[str, Any]]:
    """Return Sonarr series keyed by TMDB ID."""
    return {
        int(series["tmdbId"]): series
        for series in sonarr_request("GET", "series")
        if series.get("tmdbId")
    }


def sonarr_series(series_id: int) -> dict[str, Any]:
    """Fetch a Sonarr series."""
    return sonarr_request("GET", f"series/{series_id}")


def radarr_movie(movie_id: int) -> dict[str, Any]:
    """Fetch a Radarr movie."""
    return radarr_request("GET", f"movie/{movie_id}")


def radarr_releases(movie_id: int) -> list[dict[str, Any]]:
    """Fetch release candidates for a Radarr movie."""
    return radarr_request(
        "GET",
        "release",
        params={"movieId": movie_id},
        timeout=120,
    )


def radarr_movie_history(movie_id: int, page_size: int = 50) -> list[dict[str, Any]]:
    """Fetch recent Radarr history records for a movie."""
    payload = radarr_request(
        "GET",
        "history/movie",
        params={
            "movieId": movie_id,
            "page": 1,
            "pageSize": page_size,
            "sortKey": "date",
            "sortDirection": "descending",
        },
    )
    return payload.get("records", []) if isinstance(payload, dict) else payload


def sonarr_releases(
    series_id: int,
    season_number: int | None = None,
    timeout: int = 120,
) -> list[dict[str, Any]]:
    """Fetch release candidates for a Sonarr series or season."""
    params: dict[str, Any] = {"seriesId": series_id}
    if season_number is not None:
        params["seasonNumber"] = season_number
    return sonarr_request(
        "GET",
        "release",
        params=params,
        timeout=timeout,
    )


def sonarr_episode_files(series_id: int) -> list[dict[str, Any]]:
    """Fetch Sonarr episode files for a series."""
    return sonarr_request("GET", "episodefile", params={"seriesId": series_id})


def sonarr_series_history(series_id: int, page_size: int = 250) -> list[dict[str, Any]]:
    """Fetch recent Sonarr history records for a series."""
    payload = sonarr_request(
        "GET",
        "history/series",
        params={
            "seriesId": series_id,
            "page": 1,
            "pageSize": page_size,
            "sortKey": "date",
            "sortDirection": "descending",
        },
    )
    return payload.get("records", []) if isinstance(payload, dict) else payload


def prowlarr_request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: int = 60,
) -> Any:
    """Call Prowlarr API."""
    if not settings.PROWLARR_URL or not settings.PROWLARR_API_KEY:
        msg = "Prowlarr is not configured."
        raise ReleaseApprovalError(msg)

    query = {"apikey": settings.PROWLARR_API_KEY}
    if params:
        query.update(params)
    return request_json(
        method,
        f"{settings.PROWLARR_URL.rstrip('/')}/api/v1/{path.lstrip('/')}",
        params=query,
        timeout=timeout,
    )


def prowlarr_search(
    query: str,
    limit: int = 50,
    *,
    search_type: str = "search",
    categories: list[int] | None = None,
) -> list[dict[str, Any]]:
    """Run a Prowlarr search, optionally restricted to the given categories."""
    query = (query or "").strip()
    if not query:
        return []
    params = {"query": query, "type": search_type, "limit": limit}
    if categories is not None:
        params["categories"] = categories
    releases = prowlarr_request(
        "GET",
        "search",
        params=params,
        timeout=90,
    )
    if not isinstance(releases, list):
        msg = "Prowlarr returned an invalid release list."
        raise ReleaseApprovalError(msg)
    return releases


def qbit_add_torrent_url(download_url: str, category: str) -> Any:
    """Download a torrent via Yamtrack and add it to qBittorrent."""
    if not settings.QBIT_URL:
        msg = "qBittorrent is not configured."
        raise ReleaseApprovalError(msg)

    download_url = normalize_internal_prowlarr_url(download_url)
    try:
        session = requests.Session()
        session.trust_env = False
        qbit_login(session)

        if download_url.startswith("magnet:"):
            return qbit_submit_torrent(session, download_url, category)

        torrent_response = session.get(download_url, timeout=90)
        torrent_response.raise_for_status()
        content_type = (torrent_response.headers.get("content-type") or "").lower()
        content = torrent_response.content or b""
        if not content.startswith(b"d") or b"<rss" in content[:200].lower():
            msg = (
                "Prowlarr did not return a torrent file: "
                f"status={torrent_response.status_code}, "
                f"content-type={content_type}"
            )
            raise ReleaseApprovalError(msg)
        return qbit_submit_torrent(session, content, category)
    except requests.RequestException as error:
        failure = download_http_error("qBittorrent add", error)
        raise failure from None


def qbit_submit_torrent(
    session: requests.Session,
    torrent: str | bytes,
    category: str,
) -> str:
    """Send a magnet URI or torrent file to the configured qBittorrent client."""
    data = {"category": category}
    files = None
    if isinstance(torrent, str):
        data["urls"] = torrent
    else:
        files = {"torrents": ("release.torrent", torrent, "application/x-bittorrent")}
    response = session.post(
        f"{settings.QBIT_URL.rstrip('/')}/api/v2/torrents/add",
        data=data,
        files=files,
        timeout=60,
    )
    qbit_check_add_response(response)
    return response.text


def qbit_login(session: requests.Session) -> None:
    """Authenticate a qBittorrent API session when credentials are configured."""
    if not settings.QBIT_USER and not settings.QBIT_PASS:
        return

    login = session.post(
        f"{settings.QBIT_URL.rstrip('/')}/api/v2/auth/login",
        data={"username": settings.QBIT_USER, "password": settings.QBIT_PASS},
        timeout=30,
    )
    login.raise_for_status()
    if (
        login.status_code != HTTPStatus.NO_CONTENT
        and login.text.strip().lower() != "ok."
    ):
        msg = "qBittorrent login failed."
        raise ReleaseApprovalError(msg)


def qbit_check_add_response(response: requests.Response) -> None:
    """Validate qBittorrent's add response."""
    response.raise_for_status()
    response_text = response.text.strip()
    if response_text.lower() in {"", "ok."}:
        return

    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, dict) and int(payload.get("success_count") or 0) > 0:
        return

    msg = "qBittorrent rejected the torrent."
    raise ReleaseApprovalError(msg)


def prowlarr_release_download_urls(release: dict[str, Any]) -> list[str]:
    """Return usable download URLs for a Prowlarr release, preferring magnets."""
    urls = []
    for key in ("magnetUrl", "downloadUrl"):
        value = (release.get(key) or "").strip()
        if value:
            urls.append(value)

    info_url = (release.get("infoUrl") or release.get("commentUrl") or "").strip()
    if info_url:
        magnet_url = extract_magnet_url(info_url)
        if magnet_url:
            urls.insert(0, magnet_url)

    return list(dict.fromkeys(urls))


def extract_magnet_url(info_url: str) -> str:
    """Extract a magnet URL from a release details page."""
    try:
        session = requests.Session()
        session.trust_env = False
        response = session.get(info_url, timeout=30)
        response.raise_for_status()
    except requests.RequestException:
        return ""

    match = re.search(
        r'href=["\'](magnet:\?xt=[^"\']+)',
        response.text,
        flags=re.IGNORECASE,
    )
    return unescape(match.group(1)) if match else ""


def normalize_internal_prowlarr_url(url: str) -> str:
    """Make Prowlarr download URLs usable from inside the Docker network."""
    if not settings.PROWLARR_URL:
        return url
    return re.sub(
        r"^https?://(?:127\.0\.0\.1|localhost):9696",
        settings.PROWLARR_URL.rstrip("/"),
        url or "",
    )


def validated_magnet_url(value: str) -> str:
    """Return a magnet with a valid info hash and without embedded API keys."""
    if not value.startswith("magnet:?") or re.search(r"[\x00-\x20\x7f#]", value):
        return ""
    query = value.removeprefix("magnet:?")
    decoded = unquote(query)
    if redact_api_keys(decoded) != decoded:
        return ""
    hashes = parse_qs(query).get("xt", [])
    hash_pattern = r"urn:(?:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})"
    if hashes and all(re.fullmatch(hash_pattern, xt, re.IGNORECASE) for xt in hashes):
        return value
    return ""


def prowlarr_proxy_params(value: str, indexer_id: int | None) -> tuple[str, str] | None:
    """Read a download path and opaque token from the configured Prowlarr origin."""
    if not settings.PROWLARR_URL or not settings.PROWLARR_API_KEY:
        return None
    base = urlsplit(settings.PROWLARR_URL)
    try:
        url = urlsplit(normalize_internal_prowlarr_url(value))
    except ValueError:
        return None
    if (url.scheme, url.netloc) != (base.scheme, base.netloc) or url.fragment:
        return None
    path = url.path.removeprefix(base.path.rstrip("/"))
    match = re.fullmatch(r"/([1-9][0-9]*)/download", path)
    links = parse_qs(url.query).get("link", [])
    if (
        match is None
        or len(links) != 1
        or not re.fullmatch(r"[\w-]+", links[0], re.ASCII)
    ):
        return None
    if indexer_id is not None and str(indexer_id) != match[1]:
        return None
    return path, links[0]


def download_http_error(
    action: str,
    error: requests.RequestException,
) -> ReleaseApprovalError:
    """Summarize a download request error without its URL or response body."""
    status = error.response.status_code if error.response is not None else None
    detail = f"HTTP {status}" if status is not None else type(error).__name__
    return ReleaseApprovalError(f"{action} failed ({detail}).", status_code=status)


def fetch_prowlarr_torrent(path: str, link: str) -> str | bytes:
    """Read a torrent file or magnet from the configured Prowlarr download endpoint."""
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(
                f"{settings.PROWLARR_URL.rstrip('/')}{path}",
                params={
                    "apikey": settings.PROWLARR_API_KEY,
                    "link": link,
                    "file": "release",
                },
                allow_redirects=False,
                stream=True,
                timeout=90,
            ) as response:
                response.raise_for_status()
                return read_prowlarr_torrent(response)
    except requests.RequestException as error:
        failure = download_http_error("Prowlarr torrent download", error)
        raise failure from None


def read_prowlarr_torrent(response: requests.Response) -> str | bytes:
    """Read a verified magnet redirect or a bounded torrent response."""
    if response.is_redirect:
        if magnet := validated_magnet_url(response.headers.get("Location", "")):
            return magnet
        msg = "Prowlarr returned an unsupported download redirect."
        raise ReleaseApprovalError(msg)

    content_type = response.headers.get("Content-Type", "").partition(";")[0]
    if content_type.strip().lower() != "application/x-bittorrent":
        msg = "Prowlarr did not return a torrent file."
        raise ReleaseApprovalError(msg)
    content = bytearray()
    max_torrent_size = 16 * 1024 * 1024
    for chunk in response.iter_content(chunk_size=64 * 1024):
        content.extend(chunk)
        if len(content) > max_torrent_size:
            msg = "Prowlarr returned a torrent file larger than 16 MiB."
            raise ReleaseApprovalError(msg)
    if not content.startswith(b"d") or not content.endswith(b"e"):
        msg = "Prowlarr returned an invalid torrent file."
        raise ReleaseApprovalError(msg)
    return bytes(content)


def prowlarr_movie_torrent(release: dict[str, Any]) -> str | bytes:
    """Resolve the selected movie release through its trusted download references."""
    urls = dict.fromkeys(release.get(key) or "" for key in ("magnetUrl", "downloadUrl"))
    for url in urls:
        if magnet := validated_magnet_url(url):
            return magnet

    last_error = None
    for url in urls:
        if proxy := prowlarr_proxy_params(url, release.get("indexerId")):
            try:
                return fetch_prowlarr_torrent(*proxy)
            except ReleaseApprovalError as error:
                last_error = error
    if last_error is not None:
        raise last_error
    msg = "Prowlarr candidate has no supported torrent download URL."
    raise ReleaseApprovalError(msg)


def grab_prowlarr_movie_release(release: dict[str, Any]) -> str:
    """Add the Prowlarr movie torrent to qBittorrent in Radarr's category."""
    if not settings.QBIT_URL:
        msg = "qBittorrent is not configured."
        raise ReleaseApprovalError(msg)
    torrent = prowlarr_movie_torrent(release)
    try:
        with requests.Session() as session:
            session.trust_env = False
            qbit_login(session)
            return qbit_submit_torrent(session, torrent, settings.QBIT_RADARR_CATEGORY)
    except requests.RequestException as error:
        failure = download_http_error("qBittorrent add", error)
        raise failure from None


def grab_release(release: dict[str, Any]) -> Any:
    """Send a selected release to Radarr for download."""
    return radarr_request("POST", "release", json=release, timeout=120)


def grab_sonarr_release(release: dict[str, Any]) -> Any:
    """Send a selected release to Sonarr for download."""
    return sonarr_request("POST", "release", json=release, timeout=120)


def release_identity(release: dict[str, Any]) -> str:
    """Return a stable identity for a release from current Radarr results."""
    for key in ("guid", "downloadUrl", "infoUrl"):
        if release.get(key):
            return str(release[key])
    return release.get("title", "")


def request_status_label(request: dict[str, Any]) -> str:
    """Return a compact Seerr request/media status label."""
    request_map = {
        1: "pending",
        2: "approved",
        3: "declined",
        4: "failed",
        5: "completed",
    }
    media_map = {
        1: "unknown",
        2: "pending",
        3: "processing",
        4: "partially available",
        5: "available",
        6: "deleted",
    }
    media = request.get("media") or {}
    return (
        f"{request_map.get(request.get('status'), request.get('status'))} / "
        f"{media_map.get(media.get('status'), media.get('status'))}"
    )


@dataclass
class ReleaseScore:
    """Scored release candidate."""

    score: int
    verdict: str
    reasons: list[str]
    warnings: list[str]


def is_prowlarr_release_suffix(title: str, year_end: int) -> bool:
    """Recognize tracker metadata appended directly to the release year."""
    suffix = title[year_end:].strip()
    if PROWLARR_RELEASE_SUFFIX.fullmatch(suffix):
        return True

    tags, separator, audio = suffix.partition("]")
    return bool(
        separator
        and suffix.startswith(",")
        and re.search(r"\[(?:19|20)\d{2}$", title[:year_end])
        and re.search(rf"\b{RELEASE_RESOLUTION}\b", tags, re.IGNORECASE)
        and (
            not audio.strip()
            or re.match(
                r"\s*(?:dub|mvo|dvo|avo|vo|original|sub)\b",
                audio,
                re.IGNORECASE,
            )
        )
    )


def second_title_after_year(
    title: str,
    aliases: list[str],
    *,
    prowlarr_movie: bool,
) -> str:
    """Return the first words that may name a second movie after the year."""
    year = re.search(r"\b(?:19\d{2}|20\d{2})\b", title)
    if not year or (prowlarr_movie and is_prowlarr_release_suffix(title, year.end())):
        return ""

    tail = clean_title(title[year.end() :])
    words = [
        word
        for word in tail.split()[:5]
        if word not in {"web", "dl", "uhd", "hdr", "rip"}
    ]
    head = " ".join(words[:3])
    if head and not any(head in alias or alias in head for alias in aliases):
        return head
    return ""


def score_release(movie: dict[str, Any], release: dict[str, Any]) -> ReleaseScore:
    """Score a release with conservative title/external-id heuristics."""
    score = 0
    reasons: list[str] = []
    warnings: list[str] = []

    title = release_display_title(movie, release)
    title_clean = clean_title(title)
    valid_titles = title_aliases(movie)

    release_tmdb = int(release.get("tmdbId") or 0)
    release_tvdb = int(release.get("tvdbId") or 0)
    release_imdb = str(release.get("imdbId") or "").strip()
    movie_tmdb = int(movie.get("tmdbId") or 0)
    movie_tvdb = int(movie.get("tvdbId") or 0)
    movie_imdb = str(movie.get("imdbId") or "").strip()
    is_tv = bool(movie_tvdb)

    if release_tmdb and release_tmdb == movie_tmdb:
        score += 140
        reasons.append("tmdb id matches")
    elif release_tmdb and release_tmdb != movie_tmdb:
        score -= 500
        warnings.append(f"tmdb id mismatch: {release_tmdb}")
    elif release_tvdb and movie_tvdb and release_tvdb == movie_tvdb:
        score += 140
        reasons.append("tvdb id matches")
    elif release_tvdb and movie_tvdb and release_tvdb != movie_tvdb:
        score -= 500
        warnings.append(f"tvdb id mismatch: {release_tvdb}")
    elif release_imdb and movie_imdb and release_imdb == movie_imdb:
        score += 120
        reasons.append("imdb id matches")
    elif release_imdb and movie_imdb and release_imdb != movie_imdb:
        score -= 500
        warnings.append(f"imdb id mismatch: {release_imdb}")
    else:
        score -= 25
        warnings.append("no external id")

    exact_title_hit = any(
        value and re.search(rf"(^|\b){re.escape(value)}(\b|$)", title_clean)
        for value in valid_titles
    )
    starts_title = any(value and title_clean.startswith(value) for value in valid_titles)
    if starts_title:
        score += 50
        reasons.append("title starts with requested title")
    elif exact_title_hit:
        score += 35
        reasons.append("title contains requested/alternate title")
    else:
        score -= 100
        warnings.append("requested title not found")

    year = int(movie.get("year") or 0)
    years = [int(value) for value in re.findall(r"\b(19\d{2}|20\d{2})\b", title)]
    if year and year in years:
        score += 25
        reasons.append("year matches")
    elif year and years:
        score -= 35
        warnings.append(f"year mismatch: {', '.join(map(str, sorted(set(years))))}")

    if not is_tv:
        slash_parts = [clean_title(part) for part in re.split(r"\s+/\s+", title)]
        unknown_slash_parts = []
        for part in slash_parts[1:]:
            if part and not any(part == valid or part in valid or valid in part for valid in valid_titles):
                unknown_slash_parts.append(part)
        if unknown_slash_parts:
            score -= 120
            warnings.append(
                "contains another title after slash: "
                + ", ".join(unknown_slash_parts[:2]),
            )

        if tail_head := second_title_after_year(
            title,
            valid_titles,
            prowlarr_movie=release.get("source") == "prowlarr_movie",
        ):
            score -= 45
            warnings.append(f"possible second title after year: {tail_head}")

        genres = [genre.lower() for genre in movie.get("genres", [])]
        if "horror" not in genres and re.search(r"\b(ужасы|horror)\b", title, re.I):
            score -= 80
            warnings.append("release says horror, requested movie is not horror")

    if release.get("rejected"):
        score -= 200
        warnings.append("Arr rejected this release")
    warnings.extend(str(rejection) for rejection in release.get("rejections") or [])

    quality = ((release.get("quality") or {}).get("quality") or {}).get("name")
    if quality:
        reasons.append(quality)
        if "2160" in quality:
            score += 12
        elif "1080" in quality:
            score += 8

    seeders = int(release.get("seeders") or 0)
    if seeders > 0:
        score += min(20, int(math.log2(seeders + 1) * 4))
        reasons.append(f"{seeders} seeders")
    else:
        warnings.append("no seeders")

    if score >= 100 and not warnings:
        verdict = "High confidence"
    elif score >= REVIEW_SCORE_THRESHOLD:
        verdict = "Review"
    else:
        verdict = "Suspicious"

    return ReleaseScore(score, verdict, reasons, warnings)


def score_releases(movie: dict[str, Any], releases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return releases enriched with scores, sorted best-first."""
    scored = []
    for release in releases:
        release_score = score_release(movie, release)
        scored.append(
            {
                "release": release,
                "identity": release_identity(release),
                "score": release_score,
            },
        )
    return sorted(scored, key=lambda item: item["score"].score, reverse=True)
