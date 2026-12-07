#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""notam_ai_fix.py の確かめ(2026-12-06)。AI は偽物(決まった答えを返す)にして、答えの確かめと書き込みを試す。"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notam_ai_fix as A  # noqa: E402
import notam_cn_collect as C  # noqa: E402
import notam_backfill_text_polygon as B  # noqa: E402

E6237 = ("A TEMPORARY FLYING CONTROL AREA ESTABLISHED DURING AIRSHOW FLIGHT DEMONSTRATIONS BOUNDED BY: LIANSHENGWEI 'ZUH' "
         "VOR/DME-N220216E1130000-GURIN-N213000E1130000-N213000E1130830-SIERA ,BACK TO START. ALL ACFT SHALL BE FORBIDDEN TO "
         "FLY INTO THE AREA AT 5,700M AND BELOW.")
GOOD = json.dumps({"shapes": [{"kind": "polygon",
                               "points": ["ZUH", "N220216E1130000", "GURIN", "N213000E1130000", "N213000E1130830", "SIERA"]}]})


def rec(e=E6237, number="A6237/26", coords="2148N11312E", radius="025"):
    return {"id": "1", "number": number, "type": "N", "classification": "INTL", "area_group": "CN", "fir": "ZGZU",
            "icao_location": "ZGZU", "q_code": "QRTCA", "account_id": "ZBBBYNYX",
            "icao_text": f"{number} NOTAMN\nQ)ZGZU/QRTCA/IV/BO/W/000/190/{coords}{radius}\nA)ZGZU B)2612070220 C)2612130700\nE){e}",
            "effective_start": "2026-12-07T02:20:00Z", "effective_end": "2030-12-13T07:00:00Z",
            "coordinates": coords, "radius_nm": float(radius),
            "geometry": {"type": "Polygon", "coordinates": [C.circle_ring(21.8, 113.2, float(radius))]},
            "geometry_source": "qline-circle"}


class Fake:
    def __init__(self, answer):
        self.answer = answer
        self.calls = 0

    def __call__(self, e):
        self.calls += 1
        return self.answer


class AiFix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        R = C.notam_route_segments
        pts = {"ZUH": (22.0, 113.4, "VOR"), "GURIN": (21.75, 113.25, "WPT"), "SIERA": (21.6, 113.45, "WPT")}
        cls.idx = R.RouteIndex({"points": {k: [k, v[0], v[1], v[2]] for k, v in pts.items()}})

    def build(self, answer, r=None):
        r = r or rec()
        return A.build_from_answer(answer, C.e_section(r["icao_text"], ""), r, self.idx)

    def test_good_answer_with_names(self):
        g, desc = self.build(GOOD)
        self.assertEqual(g["type"], "Polygon")
        self.assertEqual(len(g["coordinates"][0]), 7)
        self.assertEqual(g["coordinates"][0][0], [113.4, 22.0])

    def test_rejects_coordinate_not_in_text(self):
        bad = GOOD.replace("N213000E1130830", "N213000E1131830")
        with self.assertRaisesRegex(A.Rejected, "本文に無い座標"):
            self.build(bad)

    def test_rejects_name_not_in_text_or_index(self):
        with self.assertRaisesRegex(A.Rejected, "本文に無い地点名"):
            self.build(GOOD.replace("GURIN", "ABCDE"))
        idx2 = C.notam_route_segments.RouteIndex({"points": {"z": ["ZUH", 22.0, 113.4, "VOR"]}})
        with self.assertRaisesRegex(A.Rejected, "索引に無い地点名"):
            A.build_from_answer(GOOD, C.e_section(rec()["icao_text"], ""), rec(), idx2)

    def test_rejects_crossing_and_partial_and_far(self):
        cross = json.dumps({"shapes": [{"kind": "polygon",
                                        "points": ["ZUH", "N213000E1130000", "GURIN", "N220216E1130000", "N213000E1130830", "SIERA"]}]})
        with self.assertRaisesRegex(A.Rejected, "交差"):
            self.build(cross)
        part = json.dumps({"shapes": [{"kind": "polygon", "points": ["ZUH", "GURIN", "SIERA", "N213000E1130830"]}]})
        with self.assertRaisesRegex(A.Rejected, "しか使っていない"):
            self.build(part)
        with self.assertRaisesRegex(A.Rejected, "離れている"):
            self.build(GOOD, rec(coords="3000N12000E", radius="005"))
        with self.assertRaisesRegex(A.Rejected, "JSON"):
            self.build("not json")

    def test_circle_and_band(self):
        e = ("UNMANNED ACFT: 2500M RADIUS CENTRED ON 230635N 1201626E. ALSO THE AREA WITHIN N220216E1130000-GURIN "
             "WITH EACH SIDE OF 10KM.")
        r = rec(e=e, coords="2207N11300E", radius="030")
        ans = json.dumps({"shapes": [{"kind": "circle", "center": "230635N1201626E", "radius": 2500, "unit": "M"},
                                     {"kind": "band", "points": ["N220216E1130000", "GURIN"], "each_side": 10, "unit": "KM"}]})
        r["coordinates"], r["radius_nm"] = "2230N11700E", 300.0
        g, _ = self.build(ans, r)
        self.assertEqual(g["type"], "MultiPolygon")

    def test_rejects_invented_radius_or_width(self):
        # G4981/26 の実例: 座標だけの区域に、AI が本文に無い 15KM の円と 10KM の帯を作った
        e = ("ADD TEMPO MOVING OBSTACLE WI FLW AREA: AREA 1: N223938.2E1134835.5-N223939.2E1134837.5-"
             "N223938.1E1134838.2-N223938.2E1134835.5")
        r = rec(e=e, coords="2239N11349E", radius="005")
        circ = json.dumps({"shapes": [{"kind": "circle", "center": "N223938.2E1134835.5", "radius": 15, "unit": "KM"}]})
        with self.assertRaisesRegex(A.Rejected, "本文に無い円の半径"):
            self.build(circ, r)
        band = json.dumps({"shapes": [{"kind": "band", "points": ["N223938.2E1134835.5", "N223939.2E1134837.5",
                                                                  "N223938.1E1134838.2"], "each_side": 10, "unit": "KM"}]})
        with self.assertRaisesRegex(A.Rejected, "本文に無い帯の幅"):
            self.build(band, r)
        # 単位を換えても同じ長さなら使う(本文 2500M、答え 2.5KM。U2960/26 の 500M→0.5KM)。長さが違えば使わない
        e2 = "UNMANNED ACFT: 2500M RADIUS CENTRED ON 230635N 1201626E."
        r2 = rec(e=e2, coords="2306N12016E", radius="005")
        k = json.dumps({"shapes": [{"kind": "circle", "center": "230635N1201626E", "radius": 2.5, "unit": "KM"}]})
        self.build(k, r2)
        k = json.dumps({"shapes": [{"kind": "circle", "center": "230635N1201626E", "radius": 2.4, "unit": "KM"}]})
        with self.assertRaisesRegex(A.Rejected, "本文に無い円の半径"):
            self.build(k, r2)

    def test_space_before_decimal_seconds(self):
        # E4625/26「N405104 .3E1114731.6」: AI は空白を詰めて答える。確かめ側も同じ座標とみなす
        e = ("ADD TEMPO MOVING OBSTACLE WI FLW AREA: N405110.0E1114729.7-N405117.8E1114752.3-N405108.4E1114755.0-"
             "N405104 .3E1114731.6 ALT:1,152.8M")
        r = rec(e=e, coords="4051N11148E", radius="001")
        ans = json.dumps({"shapes": [{"kind": "polygon", "points": ["N405110.0E1114729.7", "N405117.8E1114752.3",
                                                                    "N405108.4E1114755.0", "N405104.3E1114731.6"]}]})
        g, _ = self.build(ans, r)
        self.assertEqual(len(g["coordinates"][0]), 5)

    def test_run_writes_and_remembers(self):
        active = {"1": rec()}
        fake = Fake(GOOD)
        res = A.run(active, fake, self.idx, model_name="fake")
        self.assertEqual(res[0][1], "accepted")
        self.assertEqual(active["1"]["geometry_source"], "ai-polygon")
        self.assertEqual(active["1"]["ai"]["status"], "accepted")
        self.assertEqual(A.run(active, fake, self.idx), [])              # 地図にできたものは二度と読まない
        active = {"1": rec()}
        A.run(active, Fake("{\"shapes\": []}"), self.idx)
        self.assertEqual(active["1"]["ai"]["status"], "rejected")
        f2 = Fake(GOOD)
        self.assertEqual(A.run(active, f2, self.idx), [])                # 使わなかったものも毎日は読み直さない
        self.assertEqual(A.run(active, f2, self.idx, retry=True)[0][1], "accepted")

    def test_candidates_skip_drawn_and_dom(self):
        r1, r2, r3 = rec(), rec(), rec()
        r2["geometry_source"] = "text-polygon"
        r3["classification"] = "DOM"
        self.assertEqual([x[0] for x in A.candidates({"1": r1, "2": r2, "3": r3})], ["1"])

    def test_backfill_keeps_ai_polygon(self):
        r = rec(e="THE AREA BOUNDED BY: FOO-BAR-BAZ BACK TO START.")
        r["geometry_source"] = "ai-polygon"
        before = json.dumps(r["geometry"])
        self.assertFalse(B.reconcile_state_active_record(r, r["icao_text"]))
        self.assertEqual(json.dumps(r["geometry"]), before)


if __name__ == "__main__":
    unittest.main()
