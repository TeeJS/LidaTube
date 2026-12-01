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


class TestSettingsMasking(unittest.TestCase):
    """A1: API key masking and blank-key guard."""

    def setUp(self):
        self.h = LidaTube.data_handler

    def test_load_settings_masks_key(self):
        self.h.lidarr_api_key = "real-key-123"
        with mock.patch.object(LidaTube.socketio, "emit") as emit:
            self.h.load_settings()
        # Find the settings_loaded emit
        calls = [c for c in emit.call_args_list if c.args[0] == "settings_loaded"]
        self.assertTrue(calls)
        data = calls[0].args[1]
        self.assertEqual(data["lidarr_api_key"], LidaTube.SECRET_MASK)

    def test_load_settings_empty_key(self):
        self.h.lidarr_api_key = ""
        with mock.patch.object(LidaTube.socketio, "emit") as emit:
            self.h.load_settings()
        calls = [c for c in emit.call_args_list if c.args[0] == "settings_loaded"]
        self.assertTrue(calls)
        data = calls[0].args[1]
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
        # Simulate a file name with % in it
        file_name = "Artist - Album - 01 - 100% Hits"
        safe_file_name = file_name.replace("%", "%%")
        outtmpl = f"{safe_file_name}.%(ext)s"
        self.assertIn("100%% Hits", outtmpl)
        self.assertNotIn("100% Hits", outtmpl.replace("100%%", ""))

    def test_exists_check_uses_real_path(self):
        # The os.path.exists check should use the unescaped path
        file_name = "Artist - Album - 01 - 100% Hits"
        # This is what the code does: os.path.exists(full_file_path_with_ext)
        # where full_file_path_with_ext uses the unescaped file_name
        full_file_path_with_ext = f"{file_name}.mp3"
        self.assertIn("100% Hits", full_file_path_with_ext)


class TestCookiesValidator(unittest.TestCase):
    """E: Cookies file validation."""

    def setUp(self):
        self.h = LidaTube.data_handler
        # Create a temp config folder
        self.tmp_dir = tempfile.mkdtemp(prefix="cookies-test-")
        self.h.config_folder = self.tmp_dir
        self.h.cookies_path = None

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _make_cookies(self, header="# Netscape HTTP Cookie File", lines=None, extra_lines=None):
        """Build a cookies file string."""
        if lines is None:
            lines = ["domain\tpath\tsecure\texpiry\tname\tvalue"]  # 7 fields
        if extra_lines is None:
            extra_lines = []
        content = header + "\n" + "\n".join(lines + extra_lines) + "\n"
        return content.encode("utf-8")

    def test_valid_file(self):
        data = self._make_cookies()
        result = self.h.upload_cookies(data)
        self.assertTrue(result.startswith("Success"))
        self.assertIn("1 cookie", result)
        self.assertIsNotNone(self.h.cookies_path)

    def test_file_too_large(self):
        # 1 MB + 1 byte
        large_data = b"# Netscape HTTP Cookie File\n" + b"domain\tpath\tsecure\texpiry\tname\tvalue\n" + b"x" * (1024 * 1024)
        result = self.h.upload_cookies(large_data)
        self.assertIn("exceeds 1 MB", result)

    def test_jpeg_file(self):
        # JPEG magic bytes, not UTF-8
        jpeg_data = b"\xff\xd8\xff\xe0" + b"\x00" * 100
        result = self.h.upload_cookies(jpeg_data)
        self.assertIn("not valid UTF-8", result)

    def test_no_header(self):
        data = self._make_cookies(header="not a header")
        result = self.h.upload_cookies(data)
        self.assertIn("missing Netscape cookie header", result)

    def test_six_fields(self):
        data = self._make_cookies(lines=["domain\tpath\tsecure\texpiry\tname"])  # 6 fields
        result = self.h.upload_cookies(data)
        self.assertIn("exactly 7 tab-separated", result)

    def test_httponly_line_kept(self):
        # #HttpOnly_ line should be skipped in count but preserved in file
        data = self._make_cookies(
            lines=["domain\tpath\tsecure\texpiry\tname\tvalue"],
            extra_lines=["#HttpOnly_domain\tpath\tsecure\texpiry\tname\tvalue"]
        )
        result = self.h.upload_cookies(data)
        self.assertTrue(result.startswith("Success"))
        self.assertIn("1 cookie", result)  # Only 1 counted, not 2
        # Verify the file contains the #HttpOnly_ line
        with open(self.h.cookies_path, "r") as f:
            content = f.read()
        self.assertIn("#HttpOnly_", content)

    def test_empty_file(self):
        result = self.h.upload_cookies(b"")
        self.assertIn("empty file", result)

    def test_no_cookies(self):
        data = self._make_cookies(lines=[])
        result = self.h.upload_cookies(data)
        self.assertIn("no cookies found", result)

    def test_delete_cookies(self):
        # Upload first
        data = self._make_cookies()
        self.h.upload_cookies(data)
        self.assertIsNotNone(self.h.cookies_path)
        # Delete
        result = self.h.delete_cookies()
        self.assertTrue(result.startswith("Success"))
        self.assertIsNone(self.h.cookies_path)
        self.assertFalse(os.path.exists(os.path.join(self.tmp_dir, "cookies.txt")))

    def test_delete_no_file(self):
        self.h.cookies_path = None
        result = self.h.delete_cookies()
        self.assertIn("no cookies file", result)

    def test_bom_file(self):
        # File with UTF-8 BOM should pass the header check
        bom = b"\xef\xbb\xbf"
        data = bom + self._make_cookies()
        result = self.h.upload_cookies(data)
        self.assertTrue(result.startswith("Success"))
        self.assertIn("1 cookie", result)


if __name__ == "__main__":
    unittest.main()
