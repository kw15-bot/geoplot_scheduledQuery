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


if __name__ == "__main__":
    unittest.main()
