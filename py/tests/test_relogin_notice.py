import threading
import unittest
from unittest import mock

from app import certs, core, webui


class ReloginNoticeTests(unittest.TestCase):
    def flow(self, accounts, state):
        """跑到弹登录框为止（用户点取消），返回 need_login 带的说明；没弹返回 None"""
        api = webui.Api.__new__(webui.Api)
        api._login_ready, api._cancel, api._sign_lock = threading.Event(), threading.Event(), threading.Lock()
        api._sign_lock.acquire()
        api._login, got = None, []

        def push(ev, d=None):
            got.append((ev, d))
            if ev == "need_login":
                api._login_ready.set()
        api.push = push
        app = mock.Mock(unsupported="", local_path="", bundle_id="x")
        with mock.patch.object(certs, "mode", lambda: certs.APPLE_ID), mock.patch.object(core, "saved_accounts", lambda: list(accounts)), \
                mock.patch.object(core, "session_state", lambda: state), \
                mock.patch.object(core, "download_ipa", mock.Mock(side_effect=core.SignError("stop"))), \
                mock.patch.object(webui.log, "exception"):
            api._install_flow(app, "udid")
        self.errors = [d for ev, d in got if ev == "error"]
        return next((d["why"] for ev, d in got if ev == "need_login"), None)

    def test_expired_login_says_why(self):
        why = self.flow(["a@example.com"], "expired")
        self.assertIn("a@example.com", why)
        self.assertIn("重新登录", why)

    def test_first_login_has_no_reason(self):
        self.assertEqual(self.flow([], "expired"), "")

    def test_valid_login_is_not_asked_again(self):
        self.assertIsNone(self.flow(["a@example.com"], "ok"))

    def test_offline_does_not_ask_login(self):
        self.assertIsNone(self.flow(["a@example.com"], "offline"))
        self.assertIn("不用重新登录", self.errors[0])


class SessionStateTests(unittest.TestCase):
    def state(self, rc=1, err="", exc=None):
        run = mock.Mock(side_effect=exc) if exc else mock.Mock(return_value=mock.Mock(returncode=rc, stdout="", stderr=err))
        with mock.patch.object(core, "plumesign_path", lambda: "x"), mock.patch.object(core, "plume_env", lambda **k: {}), \
                mock.patch.object(core.subprocess, "run", run), mock.patch.object(core.logging, "getLogger"):
            return core.session_state()

    def test_states(self):
        self.assertEqual(self.state(0), "ok")
        for e in ("Anisette error: Request Error error sending request for url (https://ani.sidestore.io/v3/get_headers)",
                  "Anisette error: Anisette server error: anisette server returned non-JSON (HTTP 502) from https://x: ",
                  "Reqwest error: error sending request for url (https://developerservices2.apple.com/x)",
                  "HTTP request error 503 attempting to connect to https://gsa.apple.com/x"):
            self.assertEqual(self.state(err="Error: " + e), "offline", e)
        for e in ("Developer API error 1100 (HTTP Some(200)): Your session has expired. Please log in. [URL: https://x]", "something else"):
            self.assertEqual(self.state(err="Error: " + e), "expired", e)
        self.assertEqual(self.state(exc=core.subprocess.TimeoutExpired("x", 90)), "offline")


if __name__ == "__main__":
    unittest.main()
