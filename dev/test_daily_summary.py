#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""日次まとめ(daily_summary.py、2026-12-08): エラー → Qwen の対処 → 結果 の順に並ぶか。"""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import daily_summary as D  # noqa: E402
import msa_check  # noqa: E402
import notam_check  # noqa: E402

NOW = dt.datetime(2026, 12, 8, 2, 0, tzinfo=dt.timezone.utc)
AT = "2026-12-08T01:20:00+00:00"


class DailySummary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.notam, self.msa, self.news = root / "notam_out", root / "msa_out", root / "news_out"
        for d in (self.notam, self.msa, self.news):
            d.mkdir()
        active = {
            "1": {"number": "A1000/26", "type": "N", "ai": {"status": "accepted", "at": AT, "model": "qwen2.5-7b",
                                                            "issues": ["本文に座標 4 個があるのに、多角形になっていない(qline)"],
                                                            "shapes": [{"kind": "polygon", "points": ["3000N12000E"] * 4}]}},
            "2": {"number": "A2000/26", "type": "N", "ai": {"status": "rejected", "at": AT, "reason": "本文に無い座標"}},
            "3": {"number": "A4000/26", "type": "N", "ai": {"status": "accepted", "at": "2026-12-01T01:00:00+00:00"}},
        }
        (self.notam / "state_active.json").write_text(json.dumps(active), encoding="utf-8")
        (self.notam / "notam_cn.geojson").write_text('{"features": []}', encoding="utf-8")
        state = {"u1": {"own_id": "辽航警1/26", "ai": {"status": "accepted", "at": AT, "issues": ["円・円弧・扇形の記述があるのに、その形で描けていない"],
                                                       "shapes": [{"kind": "circle", "center": "38-00N 121-00E", "radius": 5, "unit": "NM"}]}}}
        (self.msa / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (self.msa / "military.geojson").write_text('{"features": []}', encoding="utf-8")
        news = {"items": [], "sources": {"weibo": {"name": "微博", "last_error": "ログインが切れている", "auth_error_at": "2026-12-02",
                                                   "error_since": "2026-12-02T01:30:41+00:00", "last_ok_date": "2026-12-02"}}}
        (self.news / "news.json").write_text(json.dumps(news), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, notam_rows, msa_rows):
        with mock.patch.object(notam_check, "run", return_value=notam_rows), \
             mock.patch.object(msa_check, "run", return_value=msa_rows):
            return D.build(self.notam, self.msa, self.news, NOW)

    def test_order_and_status(self):
        rows = [({"number": "A2000/26", "fir": "ZBPE", "raw_text": "E) X"}, ["本文に座標 3 個があるのに、多角形になっていない(qline)"], None),
                ({"number": "A3000/26", "fir": "ZSHA", "raw_text": "E) Y"}, ["本文に座標 5 個があるのに、多角形になっていない(qline)"], None),
                ({"number": "U2817/26", "fir": "RCAA", "raw_text": "E) Z"}, ["多角形の辺が交差している(頂点の順番の取り違えの可能性)"], None),
                ({"number": "A4333/26", "fir": "RCAA", "raw_text": "E) W"}, [], "台湾の航空路閉鎖")]
        md = self.build(rows, [])
        # 結論が先頭
        self.assertLess(md.index("## 結論"), md.index("## NOTAM"))
        self.assertIn("**エラー 6 件**(NOTAM 4 / 航行警報 1 / 報道 1)", md)
        self.assertIn("Qwen: 直した 2 / 直せず 1 / まだ指摘あり 0 / 未読 1 / 同じ形 0 / 対象外 2", md)
        # NOTAM の並び: 直せず → 未読 → 対象外 → 直した
        order = [md.index(s) for s in ("### ❌ A2000/26", "### ⏳ A3000/26", "### ・ U2817/26", "### ✅ A1000/26")]
        self.assertEqual(order, sorted(order))
        self.assertIn("直せず — 本文に無い座標", md)
        # 直したものは、元のエラーと結果を載せる
        fixed = md[md.index("### ✅ A1000/26"):]
        self.assertIn("エラー: **本文に座標 4 個があるのに", fixed)
        self.assertIn("結果: 多角形 4点", fixed)
        self.assertNotIn("A4000/26", md)                  # 古い AI の修正は載せない
        # 航行警報: 直した円
        self.assertIn("### ✅ 辽航警1/26", md)
        self.assertIn("結果: 円 中心 38-00N 121-00E 半径 5NM", md)
        # 報道は対象外で、対応を書く
        self.assertIn("### ・ 微博", md)
        self.assertIn("対応: PC のブラウザで微博にログインし直して", md)
        # 既知の対応外は参考で、エラーに数えない
        self.assertIn("- A4333/26 RCAA: 台湾の航空路閉鎖", md)
        self.assertIn("人の確認が要るもの: A2000/26、A3000/26、U2817/26、微博", md)

    def test_navwarn_same_and_partial(self):
        state = {"a": {"own_id": "沪航警2/26", "raw_text": "x", "ai": {"status": "same", "at": AT}},
                 "b": {"own_id": "辽航警1/26", "raw_text": "y", "ai": {"status": "accepted", "at": AT}}}
        (self.msa / "state.json").write_text(json.dumps(state), encoding="utf-8")
        issues = {"a": ["本文の座標 4 個に対して、描いた点は 3 個(読み落とし・本文の誤記の可能性)"],
                  "b": ["円・円弧・扇形の記述があるのに、その形で描けていない"]}
        with mock.patch.object(notam_check, "run", return_value=[]), \
             mock.patch.object(msa_check, "run", side_effect=lambda st, g, now: [(st[k], [], v) for k, v in issues.items()]):
            md = D.build(self.notam, self.msa, self.news, NOW)
        self.assertIn("### ⚠️ 辽航警1/26", md)
        self.assertIn("### ➖ 沪航警2/26", md)
        self.assertNotIn("### ✅ 辽航警1/26", md)          # まだ指摘があるので「直した」にはしない

    def test_no_errors(self):
        (self.news / "news.json").write_text('{"items": [], "sources": {}}', encoding="utf-8")
        (self.msa / "state.json").write_text("{}", encoding="utf-8")
        (self.notam / "state_active.json").write_text("{}", encoding="utf-8")
        md = self.build([], [])
        self.assertIn("- **エラーなし**", md)

    def test_missing_data(self):
        (self.msa / "state.json").unlink()
        md = self.build([], [])
        self.assertIn("読めなかったデータ: 航行警報", md)


if __name__ == "__main__":
    unittest.main()
