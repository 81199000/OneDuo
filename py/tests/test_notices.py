"""统一通知（app/notices.py）：解析、按 App / 版本过滤、已读 / 已弹记录。不联网。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["ONETAP_DATA_DIR"] = tempfile.mkdtemp(prefix="onetap-notice-")

from app import notices  # noqa: E402

FEED = json.dumps({"notices": [
    {"id": "a", "title": "全体", "body": "大家好"},
    {"id": "b", "title": "只给抖多", "body": "x", "apps": ["douduo"]},
    {"id": "c", "title": "一键签旧版", "body": "x", "apps": ["oneduo"], "versions": {"oneduo": "<0.3.4"}},
    {"id": "d", "title": "不弹", "body": "x", "popup": False, "url": "https://v.douyin.com/abc/"},
    {"id": "e", "title": "一键签新版", "body": "x", "versions": {"oneduo": ">=0.3.4"}},
    {"title": "没 id 的丢掉", "body": "x"},
]}, ensure_ascii=False).encode()


class NoticeTests(unittest.TestCase):
    def setUp(self):
        p = notices._store()
        if p.exists():
            p.unlink()

    def test_filter(self):
        items = notices.parse(FEED)
        self.assertEqual(len(items), 5)
        ids = lambda v: "".join(n["id"] for n in items if notices.applies(n, "oneduo", v))
        self.assertEqual(ids("0.3.3"), "acd")
        self.assertEqual(ids("0.3.4"), "ade")
        self.assertEqual(notices.parse(b"bad"), [])
        self.assertTrue(notices.matches(">=0.3 <1.0", "0.3.4"))
        self.assertFalse(notices.matches(">=0.3 <1.0", "1.0.0"))

    def test_popup_once_and_read(self):
        with mock.patch.object(notices.core, "http_get", return_value=FEED):
            s1 = notices.snapshot()
            self.assertEqual(s1["popup"]["id"], s1["items"][0]["id"], "第一次打开弹最新一条")
            s2 = notices.snapshot()
            self.assertNotEqual((s2["popup"] or {}).get("id"), s1["popup"]["id"], "同一条只弹一次")
            self.assertEqual(s2["unread"], len(s2["items"]))
            s3 = notices.mark_read([s1["items"][0]["id"]])
            self.assertEqual(s3["unread"], len(s3["items"]) - 1)
            self.assertIsNone(s3["popup"], "标已读不弹")
            s4 = notices.mark_read(None)
            self.assertEqual(s4["unread"], 0)
            # 不弹的那条（popup=false）永远不当弹窗
            self.assertTrue(all(n["id"] != "d" for n in [s1["popup"], s2["popup"]] if n))

    def test_offline_uses_cache(self):
        with mock.patch.object(notices.core, "http_get", return_value=FEED):
            first = notices.snapshot()
        with mock.patch.object(notices.core, "http_get", side_effect=OSError("offline")):
            off = notices.snapshot()
        self.assertEqual([n["id"] for n in off["items"]], [n["id"] for n in first["items"]])

    def test_not_published_yet(self):
        import urllib.error
        err = urllib.error.HTTPError(notices.URL, 404, "Not Found", {}, None)
        with mock.patch.object(notices.core, "http_get", side_effect=err):
            s = notices.snapshot()
        self.assertEqual(s["items"], [])
        self.assertIsNone(s["popup"])


if __name__ == "__main__":
    unittest.main()
