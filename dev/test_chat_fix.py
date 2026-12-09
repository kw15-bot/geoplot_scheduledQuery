#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会話で警報の描画を直す(chat_fix.py、2026-12-09): 対象の見つけ方・作った数字/座標を弾く・当て方。"""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chat_fix as F  # noqa: E402
import msa_scraper as M  # noqa: E402

TEXT = ("E) AREA AS FLW:\n251059N 1212251E\n251223N 1212408E\n251223N 1212407E\n250942N 1212715E\n250856N 1212506E\n251059N 1212251E")
REC = {"id": "1", "number": "U2817/26", "type": "N", "icao_text": TEXT, "text": TEXT, "geometry_source": "text-polygon",
       "geometry": {"type": "Polygon", "coordinates": [[[121.380833, 25.183056], [121.402222, 25.206389], [121.401944, 25.206389],
                                                        [121.454167, 25.161667], [121.418333, 25.148889], [121.380833, 25.183056]]]}}
FIX = [{"kind": "polygon", "points": ["25-10.98N 121-22.85E", "25-12.38N 121-24.13E", "25-09.70N 121-27.25E", "25-08.93N 121-25.10E"]}]
NAV = {"own_id": "粤航警603/26", "title": "粤航警603/26 北部湾 军事训练", "military": True, "url": "u",
       "raw_text": "北部湾，在以21-15.28N，109-32.68E为圆心，半径6千米的圆形水域进行军事训练。",
       "groups": [M._circle_ring_points(21.254667, 109.544667, 6, "円", 0, 10)]}


class ChatFix(unittest.TestCase):
    def test_find_target(self):
        active, state = {"1": REC}, {"k": NAV}
        self.assertEqual(F.find_target([{"role": "user", "content": "u2817 は?"}], active, state)[1], "1")   # 小文字でもよい
        self.assertIsNone(F.find_target([{"role": "user", "content": "A9999 は?"}], active, state))
        self.assertEqual(F.find_target([{"role": "user", "content": "U2817 がおかしい"}], active, state)[1], "1")
        self.assertEqual(F.find_target([{"role": "user", "content": "粤航警603 を直して"}], active, state)[0], "navwarn")
        # 新しい発言の対象が優先
        msgs = [{"role": "user", "content": "U2817"}, {"role": "assistant", "content": "x"}, {"role": "user", "content": "粤航警603/26 は?"}]
        self.assertEqual(F.find_target(msgs, active, state)[0], "navwarn")

    def test_fmt_and_parse(self):
        p = F.parse_points(F.fmt_pt(25.183056, 121.380833))[0]
        self.assertAlmostEqual(p[0], 25.183056, places=3)
        self.assertAlmostEqual(p[1], 121.380833, places=3)

    def test_propose_and_apply_notam(self):
        p = F.propose("notam", "1", REC, {"action": "redraw", "shapes": FIX}, "3番目を消して", "20261209000000-aaaaaa")
        self.assertEqual(p["desc"], ["多角形 4点"])
        r = copy.deepcopy(REC)
        _, parts = F.build("notam", r, FIX, "")
        F.apply_to("notam", r, parts, {"chat_req": "x"})
        self.assertEqual((r["geometry_source"], r["ai"]["source"]), ("ai-polygon", "chat"))
        self.assertEqual(F.issues_of("notam", r), [])
        self.assertIsNone(F.propose("notam", "1", REC, {"action": "none"}, "", "x"))

    def test_point_operations(self):
        p = F.propose("notam", "1", REC, {"action": "remove_points", "area": 1, "indices": [3]}, "3番目を消して", "r")
        self.assertEqual(p["desc"], ["3番目の点を消す", "多角形 4点"])
        self.assertEqual(len(p["shapes"][0]["points"]), 4)
        with self.assertRaises(F.Rejected):
            F.propose("notam", "1", REC, {"action": "reorder", "order": [1, 2, 3]}, "", "r")           # 全部の点でない
        with self.assertRaises(F.Rejected):
            F.propose("notam", "1", REC, {"action": "remove_points", "indices": [9]}, "", "r")          # 無い点
        with self.assertRaises(F.Rejected):                                                           # 作った座標
            F.propose("notam", "1", REC, {"action": "move_point", "index": 3, "point": "25-40.00N 121-24.50E"}, "", "r")

    def test_rejects_invented(self):
        bad = [{"kind": "polygon", "points": ["25-10.98N 121-22.85E", "25-30.00N 121-24.13E", "25-09.70N 121-27.25E"]}]
        with self.assertRaises(F.Rejected):
            F.build("notam", REC, bad, "直して")
        F.build("notam", REC, bad, "25-30.00N 121-24.13E を2番目にして")            # 利用者が言った座標は使える
        circ = [{"kind": "circle", "center": "25-10.98N 121-22.85E", "radius": 7, "unit": "NM"}]
        with self.assertRaises(F.Rejected):
            F.build("notam", REC, circ, "円にして")                                 # 7 はどこにも無い
        F.build("notam", REC, circ, "半径7海里の円にして")
        cross = [{"kind": "polygon", "points": ["25-10.98N 121-22.85E", "25-09.70N 121-27.25E", "25-12.38N 121-24.13E", "25-08.93N 121-25.10E"]}]
        with self.assertRaises(F.Rejected):
            F.build("notam", REC, cross, "")

    def test_navwarn_circle_kept_on_reparse(self):
        it = copy.deepcopy(NAV)
        _, parts = F.build("navwarn", it, [{"kind": "circle", "center": "21-15.28N 109-32.68E", "radius": 3, "unit": "KM"}], "半径3キロ")
        F.apply_to("navwarn", it, parts, {})
        feats = M.build_geojson({"k": it})["features"]
        self.assertTrue(feats and feats[0]["properties"].get("ai_read"))
        self.assertTrue(M._keep_ai_groups(it, NAV["groups"]))        # 読み取り直しても会話の図形を残す


if __name__ == "__main__":
    unittest.main()
