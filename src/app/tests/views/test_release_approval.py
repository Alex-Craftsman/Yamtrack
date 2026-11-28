from http import HTTPStatus
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from kombu.exceptions import OperationalError

from app.models import ReleaseApprovalCandidate, ReleaseApprovalItem
from app.release_approval import ReleaseApprovalError
from app.views import copy_candidates_from_previous_item, sync_release_approval_items


def create_release_approval_item(**overrides):
    """Create a release approval item with sensible defaults."""
    defaults = {
        "media_type": ReleaseApprovalItem.MediaType.MOVIE,
        "seerr_request_id": 1,
        "tmdb_id": 100,
        "title": "Movie",
        "year": 2024,
        "seerr_status": "approved / pending",
        "request_data": {},
        "movie_data": {},
    }
    defaults.update(overrides)
    return ReleaseApprovalItem.objects.create(**defaults)


class ReleaseApprovalSyncTests(TestCase):
    """Test release approval sync behavior."""

    @patch("app.views.release_approval.sonarr_series_by_tmdb", return_value={})
    @patch("app.views.release_approval.radarr_movies_by_tmdb", return_value={})
    @patch("app.views.release_approval.seerr_requests")
    def test_sync_deletes_items_missing_from_seerr(
        self,
        mock_seerr_requests,
        _mock_radarr_movies_by_tmdb,
        _mock_sonarr_series_by_tmdb,
    ):
        """Remove local cards when Seerr no longer returns the request."""
        stale_item = create_release_approval_item(
            seerr_request_id=1,
            tmdb_id=165095,
            title="Stale Movie",
        )
        ReleaseApprovalCandidate.objects.create(
            item=stale_item,
            identity="release-1",
            title="Stale Movie 1080p",
            score=10,
            verdict="ok",
            release_data={},
        )
        create_release_approval_item(
            seerr_request_id=2,
            tmdb_id=200,
            title="Current Movie",
        )
        mock_seerr_requests.return_value = [
            {
                "id": 2,
                "media": {
                    "mediaType": "movie",
                    "tmdbId": 200,
                    "title": "Current Movie",
                },
            },
        ]

        sync_release_approval_items()

        self.assertFalse(ReleaseApprovalItem.objects.filter(id=stale_item.id).exists())
        self.assertFalse(
            ReleaseApprovalCandidate.objects.filter(identity="release-1").exists(),
        )
        self.assertTrue(
            ReleaseApprovalItem.objects.filter(seerr_request_id=2).exists(),
        )


class ReleaseApprovalDeleteViewTests(TestCase):
    """Test manual release approval card deletion."""

    def setUp(self):
        """Create a user and log in."""
        self.credentials = {"username": "test", "password": "12345"}
        get_user_model().objects.create_user(**self.credentials)
        self.client.login(**self.credentials)

    def test_delete_item_hides_card_and_keeps_tombstone(self):
        """Hide a local release approval card from the UI."""
        item = create_release_approval_item()
        ReleaseApprovalCandidate.objects.create(
            item=item,
            identity="release-1",
            title="Movie 1080p",
            score=10,
            verdict="ok",
            release_data={},
        )

        response = self.client.post(
            reverse("release_approval_delete_item", kwargs={"item_id": item.id}),
        )

        self.assertRedirects(response, reverse("release_approval_requests"))
        item.refresh_from_db()
        self.assertIsNotNone(item.dismissed_at)
        self.assertTrue(
            ReleaseApprovalCandidate.objects.filter(identity="release-1").exists(),
        )


@override_settings(
    RELEASE_APPROVAL_MOVIE_SEARCH="prowlarr",
    RELEASE_APPROVAL_CANDIDATE_RESEARCH_HOURS=6,
)
class ReleaseApprovalMovieViewTests(TestCase):
    """Test movie candidate refresh and approval through their POST routes."""

    def setUp(self):
        """Log in and link a movie request to Radarr."""
        self.user = get_user_model().objects.create_user(username="test")
        self.client.force_login(self.user)
        self.item = create_release_approval_item(
            radarr_movie_id=7,
            candidates_searched_at=timezone.now(),
        )
        self.movie_url = reverse(
            "release_approval_movie", kwargs={"tmdb_id": self.item.tmdb_id}
        )

    @patch("app.views.sync_release_approval_items")
    @patch("app.release_approval.is_configured", return_value=True)
    @patch("app.release_approval.radarr_movie")
    @patch("app.release_approval_search.localized_movie_title", return_value="")
    @patch("app.release_approval.prowlarr_search", return_value=[])
    def test_manual_refresh_ignores_backoff(
        self, search, _tmdb, movie, _configured, _sync
    ):
        """Refresh through the shared search within the backoff window."""
        movie.return_value = {"id": 7, "title": "Movie", "year": 2024}
        searched_at = self.item.candidates_searched_at
        response = self.client.post(
            reverse(
                "release_approval_refresh_movie", kwargs={"tmdb_id": self.item.tmdb_id}
            ),
        )
        self.assertRedirects(response, self.movie_url, fetch_redirect_response=False)
        self.item.refresh_from_db()
        self.assertGreater(self.item.candidates_searched_at, searched_at)
        search.assert_called_once_with("Movie 2024", categories=[2000])

    @override_settings(RELEASE_APPROVAL_MOVIE_SEARCH="radarr")
    @patch("app.views.sync_release_approval_items")
    @patch("app.release_approval.is_configured", return_value=True)
    @patch("app.release_approval.radarr_movie", return_value={"id": 7})
    @patch(
        "app.release_approval.radarr_releases",
        side_effect=ReleaseApprovalError("Radarr unavailable"),
    )
    def test_radarr_refresh_preserves_search_failure(
        self, _search, _movie, _config, _sync
    ):
        """Keep the manual Radarr failure visible to the request error handler."""
        url = reverse(
            "release_approval_refresh_movie", kwargs={"tmdb_id": self.item.tmdb_id}
        )
        with self.assertRaisesMessage(ReleaseApprovalError, "Radarr unavailable"):
            self.client.post(url)

    @patch("app.release_approval.is_configured", return_value=True)
    @patch("app.tasks.grab_release_approval_candidate.delay")
    def test_repeated_approval_queues_only_one_task(self, grab, _configured):
        """Queue once while the stored candidate is grabbing."""
        candidate = self.item.candidates.create(
            identity="movie",
            title="Movie 1080p",
            score=50,
            verdict="Review",
            release_data={"source": "prowlarr_movie"},
        )
        url = reverse(
            "release_approval_grab_movie", kwargs={"tmdb_id": self.item.tmdb_id}
        )
        for _ in range(2):
            response = self.client.post(url, {"candidate_id": candidate.pk})
            self.assertRedirects(
                response, self.movie_url, fetch_redirect_response=False
            )
        grab.assert_called_once_with(candidate.pk, self.user.pk)
        candidate.refresh_from_db()
        self.assertEqual(candidate.status, ReleaseApprovalCandidate.Status.GRABBING)

    @patch("app.release_approval.is_configured", return_value=True)
    @patch(
        "app.tasks.grab_release_approval_candidate.delay", side_effect=OperationalError
    )
    def test_broker_failure_leaves_candidate_retryable(self, _grab, _configured):
        """Save an error when Celery cannot queue the approval."""
        candidate = self.item.candidates.create(
            identity="movie",
            title="Movie 1080p",
            score=50,
            verdict="Review",
            release_data={"source": "prowlarr_movie"},
        )
        url = reverse(
            "release_approval_grab_movie", kwargs={"tmdb_id": self.item.tmdb_id}
        )
        response = self.client.post(url, {"candidate_id": candidate.pk})
        self.assertRedirects(response, self.movie_url, fetch_redirect_response=False)
        candidate.refresh_from_db()
        self.assertEqual(candidate.status, ReleaseApprovalCandidate.Status.FAILED)
        self.assertIn("could not be queued", candidate.grab_error)

    def test_refresh_and_approve_are_post_and_require_csrf(self):
        """Keep the existing authenticated POST and CSRF protections."""
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        for name in ("release_approval_refresh_movie", "release_approval_grab_movie"):
            with self.subTest(name=name):
                url = reverse(name, kwargs={"tmdb_id": self.item.tmdb_id})
                self.assertEqual(
                    self.client.get(url).status_code, HTTPStatus.METHOD_NOT_ALLOWED
                )
                self.assertEqual(
                    csrf_client.post(url).status_code, HTTPStatus.FORBIDDEN
                )

    def test_copy_prowlarr_candidate_keeps_download_source(self):
        """Carry the stored release to a repeat request in the pending state."""
        original = self.item.candidates.create(
            identity="prowlarr_movie:1000:movie",
            title="Movie 1080p",
            score=50,
            verdict="Review",
            status=ReleaseApprovalCandidate.Status.APPROVED,
            release_data={"source": "prowlarr_movie", "guid": "rutor"},
        )
        repeated = create_release_approval_item(seerr_request_id=2)
        copy_candidates_from_previous_item(repeated)
        copied = repeated.candidates.get()
        self.assertEqual(copied.identity, original.identity)
        self.assertEqual(copied.release_data, original.release_data)
        self.assertEqual(copied.status, ReleaseApprovalCandidate.Status.PENDING)
