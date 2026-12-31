"""Offline tests. No Playwright, credentials or network access required."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import shenxin_login_v5 as login


class LoginChecks(unittest.TestCase):
    def test_example_is_empty(self):
        data = json.loads((Path(login.__file__).parent / "credentials.example.json").read_text())
        self.assertEqual((data["username"], data["password"]), ("", ""))

    def test_invalid_config(self):
        for data in ["[]", "{}", '{"username":"demo","password":""}']:
            with patch("sys.stdin", io.StringIO(data)), self.assertRaises(ValueError):
                login.read_credentials("-")

    def test_file_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.json"
            path.write_text(json.dumps(dict(username="demo", password="dummy")))
            path.chmod(0o644)
            if login.os.name == "posix":
                with self.assertRaises(ValueError):
                    login.read_credentials(str(path))
            path.chmod(0o600)
            self.assertEqual(login.read_credentials(str(path)).username, "demo")

    def test_login_paths(self):
        self.assertTrue(login.is_campus_login_page(login.PORTAL_HOME + "cas-sso/login"))
        for url in [login.PORTAL_HOME + "self/index", "http://example.org/cas-sso/login",
                    "http://10.10.16.56@example.org/cas-sso/login",
                    "http://10.10.16.56:8080/cas-sso/login"]:
            self.assertFalse(login.is_campus_login_page(url))

    def test_probe_cannot_receive_post(self):
        self.assertFalse(login.browser_request_allowed("http://" + login.PROBE_HOST + "/", "POST", "document"))
        self.assertFalse(login.browser_request_allowed("https://example.org/", "GET", "script"))
