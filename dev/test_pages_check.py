"""pages_check.py の確認(2026-12-17)。ネットワークには出ない。"""
import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pages_check as pc

NOW = dt.datetime(2026, 12, 17, 8, 52, tzinfo=pc.JST)


class T(unittest.TestCase):
    def run_check(self, seq, now=NOW):
        it = iter(seq)
        sent = []
        def fetch(base, ms):
            v = next(it)
            if isinstance(v, Exception):
                raise v
            return v
        st, live = pc.check("9-1", fetch=fetch, sleep=lambda s: None, now=lambda: now, tries=len(seq), notify=sent.append)
        return st, live, sent

    def test_switched(self):
        st, _, sent = self.run_check([{"build": "8-1", "generated": "2026-12-17 08:40 JST"}, {"build": "9-1"}])
        self.assertEqual(st, "ok"); self.assertEqual(sent, [])

    def test_read_error_then_ok(self):
        st, _, _ = self.run_check([OSError("x"), {"build": "9-1"}])
        self.assertEqual(st, "ok")

    def test_stale_but_recent_no_notify(self):
        st, _, sent = self.run_check([{"build": "8-1", "generated": "2026-12-17 08:30 JST"}] * 3)
        self.assertEqual(st, "stale"); self.assertEqual(sent, [])

    def test_stale_40min_notify_once_window(self):
        # 06:12 → 08:52 は160分: 40 + 120 の回なので送る
        st, _, sent = self.run_check([{"generated": "2026-12-17 06:12 JST"}] * 2)
        self.assertEqual(st, "stale"); self.assertEqual(len(sent), 1)
        self.assertIn("160 分前", sent[0]["body"])

    def test_should_notify_windows(self):
        self.assertFalse(pc.should_notify(None))
        self.assertFalse(pc.should_notify(39))
        self.assertTrue(pc.should_notify(40)); self.assertTrue(pc.should_notify(49.9))
        self.assertFalse(pc.should_notify(50)); self.assertFalse(pc.should_notify(150))
        self.assertTrue(pc.should_notify(165))

    def test_age(self):
        self.assertEqual(pc.age_minutes("2026-12-17 08:12 JST", NOW), 40)
        self.assertIsNone(pc.age_minutes("x", NOW)); self.assertIsNone(pc.age_minutes(None, NOW))


if __name__ == "__main__":
    unittest.main()
