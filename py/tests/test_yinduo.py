"""音多账号登录：地址解析、mDNS 报文解析、二维码渲染、和 mock 服务对一遍接口"""
import base64
import os
import socket
import struct
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import yinduo  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _rr(name, rtype, rdata, cls=0x8001, ttl=120):
    return yinduo._qname(name) + struct.pack("!HHIH", rtype, cls, ttl, len(rdata)) + rdata


class TestBasics(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(yinduo.normalize("10.0.0.5"), "http://10.0.0.5:8899")
        self.assertEqual(yinduo.normalize(" 10.0.0.5:9000 "), "http://10.0.0.5:9000")
        self.assertEqual(yinduo.normalize("http://10.0.0.5:9000/api/info"), "http://10.0.0.5:9000")
        for bad in ("", "https://10.0.0.5", "10.0.0.5:abc", "10.0.0.5:70000"):
            with self.assertRaises(yinduo.YinduoError):
                yinduo.normalize(bad)

    def test_is_yinduo(self):
        self.assertTrue(yinduo.is_yinduo("me.rrmm.pondlab"))
        self.assertTrue(yinduo.is_yinduo("me.rrmm.pondlab.ABCDE12345"))
        self.assertFalse(yinduo.is_yinduo("me.rrmm.pondlabx"))
        self.assertFalse(yinduo.is_yinduo(""))

    def test_qr_png(self):
        uri = yinduo.qr_data_uri("https://example.invalid/x?t=1")
        self.assertTrue(uri.startswith("data:image/png;base64,"))
        self.assertEqual(base64.b64decode(uri.split(",", 1)[1])[:8], b"\x89PNG\r\n\x1a\n")

    def test_mdns_parse(self):
        inst = "音多-测试手机._yinduo-login._tcp.local"
        txt = b"".join(bytes([len(x)]) + x for x in (b"v=1", b"build=95"))
        pkt = struct.pack("!HHHHHH", 0, 0x8400, 0, 1, 0, 3)
        pkt += _rr(yinduo.SERVICE, 12, yinduo._qname(inst), cls=1)
        pkt += _rr(inst, 33, struct.pack("!HHH", 0, 0, 51234) + yinduo._qname("phone.local"))
        pkt += _rr(inst, 16, txt)
        pkt += _rr("phone.local", 1, socket.inet_aton("10.0.0.7"))
        recs = yinduo._parse(pkt)
        self.assertIn((yinduo.SERVICE, 12, inst), recs)
        self.assertIn((inst, 33, (51234, "phone.local")), recs)
        self.assertIn((inst, 16, {"v": "1", "build": "95"}), recs)
        self.assertIn(("phone.local", 1, "10.0.0.7"), recs)


class TestAgainstMock(unittest.TestCase):
    """起 scripts/mock_yinduo_login.py（不做 Bonjour 公布），把每个接口走一遍"""

    @classmethod
    def setUpClass(cls):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        cls.proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "mock_yinduo_login.py"), "--manual", "--no-bonjour",
                                     "--port", str(port), "--lifetime", "60"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        line = cls.proc.stdout.readline()
        cls.base = "http://127.0.0.1:" + line.split("http://", 1)[1].split()[0].rsplit(":", 1)[1]
        for _ in range(50):
            try:
                yinduo.info(cls.base, timeout=1)
                break
            except yinduo.YinduoError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(5)

    def _post(self, path):
        yinduo._call(self.base, path, {})

    def test_flow(self):
        j = yinduo.info(self.base)
        self.assertEqual([p["id"] for p in j["platforms"]], ["qishui", "netease", "qq", "kugou", "bodian"])
        q = yinduo.qr(self.base, "qq", "wechat")
        self.assertTrue(q["image"].startswith("data:image/png;base64,"))
        self.assertEqual(yinduo.poll(self.base, "qq", q["token"])["state"], "waiting")
        self._post("/mock/scan?platform=qq")
        self.assertEqual(yinduo.poll(self.base, "qq", q["token"])["state"], "scanned")
        self._post("/mock/confirm?platform=qq")
        r = yinduo.poll(self.base, "qq", q["token"])
        self.assertEqual((r["state"], r["nickname"]), ("loggedIn", "微信乐迷"))
        k = yinduo.qr(self.base, "kugou")                       # image 字段那条路
        self.assertTrue(k["image"].startswith("data:image/png;base64,"))
        self._post("/mock/expire?platform=kugou")
        self.assertEqual(yinduo.poll(self.base, "kugou", k["token"])["state"], "expired")

    def test_sms(self):
        with self.assertRaises(yinduo.YinduoError) as cm:
            yinduo.sms_send(self.base, "123")
        self.assertEqual(cm.exception.code, 1003)
        self.assertEqual(yinduo.sms_send(self.base, "13800000000")["retry"], 60)
        bad = yinduo.sms_login(self.base, "13800000000", "000000")
        self.assertEqual((bad["state"], bad["code"]), ("error", 1002))
        self.assertEqual(yinduo.sms_login(self.base, "13800000000", "123456")["state"], "loggedIn")

    def test_unreachable(self):
        with self.assertRaises(yinduo.YinduoError) as cm:
            yinduo.info("http://127.0.0.1:1", timeout=1)
        self.assertEqual(cm.exception.code, "network")


if __name__ == "__main__":
    unittest.main()
