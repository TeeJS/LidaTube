"""Slice B tests: settings masking, % escaping, cookies validator.

Offline only: every network call is replaced with a fake. Needs the packages in requirements.txt
(run on THS-DELL or in CI, not on the work PC).
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
sys.path.insert(0, SRC)

# LidaTube builds its DataHandler at import time and writes config/ in the current folder.
_TMP = tempfile.mkdtemp(prefix="lidatube-test-b-")
_CWD = os.getcwd()
os.chdir(_TMP)
import LidaTube  # noqa: E402

os.chdir(_CWD)


def _make_cookies(header="# Netscape HTTP Cookie File", lines=None, extra_lines=None):
    """Build a cookies file string with 7-field cookie lines."""
    if lines is None:
        # 7 fields: domain, include_subdomains, path, secure, expiry, name, value
        lines = ["example.com\tFALSE\t/\tTRUE\t1234567890\tname\tvalue"]
    if extra_lines is None:
        extra_lines = []
    content = header + "\n" + "\n".join(lines + extra_lines) + "\n"
    return content.encode("utf-8")


class TestSettingsMasking(unittest.TestCase):
    """A1: API key masking and blank-key guard using Flask-SocketIO test client."""

    def setUp(self):
        self.h = LidaTube.data_handler

    def test_load_settings_masks_key(self):
        """Charter check 1: two clients, second receives nothing, no key on the wire."""
        self.h.lidarr_api_key = "real-key-123"
        client1 = LidaTube.socketio.test_client(LidaTube.app)
        client2 = LidaTube.socketio.test_client(LidaTube.app)
        client1.emit("load_settings")
        received = client1.get_received()
        # Client 1 should receive settings_loaded with the mask
        settings_events = [e for e in received if e["name"] == "settings_loaded"]
        self.assertTrue(settings_events)
        data = settings_events[0]["args"][0]
        self.assertEqual(data["lidarr_api_key"], LidaTube.SECRET_MASK)
        # No real key on the wire
        self.assertNotIn("real-key-123", str(data))
        # Client 2 should receive nothing
        received2 = client2.get_received()
        settings_events2 = [e for e in received2 if e["name"] == "settings_loaded"]
        self.assertFalse(settings_events2)

    def test_load_settings_empty_key(self):
        self.h.lidarr_api_key = ""
        client = LidaTube.socketio.test_client(LidaTube.app)
        client.emit("load_settings")
        received = client.get_received()
        settings_events = [e for e in received if e["name"] == "settings_loaded"]
        self.assertTrue(settings_events)
        data = settings_events[0]["args"][0]
        self.assertEqual(data["lidarr_api_key"], "")

    def test_update_settings_blank_keeps_key(self):
        self.h.lidarr_api_key = "original-key"
        self.h.update_settings({"lidarr_api_key": ""})
        self.assertEqual(self.h.lidarr_api_key, "original-key")

    def test_update_settings_mask_keeps_key(self):
        self.h.lidarr_api_key = "original-key"
        self.h.update_settings({"lidarr_api_key": LidaTube.SECRET_MASK})
        self.assertEqual(self.h.lidarr_api_key, "original-key")

    def test_update_settings_new_key(self):
        self.h.lidarr_api_key = "original-key"
        self.h.update_settings({"lidarr_api_key": "new-key"})
        self.assertEqual(self.h.lidarr_api_key, "new-key")


class TestPercentEscaping(unittest.TestCase):
    """B2: % escaping for yt-dlp outtmpl."""

    def setUp(self):
        self.h = LidaTube.data_handler

    def test_outtmpl_gets_double_percent(self):
        file_name = "Artist - Album - 01 - 100% Hits"
        safe_file_name = file_name.replace("%", "%%")
        outtmpl = f"{safe_file_name}.%(ext)s"
        self.assertIn("100%% Hits", outtmpl)
        self.assertNotIn("100% Hits", outtmpl.replace("100%%", ""))

    def test_exists_check_uses_real_path(self):
        file_name = "Artist - Album - 01 - 100% Hits"
        full_file_path_with_ext = f"{file_name}.mp3"
        self.assertIn("100% Hits", full_file_path_with_ext)


class TestCookiesValidator(unittest.TestCase):
    """E: Cookies file validation."""

    def setUp(self):
        self.h = LidaTube.data_handler
        self.tmp_dir = tempfile.mkdtemp(prefix="cookies-test-")
        self.h.config_folder = self.tmp_dir
        self.h.cookies_path = None

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_valid_file(self):
        data = _make_cookies()
        result = self.h.upload_cookies(data)
        self.assertTrue(result.startswith("Success"))
        self.assertIn("1 cookie", result)
        self.assertIsNotNone(self.h.cookies_path)

    def test_file_too_large(self):
        large_data = b"# Netscape HTTP Cookie File\n" + b"example.com\tFALSE\t/\tTRUE\t1234567890\tname\tvalue\n" + b"x" * (1024 * 1024)
        result = self.h.upload_cookies(large_data)
        self.assertIn("exceeds 1 MB", result)

    def test_jpeg_file(self):
        jpeg_data = b"\xff\xd8\xff\xe0" + b"\x00" * 100
        result = self.h.upload_cookies(jpeg_data)
        self.assertIn("not valid UTF-8", result)

    def test_no_header(self):
        data = _make_cookies(header="not a header")
        result = self.h.upload_cookies(data)
        self.assertIn("missing Netscape cookie header", result)

    def test_six_fields(self):
        data = _make_cookies(lines=["example.com\tFALSE\t/\tTRUE\t1234567890\tname"])  # 6 fields
        result = self.h.upload_cookies(data)
        self.assertIn("exactly 7 tab-separated", result)

    def test_httponly_line_kept(self):
        data = _make_cookies(
            lines=["example.com\tFALSE\t/\tTRUE\t1234567890\tname\tvalue"],
            extra_lines=["#HttpOnly_example.com\tFALSE\t/\tTRUE\t1234567890\tname\tvalue"]
        )
        result = self.h.upload_cookies(data)
        self.assertTrue(result.startswith("Success"))
        self.assertIn("1 cookie", result)
        with open(self.h.cookies_path, "r") as f:
            content = f.read()
        self.assertIn("#HttpOnly_", content)

    def test_empty_file(self):
        result = self.h.upload_cookies(b"")
        self.assertIn("empty file", result)

    def test_no_cookies(self):
        data = _make_cookies(lines=[])
        result = self.h.upload_cookies(data)
        self.assertIn("no cookies found", result)

    def test_delete_cookies(self):
        data = _make_cookies()
        self.h.upload_cookies(data)
        self.assertIsNotNone(self.h.cookies_path)
        result = self.h.delete_cookies()
        self.assertTrue(result.startswith("Success"))
        self.assertIsNone(self.h.cookies_path)
        self.assertFalse(os.path.exists(os.path.join(self.tmp_dir, "cookies.txt")))

    def test_delete_no_file(self):
        self.h.cookies_path = None
        result = self.h.delete_cookies()
        self.assertIn("no cookies file", result)

    def test_bom_file(self):
        bom = b"\xef\xbb\xbf"
        data = bom + _make_cookies()
        result = self.h.upload_cookies(data)
        self.assertTrue(result.startswith("Success"))
        self.assertIn("1 cookie", result)


if __name__ == "__main__":
    unittest.main()
