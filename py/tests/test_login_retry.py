import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from app import core, nasmove

FIRST, SECOND = core.ANISETTE_SERVERS


class LoginRetryTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)
        p = mock.patch.object(core, "plume_dir", lambda: self.dir)
        p.start()
        self.addCleanup(p.stop)

    def login(self, results, local=False):
        """results：每次 plumesign 的结果；ok / mismatch / anisette / other，加 +2fa = 期间问过验证码"""
        calls, left = [], list(results)

        class Fake:
            def __init__(self, on_line):
                self.extra_env = {}

            def run(self, args, ask_2fa=None):
                e = self.extra_env
                calls.append((e["ONEDUO_ANISETTE_URL"], e["ONEDUO_ANISETTE_RESET"] == "1"))
                assert e["ONEDUO_ANISETTE_LEGACY"] == ""
                r = left.pop(0)
                if r.endswith("+2fa"):
                    ask_2fa("device", [])
                    r = r[:-4]
                if r != "ok":
                    core._LAST_FAIL[0] = "" if r == "other" else r
                    raise core.SignError(r)

        err = None
        with mock.patch.object(core, "PlumeRunner", Fake), mock.patch.object(core, "adi_path", lambda: Path("adi") if local else None):
            try:
                core.login("a@example.com", "x", lambda s: None, lambda k, p: "123456")
            except core.SignError as e:
                err = str(e)
        f = self.dir / "anisette.json"
        return calls, err, json.loads(f.read_text())["url"] if f.exists() else None

    def test_success(self):
        self.assertEqual(self.login(["ok"]), ([(FIRST, False)], None, FIRST))

    def test_mismatch_uses_new_identity_on_same_server(self):
        self.assertEqual(self.login(["mismatch", "ok"]), ([(FIRST, False), (FIRST, True)], None, FIRST))

    def test_server_down_switches_and_is_remembered(self):
        self.assertEqual(self.login(["anisette", "ok"]), ([(FIRST, False), (SECOND, False)], None, SECOND))
        self.assertEqual(core._session_anisette(), {"ONEDUO_ANISETTE_URL": SECOND})

    def test_gives_up(self):
        n = core.MAX_IDENTITIES
        self.assertEqual(self.login(["mismatch"] * n), ([(FIRST, False)] + [(FIRST, True)] * (n - 1), "mismatch", None))

    def test_many_rejected_identities_then_ok(self):
        calls, err, url = self.login(["mismatch"] * 6 + ["ok"])
        self.assertEqual((len(calls), err, url), (7, None, FIRST))

    def test_server_dies_while_changing_identity(self):
        # 换到另一台后仍然用全新身份，不捡回那台上可能已被拒的旧身份
        self.assertEqual(self.login(["mismatch", "anisette", "ok"]), ([(FIRST, False), (FIRST, True), (SECOND, True)], None, SECOND))

    def test_both_servers_down(self):
        self.assertEqual(self.login(["anisette"] * 2), ([(FIRST, False), (SECOND, False)], "anisette", None))

    def test_wrong_password_not_retried(self):
        self.assertEqual(self.login(["other"]), ([(FIRST, False)], "other", None))

    def test_no_rerun_after_code_was_entered(self):
        self.assertEqual(self.login(["mismatch+2fa"]), ([(FIRST, False)], "mismatch", None))

    def test_local_identity_never_uses_servers(self):
        L = core.LOCAL_ANISETTE
        self.assertEqual(self.login(["ok"], True), ([(L, False)], None, L))
        self.assertEqual(core._session_anisette(), {"ONEDUO_ANISETTE_URL": L})
        self.assertEqual(self.login(["mismatch", "anisette", "ok"], True)[0], [(L, False), (L, True), (L, True)])
        self.assertEqual(self.login(["anisette"] * 2, True)[:2], ([(L, False)] * 2, "anisette"))

    def test_local_component_errors(self):
        for tag, word in (("DOWNLOAD", "下载登录组件"), ("HELPER", "杀毒软件"), ("PROVISION", "登记设备身份")):
            self.assertIn(word, core.friendly(f"Error: Anisette error: Anisette server error: LOCAL_ADI_{tag}: Permission denied (os error 13)"))

    def test_session_env(self):
        self.assertEqual(core._session_anisette(), {})
        a = self.dir / "accounts.json"
        a.write_text(json.dumps({"accounts": {}}))
        self.assertEqual(core._session_anisette(), {})
        a.write_text(json.dumps({"accounts": {"a@example.com": {}}}))
        self.assertEqual(core._session_anisette(), {"ONEDUO_ANISETTE_LEGACY": "1"})
        (self.dir / "anisette.json").write_text("broken")
        self.assertEqual(core._session_anisette(), {"ONEDUO_ANISETTE_LEGACY": "1"})

    def test_nas_bundle_carries_identity(self):
        for n in ("accounts.json", "anisette.json", "state.plist", "state-abc.plist"):
            (self.dir / n).write_text(n)
        with mock.patch.object(nasmove, "_udids", lambda: []), mock.patch.object(core, "data_dir", lambda: self.dir / "none"), \
                mock.patch.object(nasmove.autopilot, "load", lambda: {}):
            raw, summary = nasmove.build_bundle()
        z = zipfile.ZipFile(io.BytesIO(raw))
        names = set(z.namelist())
        self.assertEqual(len(names), len(z.namelist()))
        self.assertEqual(z.read("plume/state.plist"), b"state-abc.plist")   # 旧版 NAS 拿到的是正在用的身份
        self.assertEqual(names, {"plume/accounts.json", "plume/anisette.json", "plume/state.plist", "plume/state-abc.plist"})
        self.assertTrue(summary["apple_id"])

    def test_nas_bundle_leaves_local_login_behind(self):
        (self.dir / "accounts.json").write_text(json.dumps({"accounts": {"a@example.com": {}}}))
        (self.dir / "anisette.json").write_text(json.dumps({"url": core.LOCAL_ANISETTE}))
        for n in ("state.plist", "state-abc.plist", "local-adi.json", "keys/T/key.pem"):
            (self.dir / n).parent.mkdir(parents=True, exist_ok=True)
            (self.dir / n).write_text(n)
        with mock.patch.object(nasmove, "_udids", lambda: []), mock.patch.object(core, "data_dir", lambda: self.dir / "none"), \
                mock.patch.object(nasmove.autopilot, "load", lambda: {}):
            raw, summary = nasmove.build_bundle()
        self.assertEqual(zipfile.ZipFile(io.BytesIO(raw)).namelist(), ["plume/keys/T/key.pem"])
        self.assertEqual((summary["apple_id"], summary["relogin"]), (False, True))

    def test_new_identity_notice_reaches_ui(self):
        line = "retry with new identity"
        self.assertIn(line, Path(core.__file__).read_text("utf-8"))
        self.assertNotIn("PLUME_", line)      # webui 的 on_line 会丢掉带 PLUME_ 的行
        self.assertIn("换新的", core.progress_text(line))

    def test_messages(self):
        self.assertIn("-29004", core.friendly("Error: Authentication SRP error -29004: This action could not be completed due to possible environment mismatch."))


if __name__ == "__main__":
    unittest.main()
