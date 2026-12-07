#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI の結果の知らせ(ai_notify.py)・GITHUB_OUTPUT の summary・点検レポートの AI 欄(2026-12-07)。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ai_notify as N  # noqa: E402
import notam_ai_fix as A  # noqa: E402
import notam_check as K  # noqa: E402
import webpush  # noqa: E402


class AiNotify(unittest.TestCase):
    def test_message(self):
        t = N.message((["A1234/26"], [["A3456/26", "本文に無い座標"]]), (["辽航警423/26"], []))
        self.assertEqual(t.splitlines(), ["NOTAM 直した 1件: A1234/26", "NOTAM 直せず 1件: A3456/26（本文に無い座標）",
                                          "航行警報 直した 1件: 辽航警423/26"])
        self.assertEqual(N.message(([], []), ([], [])), "")       # 何も試していなければ送らない

    def test_summary_output_skips_same(self):
        with tempfile.NamedTemporaryFile("r+", delete=False) as f:
            path = f.name
        os.environ["GITHUB_OUTPUT"] = path
        try:
            A.write_output_summary([("A1/26", "accepted", ""), ("B2/26", "same", ""), ("C3/26", "rejected", "理由")])
            line = Path(path).read_text(encoding="utf-8").strip()
        finally:
            del os.environ["GITHUB_OUTPUT"]
            os.unlink(path)
        self.assertTrue(line.startswith("summary="))
        self.assertEqual(json.loads(line[8:]), {"ok": ["A1/26"], "ng": [["C3/26", "理由"]]})

    def test_ntfy_payload(self):
        sent = {}

        def post(url, data, headers):
            sent.update(json.loads(data))
            return 200
        os.environ["NTFY_TOPIC"] = "t"
        try:
            webpush.send_ntfy({"ntfy_title": "AI 補い", "body": "x", "priority": 3, "tags": ["robot"]}, post=post)
        finally:
            del os.environ["NTFY_TOPIC"]
        self.assertEqual((sent["title"], sent["message"], sent["priority"], sent["tags"]), ("AI 補い", "x", 3, ["robot"]))

    def test_report_section(self):
        lines = K.render_ai([("A1/26", {"status": "accepted", "at": "2026-12-08T01:20:00", "model": "m"}),
                             ("B2/26", {"status": "rejected", "reason": "形が無い", "at": "2026-12-08"}),
                             ("C3/26", {"status": "superseded"})])
        self.assertIn("- A1/26: AI の図形を使用中(2026-12-08、m)", lines)
        self.assertIn("- B2/26: AI でも直せず — 形が無い(2026-12-08)", lines)
        self.assertFalse(any("C3/26" in x for x in lines))
        self.assertEqual(K.render_ai([]), [])


if __name__ == "__main__":
    unittest.main()
