"""Slice A tests: strict matching, B1 album matcher, search back-off.

Offline only: every network call is replaced with a fake. Needs the packages in requirements.txt
(run on THS-DELL or in CI, not on the work PC).
"""
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
sys.path.insert(0, SRC)

import _matcher  # noqa: E402

# LidaTube builds its DataHandler at import time and writes config/ in the current folder.
_TMP = tempfile.mkdtemp(prefix="lidatube-test-")
_CWD = os.getcwd()
os.chdir(_TMP)
import LidaTube  # noqa: E402
import _backoff  # noqa: E402

os.chdir(_CWD)


class TestVersionMarkers(unittest.TestCase):
    def test_rejects_other_versions(self):
        for candidate in ["Song (Live)", "Song (Karaoke Version)", "Song - Sped Up", "Nightcore - Song", "Song (8D Audio)", "Song (Acoustic)", "Song (Clean)"]:
            self.assertFalse(_matcher.version_ok("Song", candidate), candidate)

    def test_accepts_same_version(self):
        self.assertTrue(_matcher.version_ok("Song", "Song"))
        self.assertTrue(_matcher.version_ok("Song (Live)", "Song (Live at Wembley)"))
        self.assertTrue(_matcher.version_ok("Song Live at Leeds", "Song (Live)"))  # album name carries "Live"
        self.assertTrue(_matcher.version_ok("Clean", "Clean"))

    def test_whole_words_only(self):
        for title in ["Alive", "Oliver's Army", "Cleaning Out My Closet", "Discover", "Coverage"]:
            self.assertTrue(_matcher.version_ok(title, title), title)
        self.assertTrue(_matcher.version_ok("Stayin' Alive", "Stayin' Alive (Remastered)"))


class TestLength(unittest.TestCase):
    def test_duration_parsing(self):
        self.assertEqual(_matcher.duration_seconds("3:45"), 225.0)
        self.assertEqual(_matcher.duration_seconds("1:02:03"), 3723.0)
        self.assertEqual(_matcher.duration_seconds(200), 200.0)
        self.assertIsNone(_matcher.duration_seconds(None))
        self.assertIsNone(_matcher.duration_seconds("LIVE"))
        self.assertIsNone(_matcher.duration_seconds(0))

    def test_tolerance(self):
        self.assertFalse(_matcher.length_ok(200000, 209, 8))
        self.assertTrue(_matcher.length_ok(200000, 208, 8))
        self.assertTrue(_matcher.length_ok(200000, 214, 15))
        self.assertTrue(_matcher.length_ok(0, 400, 8))  # Lidarr has no length
        self.assertTrue(_matcher.length_ok(200000, None, 8))  # candidate has no length


class TestAlbumMatcherB1(unittest.TestCase):
    def test_single_artist_youtube_album(self):
        results = [{"type": "Album", "title": "Dove", "artists": [{"name": "Belly", "id": "x"}], "browseId": "b"}]
        self.assertIsNotNone(_matcher.album_matcher(90, "Belly", "Dove", "belly", "dove", results))

    def test_bandcamp_adapter_shape(self):
        results = [{"type": "Album", "title": "Dove", "artists": [{"name": "Belly"}], "url": "https://belly.bandcamp.com/album/dove"}]
        self.assertIsNotNone(_matcher.album_matcher(90, "Belly", "Dove", "belly", "dove", results))


def _missing_track(title="Song", duration_ms=200000):
    return {"artist": "Artist", "track_title": title, "album_name": "Album", "duration_ms": duration_ms, "link": "", "title_of_link": "", "link_source": "",
            "track_number": 1, "absolute_track_number": 1, "track_id": 1, "recording_id": ""}


class TestStrictWiring(unittest.TestCase):
    def setUp(self):
        self.h = LidaTube.data_handler
        self.h.strict_matching = True
        self.h.minimum_match_ratio = 90
        self.h.fallback_to_top_result = True
        self.h.ytdlp_stop_event.clear()

    def test_filter_drops_live_and_wrong_length(self):
        results = [
            {"title": "Song (Live)", "duration_seconds": 200},
            {"title": "Song", "duration_seconds": 260},
            {"title": "Song", "duration_seconds": 203},
        ]
        kept = self.h._strict_filter(_missing_track(), results, LidaTube.STRICT_TOLERANCE_SECONDS)
        self.assertEqual(kept, [results[2]])

    def test_filter_off(self):
        self.h.strict_matching = False
        results = [{"title": "Song (Live)", "duration_seconds": 200}]
        self.assertEqual(self.h._strict_filter(_missing_track(), results, 8), results)

    def test_top_result_fallback_skips_rejected(self):
        live = {"resultType": "song", "title": "Song (Live)", "videoId": "LIVE", "duration_seconds": 200, "artists": [{"name": "Someone Else"}]}
        studio = {"resultType": "song", "title": "Different", "videoId": "STUDIO", "duration_seconds": 201, "artists": [{"name": "Someone Else"}]}
        album = {"artist": "Artist", "album_name": "Album", "missing_tracks": [_missing_track()]}
        fake = mock.MagicMock()
        fake.search.return_value = [live, studio]
        with mock.patch.object(LidaTube, "YTMusic", return_value=fake):
            self.h._get_song_links(album, "Artist", "artist")
        self.assertEqual(album["missing_tracks"][0]["link"], "https://www.youtube.com/watch?v=STUDIO")


class TestSearchBackoff(unittest.TestCase):
    def setUp(self):
        self.h = LidaTube.data_handler
        self.h.ytdlp_stop_event.clear()
        self.h.fallback_to_top_result = False
        self.h.strict_matching = True
        self.h.youtube_backoff = _backoff.BackoffSession(self.h.ytdlp_stop_event, self.h.general_logger, "YouTube is blocking LidaTube")
        self.h.youtube_backoff.INITIAL_WAIT = 0.01
        self.h.youtube_backoff.MAX_WAIT = 0.02

    def tearDown(self):
        self.h.ytdlp_stop_event.clear()

    def test_429_in_search_waits_and_retries(self):
        good = {"resultType": "song", "title": "Song", "videoId": "OK", "duration_seconds": 200, "artists": [{"name": "Artist"}]}
        fake = mock.MagicMock()
        fake.search.side_effect = [Exception("Server returned HTTP 429: Too Many Requests.\nx"), [good]]
        album = {"artist": "Artist", "album_name": "Album", "missing_tracks": [_missing_track()]}
        with mock.patch.object(LidaTube, "YTMusic", return_value=fake):
            self.h._get_song_links(album, "Artist", "artist")
        self.assertEqual(fake.search.call_count, 2)
        self.assertEqual(album["missing_tracks"][0]["link"], "https://www.youtube.com/watch?v=OK")

    def test_exhausted_propagates_out_of_search_stage(self):
        fake = mock.MagicMock()
        fake.search.side_effect = Exception("HTTP Error 429: Too Many Requests")
        album = {"artist": "Artist", "album_name": "Album", "missing_tracks": [_missing_track()]}
        with mock.patch.object(LidaTube, "YTMusic", return_value=fake):
            with self.assertRaises(_backoff.BackoffExhausted):
                self.h._get_song_links(album, "Artist", "artist")
        self.assertEqual(fake.search.call_count, 6)  # 1 try + 5 retries after waits

    def test_exhausted_stops_session_with_toast(self):
        album = {"artist": "Artist", "album_name": "Album", "missing_tracks": [], "track_count": 0, "missing_count": 0, "status": ""}
        with mock.patch.object(self.h, "_link_finder", side_effect=_backoff.BackoffExhausted("x")), \
                mock.patch.object(LidaTube.socketio, "emit") as emit:
            self.h.find_link_and_download(album)
        self.assertTrue(self.h.ytdlp_stop_event.is_set())
        self.assertEqual(album["status"], "Stopped: YouTube is blocking")
        toasts = [c for c in emit.call_args_list if c.args[0] == "new_toast_msg"]
        self.assertTrue(any("cookies file" in c.args[1]["message"] for c in toasts))

    def test_stop_during_wait(self):
        self.h.youtube_backoff.INITIAL_WAIT = 30
        fake = mock.MagicMock()
        fake.search.side_effect = Exception("HTTP Error 429: Too Many Requests")
        album = {"artist": "Artist", "album_name": "Album", "missing_tracks": [_missing_track()]}
        threading.Timer(0.05, self.h.ytdlp_stop_event.set).start()
        with mock.patch.object(LidaTube, "YTMusic", return_value=fake):
            with self.assertRaises(_backoff.BackoffStopped):
                self.h._get_song_links(album, "Artist", "artist")

    def test_other_errors_still_logged_not_raised(self):
        fake = mock.MagicMock()
        fake.search.side_effect = ValueError("something else")
        album = {"artist": "Artist", "album_name": "Album", "missing_tracks": [_missing_track()]}
        with mock.patch.object(LidaTube, "YTMusic", return_value=fake):
            self.h._get_song_links(album, "Artist", "artist")  # no exception
        self.assertEqual(album["missing_tracks"][0]["link"], "")


if __name__ == "__main__":
    unittest.main()
