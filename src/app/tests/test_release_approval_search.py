from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings
from requests import Response

from app import release_approval, release_approval_search
from config.settings import release_approval_movie_search

MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
TORRENT = b"d4:infod4:name4:testee"
PROXY = "http://prowlarr:9696/9/download?apikey=old-key&link=opaque_link&file=title"


class ReleaseApprovalSearchTests(SimpleTestCase):
    """Test construction and normalization of Prowlarr search results."""

    def test_queries_are_unique_and_ordered(self):
        """Use only nonempty, unique names up to the limit and include the year."""
        build = release_approval_search.build_title_queries
        titles = {
            "title": "Matrix",
            "original_title": "The Matrix",
            "localized_title": "Матрица",
        }
        expected = ["Matrix 1999", "The Matrix 1999", "Матрица 1999"]
        self.assertEqual(build(**titles, year=1999, max_queries=3), expected)
        self.assertEqual(build(**titles, year=1999, max_queries=1), expected[:1])
        titles.update(original_title="matrix:", localized_title="   ")
        self.assertEqual(build(**titles, year=None, max_queries=3), ["Matrix"])
        titles["original_title"] = "The Matrix"
        self.assertEqual(
            build(**titles, year=1999, max_queries=3),
            expected[:2],
        )

    def test_normalize_without_mutating(self):
        """Preserve upstream fields and fill the candidate representation."""
        raw = {
            "title": "Кошмар перед Рождеством (1993) BDRip 1080p",
            "guid": "a",
            "imdbId": 107688,
            "languages": [{"name": "English"}],
        }
        original = raw.copy()
        normalized = release_approval_search.normalize_prowlarr_release(
            raw,
            source=release_approval_search.MOVIE_SOURCE,
        )
        self.assertEqual(normalized["guid"], "a")
        self.assertEqual(normalized["imdbId"], "tt0107688")
        self.assertEqual(normalized["quality"]["quality"]["name"], "1080p")
        self.assertEqual(normalized["languages"], [{"name": "Russian"}])
        self.assertEqual(normalized["size"], 0)
        self.assertEqual(normalized["seeders"], 0)
        self.assertFalse(normalized["rejected"])
        self.assertIsNone(normalized["magnetUrl"])
        self.assertIsNone(normalized["downloadUrl"])
        self.assertEqual(normalized["categories"], [])
        self.assertEqual(raw, original)

    def test_quality_and_language(self):
        """Infer quality only if present and label Cyrillic titles."""
        for title, expected in {
            "test.2160p": "2160p",
            "test_4K": "2160p",
            "test UHD": "2160p",
            "test 720p": "720p",
            "test 1080p": "1080p",
            "test 1080proof": "",
            "test": "",
        }.items():
            with self.subTest(title=title):
                self.assertEqual(
                    release_approval_search.parse_quality_name(title), expected
                )
        self.assertEqual(release_approval_search.infer_languages("Matrix"), [])

    def test_dedupe_by_guid_and_mirror(self):
        """Prefer the better seeded mirror and keep unknown or different sizes."""
        original = {"title": "Movie 2020 1080p", "guid": "a", "size": 500, "seeders": 1}
        same_guid = {**original, "seeders": 2}
        mirror = {**original, "guid": "b", "seeders": 3}
        different = {**original, "guid": "c", "size": 510}
        unknown = {**original, "guid": "d", "size": 0}
        second_unknown = {**unknown, "guid": "e"}
        self.assertEqual(
            release_approval_search.dedupe_releases(
                [original, same_guid, mirror, different, unknown, second_unknown],
            ),
            [mirror, different, unknown, second_unknown],
        )

    def test_movie_scoring_distinguishes_tracker_metadata_and_second_titles(self):
        """Accept tracker suffixes and keep the penalty for a possible second film."""
        title = "Кошмар перед Рождеством / The Nightmare Before Christmas"
        movie = {
            "title": "The Nightmare Before Christmas",
            "year": 1993,
            "alternateTitles": [{"title": "Кошмар перед Рождеством"}],
        }
        for suffix in (
            "(1993) BDRip 1080p | D",
            "(1993) BDRip 1080p от Generalfilm | D",
            "(1993) BDRip 1080p-Filmrus",
            "[1993, США, Мультфильм, BDRip 1080p] Dub + 3x MVO",
        ):
            with self.subTest(suffix=suffix):
                release = release_approval_search.normalize_prowlarr_release(
                    {"title": f"{title} {suffix}", "seeders": 14},
                    source=release_approval_search.MOVIE_SOURCE,
                )
                result = release_approval.score_release(movie, release)
                self.assertGreaterEqual(result.score, 40)

        release["title"] = f"{title} (1993) Some Other Film BDRip 1080p"
        score = release_approval.score_release(movie, release)
        self.assertIn(
            "possible second title after year: some other film",
            score.warnings,
        )

    @patch("app.providers.tmdb.movie")
    def test_tmdb_error_does_not_log_credentials(self, movie):
        """Log the exception type and TMDB ID without its unsafe message."""
        movie.side_effect = requests.ConnectionError(
            "https://tmdb.test/?api_key=secret"
        )
        with self.assertLogs("app.release_approval_search", level="WARNING") as logs:
            self.assertEqual(release_approval_search.localized_movie_title(9479), "")
        self.assertIn("9479 (ConnectionError)", logs.output[0])
        self.assertNotIn("secret", logs.output[0])
        movie.assert_called_once_with(9479, retry_rate_limit=False)

    def test_invalid_search_source(self):
        """Reject invalid source names during configuration."""
        self.assertEqual(release_approval_movie_search("radarr"), "radarr")
        self.assertEqual(release_approval_movie_search("prowlarr"), "prowlarr")
        with self.assertRaises(ImproperlyConfigured):
            release_approval_movie_search("invalid")


def upstream_response(status=200, *, headers=None, body=b""):
    """Build a response that the requests adapter can return without network I/O."""
    response = Response()
    response.status_code = status
    response.headers.update(headers or {})
    response._content = body
    response._content_consumed = True
    return response


def adapter_send(*responses):
    """Return responses bound to their requests, as HTTPAdapter.build_response does.

    requests resolves the next redirect hop even with allow_redirects=False and
    reads response.request while doing so.
    """
    queue = list(responses)

    def send(request, **_kwargs):
        response = queue.pop(0)
        response.request = request
        response.url = request.url
        return response

    return send


@override_settings(
    PROWLARR_URL="http://prowlarr:9696",
    PROWLARR_API_KEY="private-prowlarr-key",
    QBIT_URL="http://qbittorrent:8080",
    QBIT_USER="",
    QBIT_PASS="",
    QBIT_RADARR_CATEGORY="movies",
)
class ProwlarrTransportTests(SimpleTestCase):
    """Test HTTP request encoding and the movie download transport."""

    @patch("requests.adapters.HTTPAdapter.send")
    def test_search_categories_are_repeated_in_http_query(self, send):
        """Encode category values and query text using the requests transport."""
        send.return_value = upstream_response(body=b"[]")
        release_approval.prowlarr_search("Кошмар / 1993", categories=[2000, 2040])
        sent = urlsplit(send.call_args.args[0].url)
        self.assertEqual(sent.path, "/api/v1/search")
        params = parse_qs(sent.query)
        self.assertEqual(params["query"], ["Кошмар / 1993"])
        self.assertEqual(params["categories"], ["2000", "2040"])
        self.assertEqual(params["type"], ["search"])

    @patch("requests.adapters.HTTPAdapter.send")
    def test_proxied_magnet(self, send):
        """Redeem a magnet proxy with the configured key and pass only the magnet."""
        send.side_effect = adapter_send(
            upstream_response(301, headers={"Location": MAGNET}),
            upstream_response(body=b"Ok."),
        )
        release_approval.grab_prowlarr_movie_release(
            {"magnetUrl": PROXY, "indexerId": 9}
        )
        fetch, add = [call.args[0] for call in send.call_args_list]
        self.assertEqual(fetch.method, "GET")
        self.assertEqual(urlsplit(fetch.url).netloc, "prowlarr:9696")
        self.assertEqual(
            parse_qs(urlsplit(fetch.url).query)["apikey"], ["private-prowlarr-key"]
        )
        self.assertNotIn("old-key", fetch.url)
        self.assertEqual(add.method, "POST")
        self.assertEqual(urlsplit(add.url).path, "/api/v2/torrents/add")
        self.assertEqual(parse_qs(add.body), {"urls": [MAGNET], "category": ["movies"]})

    @patch("requests.adapters.HTTPAdapter.send")
    def test_direct_magnet(self, send):
        """Submit a direct magnet without retrieving a URL through Prowlarr."""
        send.return_value = upstream_response(body=b"Ok.")
        release_approval.grab_prowlarr_movie_release({"downloadUrl": MAGNET})
        add = send.call_args.args[0]
        send.assert_called_once()
        self.assertEqual(add.method, "POST")
        self.assertEqual(parse_qs(add.body), {"urls": [MAGNET], "category": ["movies"]})

    @patch("requests.adapters.HTTPAdapter.send")
    def test_download_only_proxy(self, send):
        """Send the .torrent from the download proxy as multipart to qBittorrent."""
        send.side_effect = [
            upstream_response(
                headers={"Content-Type": "application/x-bittorrent"}, body=TORRENT
            ),
            upstream_response(body=b'{"success_count":1}'),
        ]
        release_approval.grab_prowlarr_movie_release(
            {"downloadUrl": PROXY, "indexerId": 9}
        )
        add = send.call_args.args[0]
        self.assertIn("multipart/form-data", add.headers["Content-Type"])
        for expected in (TORRENT, b"release.torrent", b"\r\nmovies\r\n"):
            self.assertIn(expected, add.body)
        self.assertNotIn(b"private-prowlarr-key", add.body)

    @patch("requests.adapters.HTTPAdapter.send")
    def test_untrusted_urls_and_secret_magnets_are_ignored(self, send):
        """Reject external URLs, unrelated Prowlarr routes and magnets with API keys."""
        for url in (
            "http://other.test/9/download?link=opaque",
            "http://prowlarr:9696/indexer?link=opaque",
            f"{MAGNET}&tr=https%3A%2F%2Ftracker.test%2F%3Fapikey%3Dprivate-prowlarr-key",
        ):
            with (
                self.subTest(url=url),
                self.assertRaisesMessage(
                    release_approval.ReleaseApprovalError, "no supported"
                ),
            ):
                release_approval.grab_prowlarr_movie_release(
                    {
                        "downloadUrl": url,
                        "magnetUrl": url,
                        "infoUrl": "http://tracker.test/info",
                    },
                )
        send.assert_not_called()

    @patch("requests.adapters.HTTPAdapter.send")
    def test_does_not_follow_http_redirect(self, send):
        """Reject redirects to a web URL before any other HTTP request is made."""
        send.side_effect = adapter_send(
            upstream_response(302, headers={"Location": "http://other.test/file"})
        )
        with self.assertRaisesMessage(
            release_approval.ReleaseApprovalError, "download redirect"
        ):
            release_approval.grab_prowlarr_movie_release({"downloadUrl": PROXY})
        send.assert_called_once()

    @patch("requests.adapters.HTTPAdapter.send")
    def test_qbit_rejection_propagates(self, send):
        """Treat an explicit qBittorrent rejection as a failed grab."""
        send.return_value = upstream_response(body=b"Fails.")
        with self.assertRaisesMessage(
            release_approval.ReleaseApprovalError, "rejected"
        ):
            release_approval.grab_prowlarr_movie_release({"magnetUrl": MAGNET})

    @patch("requests.adapters.HTTPAdapter.send")
    def test_http_error_redacts_url_and_response_body(self, send):
        """Exclude credentials from ReleaseApprovalError and reported traceback."""
        send.return_value = upstream_response(
            404, body=b"reflected private-prowlarr-key"
        )
        with (
            self.assertLogs("app.release_approval_search", level="WARNING") as logs,
            self.assertRaises(release_approval.ReleaseApprovalError) as captured,
        ):
            release_approval_search.search_movie_releases({"title": "test"}, "")
        self.assertEqual(captured.exception.status_code, 404)
        self.assertNotIn("private-prowlarr-key", str(captured.exception))
        self.assertNotIn("private-prowlarr-key", logs.output[0])
        self.assertTrue(captured.exception.__suppress_context__)

    @patch("requests.adapters.HTTPAdapter.send")
    def test_download_error_does_not_expose_credentials(self, send):
        """Expose the download status without including upstream request details."""
        send.return_value = upstream_response(403, body=b"private-prowlarr-key")
        with self.assertRaisesMessage(
            release_approval.ReleaseApprovalError,
            "Prowlarr torrent download failed (HTTP 403).",
        ) as captured:
            release_approval.grab_prowlarr_movie_release({"downloadUrl": PROXY})
        self.assertNotIn("private-prowlarr-key", str(captured.exception))
        self.assertTrue(captured.exception.__suppress_context__)
        send.assert_called_once()
