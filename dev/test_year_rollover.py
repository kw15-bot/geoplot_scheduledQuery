"""2026-12-11: 2027年への切り替えの点検。年の書かれていない航行警報の日付は、公開日にいちばん近い年にする(msa_scraper._fix_years)。"""
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import msa_scraper as M  # noqa: E402

R = M.ref_datetime


def span(text, pub):
    v = M.summarize_validity(text, ref=R(pub))
    return v["start"].strftime("%Y-%m-%d %H:%M"), v["end"].strftime("%Y-%m-%d %H:%M")


class T(unittest.TestCase):
    def test_range_across_new_year(self):
        self.assertEqual(span("自12月30日0800时至1月2日1800时，在A范围内。", "2026-12-28"), ("2026-12-30 00:00", "2027-01-02 10:00"))

    def test_january_dates_published_in_december(self):
        self.assertEqual(span("1月2日0800时至1600时，在A范围内。", "2026-12-28"), ("2027-01-02 00:00", "2027-01-02 08:00"))
        self.assertEqual(span("自1月3日至5日每日0800时至1600时在A范围内。", "2026-12-29"), ("2027-01-03 00:00", "2027-01-05 08:00"))

    def test_december_dates_read_in_january(self):
        self.assertEqual(span("12月31日2200时至1月1日0200时，执行军事任务。", "2027-01-02"), ("2026-12-31 14:00", "2026-12-31 18:00"))

    def test_explicit_year_kept(self):
        self.assertEqual(span("2027年1月4日0800时至2027年1月6日1800时，执行军事任务。", "2026-12-30"), ("2027-01-04 00:00", "2027-01-06 10:00"))

    def test_date_list_across_new_year(self):
        v = M.summarize_validity("12月29日、12月31日、1月2日，自0800时至1900时", ref=R("2026-12-27"))
        days = [a.strftime("%Y-%m-%d") for a, _b in v["periods"][0]["windows"]]
        self.assertEqual(days, ["2026-12-29", "2026-12-31", "2027-01-02"])

    def test_old_warning_keeps_its_year_after_new_year(self):
        """毎回作り直す区域ごとの期間(group_validity)も、年が変わっても去年の警報は去年のまま。"""
        real_dt = M.datetime

        class Jan2027(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return dt.datetime(2027, 1, 5, tzinfo=tz)
        try:
            M.datetime = Jan2027
            self.assertEqual(span("8月6日1700时至8月7日1400时，在A范围内。", "2026-08-04"), ("2026-08-06 09:00", "2026-08-07 06:00"))
        finally:
            M.datetime = real_dt

    def test_no_ref_uses_nearest_year_to_now(self):
        now = dt.datetime.now(dt.timezone.utc)
        v = M.summarize_validity(f"{now.month}月{now.day}日0800时至1600时，在A范围内。")
        self.assertEqual(v["start"].year, now.year)


if __name__ == "__main__":
    unittest.main()
