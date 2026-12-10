"""2026-12-11: 収集済みの警報の本文だけが貼られたときの返事(NOTAM と航行警報で同じ形)。"""
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import chat_fix as F  # noqa: E402

TXT = ("G5429/26 NOTAMR G2299/26\nQ)ZGZU/QOBCE/IV/M/A/000/999/2238N11349E005\nA)ZGSZ B)2612100203 C)2704301559 \n"
       "E) ADD TEMPO MOVING OBSTACLE MARKED WITH LGTS WI FLW AREA:\nAREA 1:\n"
       "N223454.3E1135045.6-N223454.3E1135045.9-N223449.1E1135040.7-\nN223452.5E1135048.1-N223454.3E1135045.6.\nALT:92.8M.")
NOW = dt.datetime(2026, 12, 11, 0, 0, tzinfo=dt.timezone.utc)


def rec(ring):
    return {"number": "G5429/26", "type": "R", "ref_number": "G2299/26", "icao_location": "ZGSZ", "icao_text": TXT,
            "text": TXT.split("E) ")[1], "effective_start": "2026-12-10T02:03:00.000Z", "effective_end": "2027-04-30T15:59:00.000Z",
            "q_code": "QOBCE", "geometry": {"type": "Polygon", "coordinates": [ring]}}


A, B, C_, D = [113.846, 22.58175], [113.846083, 22.58175], [113.844639, 22.580306], [113.846694, 22.58125]


class T(unittest.TestCase):
    def test_plain_paste(self):
        self.assertTrue(F.is_plain_paste([{"role": "user", "content": TXT}]))
        self.assertFalse(F.is_plain_paste([{"role": "user", "content": TXT + "\nこれ直して"}]))

    def test_notam_summary(self):
        s = F.paste_summary("notam", rec([A, B, D, C_, A]), NOW)
        self.assertIn("G5429/26 は収集済み", s)
        self.assertIn("G2299/26 を置き換え", s)
        self.assertIn("地図に表示中", s)
        self.assertIn("12/10 02:03〜04/30 15:59 UTC", s)
        self.assertIn("4角形", s)
        self.assertIn("すべて図形に入っています", s)
        s = F.paste_summary("notam", rec([A, B, D, A]), NOW)           # 1点抜けた図形
        self.assertIn("1点が図形に入っていません", s)
        s = F.paste_summary("notam", {**rec([A, B, D, C_, A]), "effective_end": "2026-12-10T05:00:00.000Z"}, NOW)
        self.assertIn("期限切れ", s)

    def test_not_collected(self):
        msgs = [{"role": "user", "content": TXT}]
        self.assertEqual(F.notam_not_collected(msgs, {}), "G5429/26")
        self.assertIsNone(F.notam_not_collected(msgs, {"x": rec([A, B, D, C_, A])}))


class Archive(unittest.TestCase):
    def test_find_archived(self):
        import json, tempfile
        feat = {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [[A, B, D, C_, A]]},
                "properties": {"number": "G5429/26", "notam_type": "R", "icao_location": "ZGSZ", "raw_text": TXT,
                               "status": "cancelled", "ended_by": "G6000/26", "valid_start": "2026-12-10T02:03:00+00:00",
                               "valid_end": "2026-12-11T00:00:00+00:00", "geometry_source": "text-polygon",
                               "last_updated": "2026-12-10T02:19:00.000Z"}}
        with tempfile.TemporaryDirectory() as d:
            Path(d, "notam_2026-12.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [feat]}))
            rec, why = F.find_archived([{"role": "user", "content": TXT}], d)
            self.assertIn("G6000/26 で取り消し済み", why)
            s = F.paste_summary("notam", rec, NOW, archived=why)
            self.assertIn("Archive", s)
            self.assertIn("G2299/26", F.paste_summary("notam", rec, NOW) )
            self.assertIn("すべて図形に入っています", s)
            self.assertIsNone(F.find_archived([{"role": "user", "content": "A0001/26 NOTAMN\nQ)ZGZU"}], d))


if __name__ == "__main__":
    unittest.main()


class ArchiveMerge(unittest.TestCase):
    def test_merge_keeps_chat_fix(self):
        import notam_commit_state as NCS
        base = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [1, 2]},
                "properties": {"nms_id": "1", "number": "A0001/26", "valid_start": "2026-11-01T00:00:00+00:00"}}
        fixed = {**base, "geometry": {"type": "Point", "coordinates": [3, 4]},
                 "properties": {**base["properties"], "chat_fix": {"at": "2026-12-11T00:00:00+00:00"}}}
        out = NCS.merge_archive_fc({"features": [base]}, {"features": [fixed]})
        self.assertEqual(out["features"][0]["geometry"]["coordinates"], [3, 4])      # 古い写しで上書きしない
        out = NCS.merge_archive_fc({"features": [fixed]}, {"features": [base]})
        self.assertEqual(out["features"][0]["geometry"]["coordinates"], [3, 4])


class ArchiveFix(unittest.TestCase):
    """2026-12-11: Archive の NOTAM も会話で直せる(探す → 案 → data の作業ツリーの Archive ファイルに当てる)。"""
    def test_archive_fix_end_to_end(self):
        import json, os, tempfile
        import data_crypt
        TEXT = ("U2817/26 NOTAMN\nQ)RCAA/QRDCA/IV/BO/W/000/005/2511N12124E001\nA)RCAA B)2611010000 C)2611020000\n"
                "E) AREA AS FLW:\n251059N 1212251E\n251223N 1212408E\n251223N 1212407E\n250942N 1212715E\n250856N 1212506E\n251059N 1212251E")
        ring = [[121.380833, 25.183056], [121.402222, 25.206389], [121.401944, 25.206389],
                [121.454167, 25.161667], [121.418333, 25.148889], [121.380833, 25.183056]]
        feat = {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]},
                "properties": {"number": "U2817/26", "notam_type": "N", "icao_location": "RCAA", "raw_text": TEXT, "nms_id": "77",
                               "status": "expired", "valid_start": "2026-11-01T00:00:00+00:00", "valid_end": "2026-11-02T00:00:00+00:00",
                               "geometry_source": "text-polygon", "last_updated": "2026-11-01T00:00:00Z"}}
        other = json.loads(json.dumps(feat)); other["properties"].update(number="U0001/26", nms_id="78")
        fc = {"type": "FeatureCollection", "features": [feat, other]}
        old = os.environ.get("VIEWER_KEY"); os.environ["VIEWER_KEY"] = "test-key"
        try:
            with tempfile.TemporaryDirectory() as plain, tempfile.TemporaryDirectory() as wt:
                Path(plain, "notam_2026-11.geojson").write_text(json.dumps(fc))
                msgs = [{"role": "user", "content": "U2817/26 の3番目の点を消して"}]
                kind, key, rec = F.find_target(msgs, {}, {}, archive_dir=plain)
                self.assertEqual((kind, key), ("notam", "archive:notam_2026-11.geojson:77"))
                self.assertIn("Archive", F.context_for(kind, rec))
                prop = F.propose(kind, key, rec, {"action": "remove_points", "area": 1, "indices": [3]}, "3番目の点を消して", "r1")
                prop["kind"] = "notam"
                arc = Path(wt, "notam_out/archive"); arc.mkdir(parents=True)
                text = json.dumps(fc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
                (arc / "notam_2026-11.geojson.enc").write_bytes(data_crypt.encrypt_bytes(text.encode(), "test-key"))
                msg = F.apply_to_data(prop, wt, "a1", key="test-key", push=False)
                self.assertIn("Archive", msg)
                out = json.loads(data_crypt.decrypt_bytes((arc / "notam_2026-11.geojson.enc").read_bytes(), "test-key"))
                f77 = next(f for f in out["features"] if f["properties"]["nms_id"] == "77")
                f78 = next(f for f in out["features"] if f["properties"]["nms_id"] == "78")
                self.assertEqual(len(f77["geometry"]["coordinates"][0]), 5)            # 4点 + 閉じ
                self.assertEqual(f77["properties"]["geometry_source"], "ai-polygon")
                self.assertEqual(f77["properties"]["chat_fix"]["chat_req"], "r1")
                self.assertEqual(f78["geometry"], other["geometry"])                    # ほかは変えない
                self.assertEqual(F.apply_to_data(prop, wt, "a1", key="test-key", push=False), "この案はもう当ててあります")
                # 非表示にする → 表示に戻す(Archive でも)
                kind, key, rec = F.find_target([{"role": "user", "content": "U2817/26 を地図から消して"}], {}, {}, archive_dir=plain)
                h = F.propose(kind, key, rec, {"action": "hide"}, "U2817/26 を地図から消して", "r2")
                with self.assertRaises(F.Rejected):
                    F.propose(kind, key, rec, {"action": "unhide"}, "戻して", "r2x")       # 非表示になっていない
                self.assertIn("非表示に", F.apply_to_data(h, wt, "a2", key="test-key", push=False))
                out = json.loads(data_crypt.decrypt_bytes((arc / "notam_2026-11.geojson.enc").read_bytes(), "test-key"))
                f77 = next(f for f in out["features"] if f["properties"]["nms_id"] == "77")
                self.assertTrue(f77["properties"]["hidden"])
                self.assertEqual(len(f77["geometry"]["coordinates"][0]), 5)            # 直した図形は残る
                hidden_rec = F.archive_rec(f77, "notam_2026-11.geojson")
                self.assertTrue(F.is_hidden("notam", hidden_rec))
                u = F.propose("notam", key, hidden_rec, {"action": "unhide"}, "戻して", "r3")
                self.assertIn("表示に戻", F.apply_to_data(u, wt, "a3", key="test-key", push=False))
                out = json.loads(data_crypt.decrypt_bytes((arc / "notam_2026-11.geojson.enc").read_bytes(), "test-key"))
                self.assertNotIn("hidden", next(f for f in out["features"] if f["properties"]["nms_id"] == "77")["properties"])
        finally:
            if old is None:
                os.environ.pop("VIEWER_KEY", None)
            else:
                os.environ["VIEWER_KEY"] = old
