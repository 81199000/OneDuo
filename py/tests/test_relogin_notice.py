import threading
import unittest
from unittest import mock

from app import certs, core, webui


class ReloginNoticeTests(unittest.TestCase):
    def flow(self, accounts, ok):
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
                mock.patch.object(core, "session_ok", lambda: ok), \
                mock.patch.object(core, "download_ipa", mock.Mock(side_effect=core.SignError("stop"))), \
                mock.patch.object(webui.log, "exception"):
            api._install_flow(app, "udid")
        return next((d["why"] for ev, d in got if ev == "need_login"), None)

    def test_expired_login_says_why(self):
        why = self.flow(["a@example.com"], False)
        self.assertIn("a@example.com", why)
        self.assertIn("重新登录", why)

    def test_first_login_has_no_reason(self):
        self.assertEqual(self.flow([], False), "")

    def test_valid_login_is_not_asked_again(self):
        self.assertIsNone(self.flow(["a@example.com"], True))


if __name__ == "__main__":
    unittest.main()
