import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from app import autopilot, certs, core, webui

PHONE = "+8613800000000"
MAIL = "a@example.com"
DAY = 86400


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)
        for name in ("plume_dir", "data_dir"):
            p = mock.patch.object(core, name, lambda: self.dir)
            p.start()
            self.addCleanup(p.stop)

    def accounts(self, ids, selected):
        (self.dir / "accounts.json").write_text(json.dumps(
            {"selected_account": selected, "accounts": {i: {"email": i} for i in ids}}), "utf-8")


class SavedAccountsTests(Base):
    def test_mail_and_phone(self):
        for ids, sel, want in (([MAIL], MAIL, [MAIL]), ([PHONE], PHONE, [PHONE]),
                               ([MAIL, PHONE], PHONE, [PHONE, MAIL]), ([PHONE, MAIL], MAIL, [MAIL, PHONE]),
                               ([MAIL], None, [MAIL]), ([], None, [])):
            self.accounts(ids, sel)
            self.assertEqual(core.saved_accounts(), want)

    def test_missing_or_broken_file(self):
        self.assertEqual(core.saved_accounts(), [])
        for text in ("", "broken", "[]", "null", '{"accounts": 1}', '{"accounts": null}'):
            (self.dir / "accounts.json").write_text(text, "utf-8")
            self.assertEqual(core.saved_accounts(), [], text)


class RenewNowTests(Base):
    def setUp(self):
        super().setUp()
        self.exp = time.time() + 6 * DAY
        self.app = mock.Mock(id="x", local_path="", latest_version="1.0", asset_url="u", source_id="s", bundle_id="b")
        self.app.name = "X"
        self.lock = threading.Lock()
        self.pilot = autopilot.Autopilot(lambda: {"x": self.app}, self.lock, lambda *a: None)
        self.pilot._last_update_check = time.time()

    def save(self, **extra):
        autopilot._save({"u|x": {"udid": "u", "device": "d", "app_id": "x", "name": "X", "version": "1.0",
                                 "sign_mode": certs.APPLE_ID, "signed_at": self.exp - 7 * DAY, "expires_at": self.exp,
                                 "auto": True, "last_error": "", "last_try": 0, **extra}})

    def rec(self):
        return autopilot.load()["u|x"]

    def tick(self, sign=None, state="ok"):
        sign = sign or mock.Mock()
        dev = mock.Mock(udid="u", model="USB")
        dev.name = "d"
        with mock.patch.object(core, "list_devices", lambda: [dev]), mock.patch.object(core, "session_state", lambda: state), \
                mock.patch.object(core, "download_ipa", lambda *a: Path("x.ipa")), \
                mock.patch.object(core, "sign_and_install", sign), mock.patch.object(autopilot, "log"):
            self.pilot._tick()
        return sign

    def test_not_due_without_request(self):
        self.save()
        self.accounts([PHONE], PHONE)
        self.tick().assert_not_called()

    def test_phone_account_renews(self):
        self.save()
        self.accounts([PHONE], PHONE)
        self.assertEqual(autopilot.request_renew(), 1)
        self.tick().assert_called_once()
        r = self.rec()
        self.assertGreater(r["expires_at"], time.time() + 6.9 * DAY)
        self.assertNotIn("renew_now", r)
        self.tick().assert_not_called()

    def test_failure_keeps_expiry(self):
        self.save()
        for ids, sel, state, msg in (([], None, "ok", "还没登录"), ([PHONE], PHONE, "expired", "已失效"), ([PHONE], PHONE, "offline", "不用重新登录")):
            self.accounts(ids, sel)
            autopilot.request_renew()
            self.tick(state=state).assert_not_called()
            r = self.rec()
            self.assertEqual(r["expires_at"], self.exp)
            self.assertIn(msg, r["last_error"])
        self.assertEqual(self.pilot._due(), [])          # 半小时内不重试
        with mock.patch.object(autopilot, "RETRY_AFTER", 0):
            self.assertEqual(len(self.pilot._due()), 1)  # 之后接着试

    def test_skips_cert_and_disabled(self):
        for extra in ({"sign_mode": "c-1"}, {"auto": False}):
            self.save(**extra)
            self.assertEqual(autopilot.request_renew(), 0)
            self.assertEqual(self.pilot._due(), [])
            self.assertEqual(self.rec()["expires_at"], self.exp)

    def test_button(self):
        api = webui.Api.__new__(webui.Api)
        api._pilot, api.push, api.push_installs = mock.Mock(), mock.Mock(), mock.Mock()
        self.save()
        api.renew_now()
        api.push.assert_not_called()
        api._pilot.poke.assert_called_once()
        self.assertTrue(self.rec()["renew_now"])
        self.assertEqual(self.rec()["expires_at"], self.exp)
        self.save(sign_mode="c-1")
        api.renew_now()
        self.assertEqual(api.push.call_args[0][0], "toast")


if __name__ == "__main__":
    unittest.main()
