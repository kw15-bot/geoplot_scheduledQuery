"""2026-12-10: Chrome の拡張機能(weibo-cookie-ext/)→ weibo_cookie_push.py → 収集(news_collect)の受け渡し。"""
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import data_crypt  # noqa: E402
import news_collect as N  # noqa: E402
import weibo_cookie_push as P  # noqa: E402
import webpush as W  # noqa: E402

FX = ROOT / "dev" / "news_fixtures"
KEY = "test-key-not-real"
NOW = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.timezone.utc)


def box(d):
    b = data_crypt.encrypt_bytes(json.dumps(d).encode(), KEY)
    return b.decode() if isinstance(b, bytes) else b


class T(unittest.TestCase):
    def setUp(self):
        self.wb = json.loads((FX / "weibo_mymblog.json").read_text(encoding="utf-8"))

    def ok_get(self, url, jar):
        jar.update(["SUB=renewed; path=/; domain=.weibo.com"])
        return self.wb

    def test_receive(self):
        b = box({"cookie": "SUB=abc; SUBP=x", "sent_at": "2026-12-10T11:59:00Z", "sub_expires": "2027-12-10T00:00:00Z"})
        out = P.receive(b, KEY, "SUB=secret", now=NOW, get=self.ok_get)
        self.assertTrue(out["pushed"])
        self.assertIn("SUB=renewed", out["cookie"])
        self.assertEqual(out["since"], "2026-12-10T11:59:00+00:00")
        self.assertEqual(len(out["push_id"]), 12)
        with self.assertRaisesRegex(ValueError, "パスワード"):
            P.receive(b, "wrong", "SUB=secret", now=NOW, get=self.ok_get)
        with self.assertRaisesRegex(ValueError, "SUB"):
            P.receive(box({"cookie": "SUBP=x", "sent_at": "2026-12-10T11:59:00Z"}), KEY, "", now=NOW, get=self.ok_get)
        with self.assertRaisesRegex(ValueError, "古い"):
            P.receive(box({"cookie": "SUB=a", "sent_at": "2026-12-08T11:59:00Z"}), KEY, "", now=NOW, get=self.ok_get)
        def deny(url, jar):
            raise N.WeiboAuthError("ログインが必要(ok=-100)")
        with self.assertRaisesRegex(ValueError, "ログインできない"):
            P.receive(b, KEY, "", now=NOW, get=deny)

    def test_collector_uses_pushed_cookie(self):
        old = os.environ.get("WEIBO_COOKIE")
        os.environ["WEIBO_COOKIE"] = "SUB=secret"
        acc = N.WEIBO_ACCOUNTS
        N.WEIBO_ACCOUNTS = acc[:1]
        used = []
        def factory(jar):
            def get(url):
                used.append(jar.header())
                return self.wb
            return get
        try:
            with tempfile.TemporaryDirectory() as d:
                path = Path(d) / "c.json"
                b = box({"cookie": "SUB=pushed1", "sent_at": "2026-12-10T11:59:00Z"})
                out = P.receive(b, KEY, "SUB=secret", now=NOW, get=lambda u, j: self.wb)
                path.write_text(json.dumps(out))
                state = {"sources": {}, "items": []}
                _, err = N.collect_weibo_refreshing(state, "2026-12-10T12:10:00+00:00", path=path, get_factory=factory)
                self.assertIsNone(err)
                self.assertIn("SUB=pushed1", used[0])
                w = state["sources"]["weibo"]
                self.assertEqual(w["cookie_key"], "p" + out["push_id"])
                self.assertEqual(w["cookie_since"], "2026-12-10T11:59:00+00:00")   # 日数は送った時刻から
                self.assertTrue(w["cookie_pushed"])
                saved = json.loads(path.read_text())
                self.assertTrue(saved["pushed"])                                    # 書き直しても印は残る
                self.assertEqual(saved["push_id"], out["push_id"])
                # 通知の文言は拡張機能向け
                r = W.weibo_cookie_reminder({"sources": {"weibo": dict(w)}}, {}, NOW + dt.timedelta(days=6, hours=1))
                self.assertIn("拡張機能から6日", r["title"])
        finally:
            N.WEIBO_ACCOUNTS = acc
            if old is None:
                os.environ.pop("WEIBO_COOKIE", None)
            else:
                os.environ["WEIBO_COOKIE"] = old

    @unittest.skipUnless(shutil.which("node"), "node が無い")
    def test_extension_box_opens_in_python(self):
        """拡張機能(background.js)の seal で作った箱を data_crypt.py で開ける。"""
        js = (ROOT / "weibo-cookie-ext" / "background.js").read_text(encoding="utf-8")
        head = js.split("async function readCookies")[0]
        script = head + """
(async () => { const raw = await deriveRaw(process.argv[1]);
  process.stdout.write(await seal(JSON.stringify({cookie:'SUB=js'}), raw)); })();"""
        out = subprocess.run(["node", "-e", script, KEY], capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(data_crypt.decrypt_bytes(out.stdout.encode(), KEY))["cookie"], "SUB=js")


if __name__ == "__main__":
    unittest.main()
