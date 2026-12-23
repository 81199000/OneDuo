import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from app import core, server


class NasTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)

    def check(self, nas_version):
        api = server.ServerApi.__new__(server.ServerApi)
        got = []
        api.push = lambda ev, d: got.append((ev, d))
        with mock.patch.object(core, "http_get", lambda *a, **k: json.dumps({"version": nas_version})):
            api._check_self_update(None)
            api._check_self_update(None)
        return got

    def test_prompt_follows_nas_version(self):
        self.assertEqual(self.check(core.VERSION), [])
        (ev, d), = self.check("99.0.0")
        self.assertEqual((ev, d["version"], d["nas"], d["url"]), ("self_update", "99.0.0", True, ""))
        self.assertIn("装到 NAS", d["notes"])

    def bundle(self, *names):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            for n in names:
                z.writestr("plume/" + n, n)
        with mock.patch.object(server, "plume_dir", lambda: self.dir), mock.patch.object(server, "lockdown_dir", lambda: self.dir), \
                mock.patch.object(core, "data_dir", lambda: self.dir):
            return server.import_bundle(b.getvalue())

    def test_old_account_clears_server_record(self):
        self.assertTrue(self.bundle("accounts.json", "anisette.json", "state.plist", "state-a.plist")["apple_id"])
        self.assertTrue((self.dir / "anisette.json").exists())
        self.bundle("accounts.json", "state.plist")
        self.assertFalse((self.dir / "anisette.json").exists())


if __name__ == "__main__":
    unittest.main()
