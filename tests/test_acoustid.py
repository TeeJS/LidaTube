"""Slice C tests: AcoustID check. Offline: fpcalc and AcoustID are replaced with recorded-shape fakes.

Needs the packages in requirements.txt (run on THS-DELL or in CI, not on the work PC).
Response shapes follow https://acoustid.org/webservice (lookup with meta=recordings).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import requests

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
sys.path.insert(0, SRC)

import _acoustid  # noqa: E402

_TMP = tempfile.mkdtemp(prefix="lidatube-test-")
_CWD = os.getcwd()
os.chdir(_TMP)
import LidaTube  # noqa: E402
import _backoff  # noqa: E402

os.chdir(_CWD)

_NETWORK_GUARD = mock.patch("requests.sessions.Session.request", side_effect=RuntimeError("network blocked in tests"))


def setUpModule():
    # Any request a test forgets to fake fails loudly instead of reaching the internet.
    _NETWORK_GUARD.start()


def tearDownModule():
    _NETWORK_GUARD.stop()


MBID = "8f3471b5-7e6a-48da-86a9-c1c07a0f47ae"
OTHER_MBID = "11111111-2222-3333-4444-555555555555"


def _recording(mbid, title, artist):
    return {"id": mbid, "title": title, "artists": [{"id": "a", "name": artist}]}


def _ok(results):
    return {"status": "ok", "results": results}


class FakeResponse:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error", response=self)


class TestVerdict(unittest.TestCase):
    def test_pass_on_recording_id(self):
        results = [{"score": 0.5, "recordings": [_recording(MBID, "Anything", "Anyone")]}]
        self.assertEqual(_acoustid.verdict(results, MBID, "Mine", "Belly"), _acoustid.PASS)

    def test_pass_on_title_and_artist(self):
        results = [{"score": 0.93, "recordings": [_recording(OTHER_MBID, "Mine", "Belly")]}]
        self.assertEqual(_acoustid.verdict(results, MBID, "Mine", "Belly"), _acoustid.PASS)

    def test_reject_confident_wrong_song(self):
        results = [{"score": 0.95, "recordings": [_recording(OTHER_MBID, "Never Gonna Give You Up", "Rick Astley")]}]
        self.assertEqual(_acoustid.verdict(results, MBID, "Mine", "Belly"), _acoustid.REJECT)

    def test_reject_right_title_wrong_artist(self):
        results = [{"score": 0.95, "recordings": [_recording(OTHER_MBID, "Mine", "Taylor Swift")]}]
        self.assertEqual(_acoustid.verdict(results, MBID, "Mine", "Belly"), _acoustid.REJECT)

    def test_unverified_when_empty(self):
        self.assertEqual(_acoustid.verdict([], MBID, "Mine", "Belly"), _acoustid.UNVERIFIED)

    def test_unverified_on_low_score(self):
        results = [{"score": 0.4, "recordings": [_recording(OTHER_MBID, "Something Else", "Someone")]}]
        self.assertEqual(_acoustid.verdict(results, MBID, "Mine", "Belly"), _acoustid.UNVERIFIED)

    def test_unverified_when_match_has_no_recordings(self):
        results = [{"score": 0.99, "id": "fp-only"}]
        self.assertEqual(_acoustid.verdict(results, MBID, "Mine", "Belly"), _acoustid.UNVERIFIED)


class TestClient(unittest.TestCase):
    def test_keys_in_post_body_not_url(self):
        post = mock.MagicMock(return_value=FakeResponse(_ok([])))
        _acoustid.Client("APPKEY", "USERKEY", post=post).lookup(200, "FP")
        url = post.call_args.args[0]
        data = post.call_args.kwargs["data"]
        self.assertEqual(url, _acoustid.LOOKUP_URL)
        self.assertNotIn("APPKEY", url)
        self.assertNotIn("USERKEY", url)
        self.assertEqual((data["client"], data["user"], data["meta"]), ("APPKEY", "USERKEY", "recordings"))

    def test_error_21_user_key_required(self):
        post = mock.MagicMock(return_value=FakeResponse({"status": "error", "error": {"code": 21, "message": "user_key_required"}}, 400))
        with self.assertRaises(_acoustid.UserKeyRequired):
            _acoustid.Client("A", "", post=post).lookup(200, "FP")

    def test_429_is_seen_by_backoff(self):
        post = mock.MagicMock(return_value=FakeResponse({"status": "error", "error": {"code": 14}}, 429))
        with self.assertRaises(requests.HTTPError) as ctx:
            _acoustid.Client("A", "U", post=post).lookup(200, "FP")
        session = _backoff.BackoffSession(mock.MagicMock())
        self.assertTrue(session.is_rate_limit_error(ctx.exception))

    def test_throttle_three_per_second(self):
        post = mock.MagicMock(return_value=FakeResponse(_ok([])))
        client = _acoustid.Client("A", "U", post=post)
        with mock.patch.object(_acoustid.time, "sleep") as sleep:
            client.lookup(200, "FP")
            client.lookup(200, "FP")
        self.assertTrue(sleep.called)
        self.assertGreater(sleep.call_args.args[0], 0.2)

    def test_throttle_shared_across_clients(self):
        post = mock.MagicMock(return_value=FakeResponse(_ok([])))
        with mock.patch.object(_acoustid.time, "sleep") as sleep:
            _acoustid.Client("A", "U", post=post).lookup(200, "FP")
            _acoustid.Client("A", "U", post=post).lookup(200, "FP")
        self.assertTrue(sleep.called)


class TestFingerprint(unittest.TestCase):
    def test_runs_fpcalc_with_argument_list(self):
        out = subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps({"duration": 201.4, "fingerprint": "AQAA"}))
        with mock.patch.object(_acoustid.subprocess, "run", return_value=out) as run:
            self.assertEqual(_acoustid.fingerprint("/x/song; rm -rf.mp3"), (201, "AQAA"))
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["fpcalc", "-json", "/x/song; rm -rf.mp3"])
        self.assertNotIn("shell", kwargs)

    def test_missing_fpcalc(self):
        with mock.patch.object(_acoustid.subprocess, "run", side_effect=FileNotFoundError()):
            with self.assertRaises(_acoustid.AcoustIDError):
                _acoustid.fingerprint("x.mp3")


class TestDataHandlerCheck(unittest.TestCase):
    def setUp(self):
        self.h = LidaTube.data_handler
        self.h.acoustid_app_key = "APPKEY"
        self.h.acoustid_user_key = "USERKEY"
        self.h.ytdlp_stop_event.clear()
        self.h.rejected_links = {}
        self.h.rejected_links_file = os.path.join(tempfile.mkdtemp(), "rejected_links.json")
        self.h.acoustid_backoff = _backoff.BackoffSession(self.h.ytdlp_stop_event, self.h.general_logger, "AcoustID is refusing lookups")
        self.h.acoustid_backoff.INITIAL_WAIT = 0.01
        self.h.acoustid_backoff.MAX_WAIT = 0.02
        fd, self.path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        self.song = {"track_title": "Mine", "track_id": 42, "recording_id": MBID, "link": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "link_source": "youtube"}
        self.album = {"artist": "Belly", "album_name": "Dove"}

    def tearDown(self):
        if os.path.exists(self.path):
            os.remove(self.path)

    def _run(self, response):
        with mock.patch.object(_acoustid, "fingerprint", return_value=(200, "FP")), \
                mock.patch.object(_acoustid.requests, "post", return_value=response) as post:
            return self.h._acoustid_check(self.song, self.album, self.path), post

    def test_off_without_both_keys(self):
        self.h.acoustid_user_key = ""
        with mock.patch.object(_acoustid, "fingerprint") as fp:
            self.assertEqual(self.h._acoustid_check(self.song, self.album, self.path), _acoustid.UNVERIFIED)
        fp.assert_not_called()

    def test_pass_keeps_file(self):
        result, _ = self._run(FakeResponse(_ok([{"score": 0.9, "recordings": [_recording(MBID, "Mine", "Belly")]}])))
        self.assertEqual(result, _acoustid.PASS)
        self.assertTrue(os.path.exists(self.path))

    def test_reject_deletes_remembers_and_skips_next_time(self):
        wrong = FakeResponse(_ok([{"score": 0.97, "recordings": [_recording(OTHER_MBID, "Never Gonna Give You Up", "Rick Astley")]}]))
        result, _ = self._run(wrong)
        self.assertEqual(result, _acoustid.REJECT)
        self.assertFalse(os.path.exists(self.path))
        with open(self.h.rejected_links_file) as f:
            self.assertEqual(json.load(f), {"42": ["youtube:dQw4w9WgXcQ"]})
        # every search stage skips it, even with Strict matching off
        self.h.strict_matching = False
        missing = {"track_id": 42, "track_title": "Mine", "artist": "Belly", "album_name": "Dove", "duration_ms": 0}
        results = [{"title": "Mine", "videoId": "dQw4w9WgXcQ"}, {"title": "Mine", "videoId": "AAAAAAAAAAA"}]
        kept = self.h._strict_filter(missing, results, 8)
        self.assertEqual([r["videoId"] for r in kept], ["AAAAAAAAAAA"])
        self.assertFalse(self.h._strict_ok(missing, "Mine", None, 8, "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=1"))

    def test_unverified_on_empty_and_on_failure(self):
        result, _ = self._run(FakeResponse(_ok([])))
        self.assertEqual(result, _acoustid.UNVERIFIED)
        result, _ = self._run(FakeResponse(ValueError("not json"), 502))
        self.assertEqual(result, _acoustid.UNVERIFIED)
        self.assertTrue(os.path.exists(self.path))

    def test_error_21_keeps_file_and_logs_plainly(self):
        with self.assertLogs(self.h.general_logger, level="ERROR") as logs:
            result, _ = self._run(FakeResponse({"status": "error", "error": {"code": 21, "message": "user_key_required"}}, 400))
        self.assertEqual(result, _acoustid.UNVERIFIED)
        self.assertTrue(any("AcoustID needs a User key" in line for line in logs.output))
        self.assertTrue(os.path.exists(self.path))

    def test_429_backs_off_then_gives_up_unverified_without_stopping_run(self):
        result, post = self._run(FakeResponse({"status": "error", "error": {"code": 14}}, 429))
        self.assertEqual(result, _acoustid.UNVERIFIED)
        self.assertEqual(post.call_count, 6)
        self.assertFalse(self.h.ytdlp_stop_event.is_set())
        self.assertTrue(os.path.exists(self.path))

    def test_keys_never_logged(self):
        with self.assertLogs(self.h.general_logger, level="WARNING") as logs:
            self._run(FakeResponse(_ok([{"score": 0.97, "recordings": [_recording(OTHER_MBID, "Other", "Other")]}])))
            self._run(FakeResponse(ValueError("boom"), 500))
        self.assertFalse(any("APPKEY" in line or "USERKEY" in line for line in logs.output))

    def test_settings_masked_and_blank_keeps(self):
        # load_settings replies to request.sid, so drive it through a real Socket.IO test client.
        client = LidaTube.socketio.test_client(LidaTube.app)
        client.emit("load_settings")
        events = [e for e in client.get_received() if e["name"] == "settings_loaded"]
        client.disconnect()
        self.assertEqual(len(events), 1)
        sent = events[0]["args"][0]
        self.assertNotIn("APPKEY", json.dumps(sent))
        self.assertNotIn("USERKEY", json.dumps(sent))
        self.assertEqual(sent["acoustid_app_key"], LidaTube.SECRET_MASK)
        self.assertEqual(sent["acoustid_user_key"], LidaTube.SECRET_MASK)
        base = {"lidarr_address": self.h.lidarr_address, "lidarr_api_key": self.h.lidarr_api_key, "sleep_interval": 0, "minimum_match_ratio": 90, "sync_schedule": ""}
        self.h.update_settings({**base, "acoustid_app_key": "", "acoustid_user_key": LidaTube.SECRET_MASK})
        self.assertEqual((self.h.acoustid_app_key, self.h.acoustid_user_key), ("APPKEY", "USERKEY"))
        self.h.update_settings({**base, "acoustid_app_key": "NEWAPP", "acoustid_user_key": "NEWUSER"})
        self.assertEqual((self.h.acoustid_app_key, self.h.acoustid_user_key), ("NEWAPP", "NEWUSER"))

    def test_network_guard_is_active(self):
        with self.assertRaises(RuntimeError):
            requests.post(_acoustid.LOOKUP_URL, data={})

    def test_status_summary_counts_rejects(self):
        self.assertEqual(self.h._source_summary({"youtube": 9, "bandcamp": 1}, 1), " (YouTube 9, Bandcamp 1, rejected 1)")
        self.assertEqual(self.h._source_summary({"youtube": 0, "bandcamp": 0}, 0), "")


if __name__ == "__main__":
    unittest.main()
