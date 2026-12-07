#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""msa_ai_fix.py の確かめ(2026-12-07)。AI は偽物(決まった答えを返す)にして、答えの確かめと書き込みを試す。"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import msa_ai_fix as A  # noqa: E402
import msa_scraper as M  # noqa: E402

T423 = "渤海，自10月14日0600时至1800时在以38-52.14N121-01.75E为圆心，2海里为半径的范围内执行军事任务。禁止驶入。"
T561 = ("东海，2026年7月20日0600时至22日1200时，在以31-12.18N 123-42.69E为圆心，半径3千米的圆形海域内和以31-12.18N "
        "123-42.69E为圆心，方位158°-194°，半径5千米的扇形的海域进行火箭发射。禁止驶入。")
T466 = ("渤海，7月21日0000时至7月23日2400时， 以N 39°24′35″、E 119°13′44″为顶点，正东方向至N39°24′35″、E 119°17′32″，"
        "再至N39°19′21″、E 119°29′47″端点，顶点正南偏西6°方向至N39°11′16″、E 119°11′54″端点，以顶点为中心半径25公里的"
        "部分圆弧将两个端点连接，形成不规则的闭合范围。该区域内进行实弹射击活动。禁止驶入。")
C423 = {"shapes": [{"kind": "circle", "center": "38-52.14N121-01.75E", "radius": 2, "unit": "NM"}]}


def item(text, own="辽航警423/26", groups=None):
    return {"title": f"军事任务—{own}", "own_id": own, "url": f"https://example.invalid/{own}", "military": True,
            "raw_text": text, "groups": M.parse_coordinate_groups(text) if groups is None else groups,
            "validity": {"start": "2026-10-13T22:00:00+00:00", "end": "2026-10-14T10:00:00+00:00"}}


class Fake:
    def __init__(self, answer):
        self.answer = answer

    def __call__(self, text):
        return self.answer


class MsaAiFix(unittest.TestCase):
    def build(self, ans, text):
        return A.build_from_answer(json.dumps(ans, ensure_ascii=False), text)

    def test_same_as_parser(self):
        for text, ans in ((T423, C423),
                          (T561, {"shapes": [{"kind": "circle", "center": "31-12.18N 123-42.69E", "radius": 3, "unit": "KM"},
                                             {"kind": "sector", "center": "31-12.18N 123-42.69E", "radius": 5, "unit": "KM",
                                              "from_deg": 158, "to_deg": 194}]}),
                          (T466, {"shapes": [{"kind": "sector_ends", "center": "N 39°24′35″、E 119°13′44″", "radius": 25,
                                              "unit": "KM", "points": ["N39°24′35″、E 119°17′32″", "N39°19′21″、E 119°29′47″",
                                                                       "N39°11′16″、E 119°11′54″"]}]})):
            groups, _ = self.build(ans, text)
            same, info = A.compare(M.parse_coordinate_groups(text), groups)
            self.assertTrue(same, info)

    def test_rejects_invented_numbers_and_coordinates(self):
        with self.assertRaisesRegex(A.Rejected, "本文に無い半径"):
            self.build({"shapes": [{"kind": "circle", "center": "38-52.14N121-01.75E", "radius": 5, "unit": "NM"}]}, T423)
        with self.assertRaisesRegex(A.Rejected, "本文に無い半径"):      # 単位を勝手に換えた(2海里 → 3.7KM)
            self.build({"shapes": [{"kind": "circle", "center": "38-52.14N121-01.75E", "radius": 3.7, "unit": "KM"}]}, T423)
        with self.assertRaisesRegex(A.Rejected, "本文に無い座標"):
            self.build({"shapes": [{"kind": "circle", "center": "38-53.14N121-01.75E", "radius": 2, "unit": "NM"}]}, T423)
        with self.assertRaisesRegex(A.Rejected, "本文に無い方位"):
            self.build({"shapes": [{"kind": "sector", "center": "31-12.18N 123-42.69E", "radius": 5, "unit": "KM",
                                    "from_deg": 150, "to_deg": 194}]}, T561)
        with self.assertRaisesRegex(A.Rejected, "JSON"):
            self.build_raw = A.build_from_answer("{oops", T423)

    def test_run_accepts_fix_and_marks_ai(self):
        it = item(T423, groups=[[{"lat": 38.869, "lon": 121.029, "raw": "c", "fmt": "DDM_HYPHEN", "start": 0, "end": 1}]])
        state = {"k": it}
        geo = M.build_geojson(state)
        res = A.run(state, geo, Fake(json.dumps(C423)), ids={"辽航警423/26"}, model_name="m")
        self.assertEqual(res[0][1], "accepted")
        self.assertEqual(len(it["groups"][0]), 64)
        self.assertEqual(it["ai"]["status"], "accepted")
        self.assertTrue(M.build_geojson(state)["features"][0]["properties"].get("ai_read"))

    def test_run_same_does_not_change(self):
        it = item(T423)
        before = json.dumps(it["groups"])
        res = A.run({"k": it}, M.build_geojson({"k": it}), Fake(json.dumps(C423)), ids={"辽航警423/26"})
        self.assertEqual(res[0][1], "same")
        self.assertEqual(json.dumps(it["groups"]), before)

    def test_rejects_dropped_area(self):
        # 辽航警380/26 の試験: 複数区域のうち一部だけを正しく答えた → 今の図形より座標が少ないので使わない
        t = ("黄海南部，8月6日0800时至2000时，在34-55.89N 119-26.78E、34-55.89N 119-28.10E、34-54.81N 119-28.10E和"
             "34-54.81N 119-26.78E四点连线范围内以及34-55.05N 119-27.59E、34-55.05N 119-28.91E、34-53.96N 119-28.91E和"
             "34-53.96N 119-27.59E四点连线范围内进行军事活动，禁止驶入。")
        it = item(t, own="云航警125/26")
        one = {"shapes": [{"kind": "polygon", "points": ["34-55.89N 119-26.78E", "34-55.89N 119-28.10E",
                                                          "34-54.81N 119-28.10E", "34-54.81N 119-26.78E"]}]}
        res = A.run({"k": it}, M.build_geojson({"k": it}), Fake(json.dumps(one)), ids={"云航警125/26"})
        self.assertEqual(res[0][1], "rejected")
        self.assertIn("読み落とし", res[0][2])
        self.assertEqual(len(it["groups"]), 2)

    def test_retry_once_on_empty_answer(self):
        calls = []

        def reader(text):
            calls.append(text)
            return json.dumps({"shapes": []}) if len(calls) == 1 else json.dumps(C423)
        it = item(T423, groups=[[{"lat": 38.869, "lon": 121.029, "raw": "c", "fmt": "DDM_HYPHEN", "start": 0, "end": 1}]])
        res = A.run({"k": it}, M.build_geojson({"k": it}), reader, ids={"辽航警423/26"})
        self.assertEqual(len(calls), 2)
        self.assertEqual(res[0][1], "accepted")

    def test_collector_keeps_ai_until_parser_is_fixed(self):
        it = item(T423)
        it["ai"] = {"status": "accepted"}
        broken = [[{"lat": 38.869, "lon": 121.029, "raw": "c", "fmt": "DDM_HYPHEN", "start": 0, "end": 1}]]
        self.assertTrue(M._keep_ai_groups(it, broken))                      # 読み取りがまだ壊れている → 残す
        self.assertFalse(M._keep_ai_groups(it, M.parse_coordinate_groups(T423)))   # 読み取りが直った → 戻す
        self.assertEqual(it["ai"]["status"], "superseded")


if __name__ == "__main__":
    unittest.main()
