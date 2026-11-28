from datetime import timedelta
from unittest.mock import call, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from app import release_approval, tasks
from app.models import ReleaseApprovalItem, UserMessage, UserMessageLevel
from app.tasks import cleanup_user_messages


class CleanupUserMessagesTaskTests(TestCase):
    """Test cleanup of old shown user messages."""

    def setUp(self):
        """Create a user for task tests."""
        self.user = get_user_model().objects.create_user(
            username="test",
        )

    @override_settings(USER_MESSAGE_RETENTION_DAYS=30)
    def test_cleanup_user_messages_deletes_only_old_shown_messages(self):
        """Delete only shown messages older than the retention window."""
        now = timezone.now()
        old_shown = UserMessage.objects.create(
            user=self.user,
            level=UserMessageLevel.INFO,
            message="old shown",
            shown_at=now - timedelta(days=31),
        )
        recent_shown = UserMessage.objects.create(
            user=self.user,
            level=UserMessageLevel.INFO,
            message="recent shown",
            shown_at=now - timedelta(days=5),
        )
        unseen = UserMessage.objects.create(
            user=self.user,
            level=UserMessageLevel.INFO,
            message="unseen",
        )

        deleted_count = cleanup_user_messages()

        self.assertEqual(deleted_count, 1)
        self.assertFalse(UserMessage.objects.filter(id=old_shown.id).exists())
        self.assertTrue(UserMessage.objects.filter(id=recent_shown.id).exists())
        self.assertTrue(UserMessage.objects.filter(id=unseen.id).exists())


@override_settings(
    RELEASE_APPROVAL_MOVIE_SEARCH="prowlarr",
    RELEASE_APPROVAL_MAX_QUERIES=3,
    RELEASE_APPROVAL_MOVIE_CATEGORIES=[2000],
    RELEASE_APPROVAL_CANDIDATE_RESEARCH_HOURS=6,
)
class ReleaseApprovalTaskTests(TestCase):
    """Exercise candidate search, persistence, backoff and approval."""

    def setUp(self):
        """Create an unfulfilled movie linked to Radarr."""
        self.media = {
            "id": 7,
            "tmdbId": 9479,
            "title": "The Nightmare Before Christmas",
            "originalTitle": "Tim Burton's The Nightmare Before Christmas",
            "year": 1993,
        }
        self.item = ReleaseApprovalItem.objects.create(
            seerr_request_id=1,
            tmdb_id=self.media["tmdbId"],
            title=self.media["title"],
            radarr_movie_id=self.media["id"],
            request_data={},
            movie_data=self.media,
        )
        self.russian_title = "Кошмар перед Рождеством"
        self.release = {
            "guid": "rutor-1",
            "indexer": "RuTor",
            "title": f"{self.russian_title} (1993) BDRip 1080p",
            "size": 1000,
            "seeders": 10,
        }

    def candidate(self, **overrides):
        """Store a candidate for the movie."""
        values = {
            "identity": "old",
            "score": 65,
            "verdict": "Review",
            "release_data": {},
        }
        return self.item.candidates.create(
            title=self.release["title"], **(values | overrides)
        )

    @patch("app.providers.tmdb.movie")
    @patch("app.release_approval.radarr_releases")
    @patch("app.release_approval.prowlarr_search")
    def test_prowlarr_queries_use_localized_title_and_score_it(
        self, search, radarr, tmdb
    ):
        """Use the same TMDB alias in queries and scoring and leave metadata intact."""
        tmdb.return_value = {"title": self.russian_title}
        search.side_effect = [[], [], [self.release]]
        tasks.sync_release_approval_item_candidates(self.item, self.media)
        self.assertEqual(
            search.call_args_list,
            [
                call(f"{title} 1993", categories=[2000])
                for title in (
                    self.media["title"],
                    self.media["originalTitle"],
                    self.russian_title,
                )
            ],
        )
        radarr.assert_not_called()
        tmdb.assert_called_once()
        candidate = self.item.candidates.get()
        self.assertEqual(candidate.title, self.release["title"])
        self.assertEqual(candidate.release_data["source"], "prowlarr_movie")
        self.assertGreaterEqual(candidate.score, 40)
        self.assertIn("title starts with requested title", candidate.score_reasons)
        self.item.refresh_from_db()
        self.assertNotIn("alternateTitles", self.item.movie_data)

    @patch("app.providers.tmdb.movie")
    @patch("app.release_approval.prowlarr_search")
    def test_tmdb_failure_still_searches_primary_name(self, search, tmdb):
        """Continue with the available title when TMDB lookup fails."""
        tmdb.side_effect = release_approval.ReleaseApprovalError("TMDB down")
        search.return_value = []
        media = {
            k: v for k, v in self.media.items() if k not in {"originalTitle", "year"}
        }
        tasks.sync_release_approval_item_candidates(self.item, media)
        search.assert_called_once_with(self.media["title"], categories=[2000])

    @patch("app.providers.tmdb.movie", return_value={"title": ""})
    @patch("app.release_approval.prowlarr_search", return_value=[])
    def test_empty_tmdb_title_still_searches_available_names(self, search, _tmdb):
        """Log an empty TMDB title and continue with the titles from Radarr."""
        with self.assertLogs("app.release_approval_search", level="WARNING") as logs:
            tasks.sync_release_approval_item_candidates(self.item, self.media)
        self.assertIn("empty title", logs.output[0])
        self.assertEqual(
            search.call_args_list,
            [
                call(f"{title} 1993", categories=[2000])
                for title in (self.media["title"], self.media["originalTitle"])
            ],
        )

    @override_settings(RELEASE_APPROVAL_MOVIE_SEARCH="radarr")
    @patch("app.release_approval.radarr_releases", return_value=[])
    @patch("app.release_approval.prowlarr_search")
    def test_radarr_mode_uses_complete_radarr_results(self, search, radarr):
        """Switch back to Radarr and remove missing pending Prowlarr candidates."""
        self.candidate(release_data={"source": "prowlarr_movie"})
        tasks.sync_release_approval_item_candidates(self.item, self.media)
        radarr.assert_called_once_with(7)
        search.assert_not_called()
        self.assertFalse(self.item.candidates.exists())

    @patch("app.release_approval_search.localized_movie_title", return_value="")
    @patch("app.release_approval.prowlarr_search", return_value=[])
    def test_background_backs_off_after_an_empty_search(self, search, _localized):
        """Skip an empty search during backoff, then resume after the window."""
        with patch("app.release_approval.radarr_movie", return_value=self.media):
            self.assertEqual(tasks.sync_release_approval_candidates(), 1)
            searched_at = timezone.now() - timedelta(hours=7)
            self.assertEqual(tasks.sync_release_approval_candidates(), 0)
            self.assertEqual(search.call_count, 2)
            ReleaseApprovalItem.objects.filter(pk=self.item.pk).update(
                candidates_searched_at=searched_at
            )
            self.assertEqual(tasks.sync_release_approval_candidates(), 1)
        self.assertEqual(search.call_count, 4)

    @override_settings(RELEASE_APPROVAL_CANDIDATE_RESEARCH_HOURS=0)
    @patch("app.release_approval_search.localized_movie_title", return_value="")
    @patch("app.release_approval.prowlarr_search", return_value=[])
    def test_zero_turns_off_background_backoff(self, search, _localized):
        """Search on consecutive cycles when the backoff is disabled."""
        with patch("app.release_approval.radarr_movie", return_value=self.media):
            self.assertEqual(tasks.sync_release_approval_candidates(), 1)
            self.assertEqual(tasks.sync_release_approval_candidates(), 1)
        self.assertEqual(search.call_count, 4)

    @patch("app.release_approval_search.localized_movie_title", return_value="")
    @patch("app.release_approval.prowlarr_search")
    def test_search_error_records_attempt_and_preserves_arr_id(
        self, search, _localized
    ):
        """Preserve pending candidates and back off when Prowlarr returns 404."""
        candidate = self.candidate()
        search.side_effect = release_approval.ReleaseApprovalError(
            "upstream 404", status_code=404
        )
        with patch("app.release_approval.radarr_movie", return_value=self.media):
            self.assertEqual(tasks.sync_release_approval_candidates(), 0)
            self.assertEqual(tasks.sync_release_approval_candidates(), 0)
        self.assertEqual(search.call_count, 2)
        self.item.refresh_from_db()
        self.assertEqual(self.item.radarr_movie_id, 7)
        self.assertIsNotNone(self.item.candidates_searched_at)
        self.assertTrue(self.item.candidates.filter(pk=candidate.pk).exists())

    @patch("app.release_approval.radarr_movie")
    def test_clears_only_missing_arr_media_id(self, movie):
        """Clear a stale ID when Radarr cannot find the movie itself."""
        movie.side_effect = release_approval.ReleaseApprovalError(
            "not found", status_code=404
        )
        self.assertEqual(tasks.sync_release_approval_candidates(), 0)
        self.item.refresh_from_db()
        self.assertIsNone(self.item.radarr_movie_id)

    @patch("app.release_approval_search.localized_movie_title", return_value="")
    @patch("app.release_approval.prowlarr_search", return_value=[])
    def test_background_keeps_dismissed_item_eligible(self, search, _localized):
        """Keep the existing candidate sync for requests hidden from the UI."""
        self.item.dismissed_at = timezone.now()
        self.item.save(update_fields=["dismissed_at"])
        with patch("app.release_approval.radarr_movie", return_value=self.media):
            self.assertEqual(tasks.sync_release_approval_candidates(), 1)
        self.assertEqual(search.call_count, 2)

    @patch("app.release_approval_search.localized_movie_title")
    @patch("app.release_approval.prowlarr_search")
    def test_partial_search_keeps_prowlarr_and_nonpending_radarr_candidates(
        self, search, localized
    ):
        """Keep previous Prowlarr results and replace eligible legacy candidates."""
        localized.return_value = self.russian_title
        search.side_effect = [
            release_approval.ReleaseApprovalError("timeout"),
            [self.release],
            [],
        ]
        candidate_ids = [
            self.candidate(identity=identity, status=status, release_data=data).pk
            for identity, status, data in (
                ("legacy", "pending", {}),
                ("previous", "pending", {"source": "prowlarr_movie"}),
                ("failed", "failed", {}),
                ("approved", "approved", {}),
            )
        ]
        tasks.sync_release_approval_item_candidates(self.item, self.media)
        self.assertFalse(self.item.candidates.filter(pk=candidate_ids[0]).exists())
        self.assertEqual(
            self.item.candidates.filter(pk__in=candidate_ids[1:]).count(), 3
        )
        self.assertEqual(self.item.candidates.count(), 4)

    @patch("app.release_approval_search.localized_movie_title", return_value="")
    @patch("app.release_approval.prowlarr_search")
    def test_empty_results_keep_legacy_candidate_until_a_movie_result_is_saved(
        self, search, _localized
    ):
        """Keep legacy candidates on empty results and prune them after a save."""
        legacy = self.candidate()
        search.return_value = []
        tasks.sync_release_approval_item_candidates(self.item, self.media)
        self.assertTrue(self.item.candidates.filter(pk=legacy.pk).exists())

        search.return_value = [self.release]
        tasks.sync_release_approval_item_candidates(self.item, self.media)
        self.assertFalse(self.item.candidates.filter(pk=legacy.pk).exists())
        self.assertLess(self.item.candidates.get().score, 0)

    @patch("app.release_approval_search.localized_movie_title")
    @patch("app.release_approval.prowlarr_search")
    def test_mirror_change_preserves_grabbing_and_approved_payloads(
        self, search, localized
    ):
        """Change the mirror of failed candidates and preserve active payloads."""
        localized.return_value = self.russian_title
        search.return_value = [self.release]
        tasks.sync_release_approval_item_candidates(self.item, self.media)
        original = self.item.candidates.get()
        mirror = {
            **self.release,
            "guid": "new-1",
            "indexer": "New-Rutor",
            "seeders": 20,
        }
        search.return_value = [mirror]
        for status, expected in (
            ("grabbing", "RuTor"),
            ("approved", "RuTor"),
            ("failed", "New-Rutor"),
        ):
            with self.subTest(status=status):
                self.item.candidates.filter(pk=original.pk).update(status=status)
                tasks.sync_release_approval_item_candidates(self.item, self.media)
                current = self.item.candidates.get()
                self.assertEqual(current.pk, original.pk)
                self.assertEqual(current.identity, original.identity)
                self.assertEqual(current.status, status)
                self.assertEqual(current.release_data["indexer"], expected)

    @patch("app.release_approval_search.localized_movie_title")
    @patch("app.release_approval.prowlarr_search")
    def test_mirror_key_upgrade_reuses_candidate(self, search, localized):
        """Reuse the GUID and indexer when a subsequent result fills a missing size."""
        localized.return_value = self.russian_title
        search.return_value = [
            {
                key: value
                for key, value in self.release.items()
                if key not in {"size", "seeders"}
            }
        ]
        tasks.sync_release_approval_item_candidates(self.item, self.media)
        original = self.item.candidates.get()
        self.assertEqual(original.size, 0)
        self.assertEqual(original.seeders, 0)
        search.return_value = [self.release]
        tasks.sync_release_approval_item_candidates(self.item, self.media)
        current = self.item.candidates.get()
        self.assertEqual(current.pk, original.pk)
        self.assertEqual(current.size, self.release["size"])
        self.assertNotEqual(current.identity, original.identity)

    @patch("app.release_approval.radarr_request")
    @patch("app.release_approval.grab_prowlarr_movie_release")
    def test_movies_are_approved_only_after_qbit_accepts(self, grab, radarr):
        """Use the Prowlarr payload without touching either Radarr release API."""
        candidate = self.candidate(
            status="grabbing", release_data={"source": "prowlarr_movie"}
        )
        tasks.grab_release_approval_candidate(candidate.pk)
        candidate.refresh_from_db()
        self.assertEqual(candidate.status, "approved")
        grab.assert_called_once_with(candidate.release_data)
        radarr.assert_not_called()

    @patch("app.release_approval.radarr_request")
    @patch("app.release_approval.grab_prowlarr_movie_release")
    def test_qbit_failure_sets_grab_error_without_legacy_search(self, grab, radarr):
        """Expose a qBittorrent refusal and avoid the Radarr retry and queue checks."""
        candidate = self.candidate(
            status="grabbing", release_data={"source": "prowlarr_movie"}
        )
        grab.side_effect = release_approval.ReleaseApprovalError(
            "qBittorrent rejected the torrent."
        )
        with self.assertLogs("app.tasks", level="ERROR"):
            tasks.grab_release_approval_candidate(candidate.pk)
        candidate.refresh_from_db()
        self.assertEqual(candidate.status, "failed")
        self.assertEqual(candidate.grab_error, "qBittorrent rejected the torrent.")
        radarr.assert_not_called()

    @override_settings(QBIT_URL="http://qbittorrent.test")
    @patch("requests.adapters.HTTPAdapter.send")
    def test_missing_torrent_links_set_grab_error(self, send):
        """Fail approval without making HTTP requests when there is no torrent link."""
        candidate = self.candidate(
            status="grabbing", release_data={"source": "prowlarr_movie"}
        )
        with self.assertLogs("app.tasks", level="ERROR"):
            tasks.grab_release_approval_candidate(candidate.pk)
        candidate.refresh_from_db()
        self.assertEqual(candidate.status, "failed")
        self.assertIn("no supported torrent download URL", candidate.grab_error)
        send.assert_not_called()

    @patch("app.release_approval.radarr_request")
    def test_expired_legacy_candidate_requires_refresh_in_prowlarr_mode(self, radarr):
        """Fail a stale Radarr candidate without consulting unrelated downloads."""
        candidate = self.candidate(status="grabbing")
        radarr.side_effect = release_approval.ReleaseApprovalError(
            "Couldn't find requested release in cache"
        )
        with self.assertLogs("app.tasks", level="ERROR"):
            tasks.grab_release_approval_candidate(candidate.pk)
        candidate.refresh_from_db()
        self.assertEqual(candidate.status, "failed")
        self.assertIn("Refresh the movie candidates", candidate.grab_error)
        radarr.assert_called_once_with("POST", "release", json={}, timeout=120)

    @override_settings(RELEASE_APPROVAL_MOVIE_SEARCH="radarr")
    def test_legacy_grab_recognizes_arr_queue_and_history(self):
        """Confirm a grab only by queue or history records of the same Arr item."""
        candidate = self.candidate(status="grabbing")
        for media_type, service, route, id_param in (
            ("movie", "radarr", "queue/details", "movieId"),
            ("tv", "sonarr", "queue", "seriesId"),
        ):
            candidate.item.media_type = media_type
            own = {id_param: 7}
            other = {id_param: 8}
            grabbed = {"eventType": "grabbed", **own}
            for queue, history, expected, expected_calls in (
                ([own], {"records": []}, True, 1),
                ({"records": [own]}, {"records": []}, True, 1),
                ([other], {"records": [grabbed]}, True, 2),
                (
                    {"totalRecords": 1, "records": [other]},
                    {"records": [{"eventType": "grabbed", **other}]},
                    False,
                    2,
                ),
            ):
                with (
                    self.subTest(service=service, queue=queue, history=history),
                    patch(
                        f"app.release_approval.{service}_request",
                        side_effect=[queue, history],
                    ) as request,
                ):
                    self.assertEqual(
                        tasks.release_approval_candidate_was_grabbed(candidate),
                        expected,
                    )
                    self.assertEqual(request.call_count, expected_calls)
                    self.assertEqual(
                        request.call_args_list[0],
                        call("GET", route, params={id_param: 7}),
                    )

    @override_settings(RELEASE_APPROVAL_MAX_QUERIES=2)
    @patch("app.release_approval.sonarr_releases", return_value=[])
    @patch("app.release_approval.prowlarr_search", return_value=[])
    def test_tv_fallback_ignores_long_list_of_alternate_titles(self, search, sonarr):
        """Use Sonarr first and bound the TV fallback to prioritized names."""
        self.item.media_type = ReleaseApprovalItem.MediaType.TV
        self.item.title = "Локальный"
        self.item.request_data = {"seasons": [{"seasonNumber": 1}]}
        media = {
            "id": 7,
            "title": "Series",
            "originalTitle": "Original",
            "alternateTitles": [{"title": f"Alternative {n}"} for n in range(20)],
        }
        result, complete = tasks.release_approval_item_releases(self.item, media)
        self.assertEqual(result, [])
        self.assertTrue(complete)
        sonarr.assert_called_once_with(7, 1, timeout=20)
        self.assertEqual(search.call_args_list, [call("Series"), call("Original")])

    @patch("app.release_approval.sonarr_releases", return_value=[])
    @patch("app.release_approval.prowlarr_search")
    def test_tv_fallback_dedupes_mirrors(self, search, _sonarr):
        """Keep the most seeded TV mirror and flag an upstream search error."""
        self.item.media_type = ReleaseApprovalItem.MediaType.TV
        self.item.request_data = {"seasons": [{"seasonNumber": 1}]}
        mirror = {**self.release, "guid": "mirror", "seeders": 99}
        search.side_effect = [
            [self.release, mirror],
            release_approval.ReleaseApprovalError("timeout"),
            [],
        ]
        result, complete = tasks.release_approval_item_releases(self.item, self.media)
        self.assertFalse(complete)
        self.assertEqual([release["guid"] for release in result], ["mirror"])
        self.assertEqual(result[0]["source"], "prowlarr_generic")

    @patch("app.release_approval.sonarr_releases")
    def test_partial_sonarr_results_do_not_prune_candidates(self, search):
        """Keep candidates from a season Sonarr failed to search."""
        self.item.media_type = ReleaseApprovalItem.MediaType.TV
        self.item.request_data = {"seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}]}
        search.side_effect = [
            [self.release],
            release_approval.ReleaseApprovalError("timeout"),
        ]
        existing = self.candidate()
        tasks.sync_release_approval_item_candidates(self.item, self.media)
        self.assertTrue(self.item.candidates.filter(pk=existing.pk).exists())
        self.assertEqual(self.item.candidates.count(), 2)
