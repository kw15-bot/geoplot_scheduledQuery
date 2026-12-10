#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""英語版の取り消し(CANCEL)を会話で読み込ませて、対象を撤回済みにする(2026-12-10)。"""
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chat_fix as F  # noqa: E402
import msa_scraper as M  # noqa: E402

CANCEL = ("CANCEL MSG—ZJ431/26\n来源：舟山海事局 文号：ZJ431/26 发布时间：2026-12-04 18:04 [字体： 大 中 小] 分享到：    微信  微博  qq\n"
          "ZJ431/26 EAST CHINA SEA CANCEL ZJ430/26. ZHEJIANG MSA CHINA.")
TARGET_EN = ("ZJ430/26 EAST CHINA SEA MILITARY EXERCISES IN AREA BOUNDED BY 30-10.00N 123-00.00E，30-10.00N 123-30.00E，"
             "29-50.00N 123-30.00E，29-50.00N 123-00.00E FROM 050000UTC TO 060000UTC DEC.")
NOW = dt.datetime(2026, 12, 5, 3, tzinfo=dt.timezone.utc)


def cn_item():
    return {"own_id": "浙航警1090/26", "military": True, "title": "军事演习—浙航警1090/26", "url": "u", "revoked": False,
            "groups": M.parse_coordinate_groups(TARGET_EN), "first_seen": "2026-12-04T00:00:00+00:00"}


def msgs(*ts):
    return [{"role": "user", "content": t} for t in ts]


class ChatCancel(unittest.TestCase):
    def test_parse(self):
        c = F.find_cancel_candidate(msgs(CANCEL), {})
        self.assertEqual((c["own_id"], [t["id"] for t in c["targets"]]), ("ZJ431/26", ["ZJ430/26"]))
        self.assertEqual((c["bureau"], c["date"]), ("舟山海事局", "2026-12-04"))
        self.assertIsNone(c["targets"][0]["item"])
        reply, prop = F.cancel_reply_and_proposal(c, "20261205030000-cancel")
        self.assertIsNone(prop)
        self.assertIn("本文", reply)                        # 対象の本文を貼るように頼む
        self.assertIsNone(F.find_add_candidate(msgs(CANCEL), {}))   # 追加の流れには入らない(座標が無い)

    def test_cancel_chinese_version_by_area(self):
        st = {"cn": cn_item()}
        c = F.find_cancel_candidate(msgs(TARGET_EN, CANCEL), st)
        self.assertEqual(c["targets"][0]["key"], "cn")
        reply, prop = F.cancel_reply_and_proposal(c, "20261205030000-cancel", now=NOW)
        self.assertIn("浙航警1090/26", reply)
        self.assertEqual(prop["kind"], "navwarn_cancel")
        self.assertTrue(prop["before"])
        key, msg = F.merge_cancel(st, prop, NOW)
        self.assertTrue(st["cn"]["revoked"])
        self.assertEqual(st["cn"]["revoked_by"], ["ZJ431/26"])
        self.assertEqual(st[key]["cancels"], ["浙航警1090/26"])
        self.assertIsNone(F.merge_cancel(st, prop, NOW)[1])          # 2回目は何もしない
        # 収集の突き合わせ(run_once の最後と同じ手順)をしても撤回のまま
        it = st[key]
        self.assertTrue(M._is_chat_added(it) and M.is_chinese_title(it["title"]))
        self.assertEqual(M.extract_own_id(it["title"]) or (it.get("own_id") if M._is_chat_added(it) else None), "ZJ431/26")
        # 地図: 取り消しの記事は出ず、対象は revoked
        feats = M.build_geojson(st)["features"]
        self.assertTrue(feats and all(f["properties"].get("revoked") for f in feats))
        self.assertEqual({f["properties"]["url"] for f in feats}, {"u"})
        # もう撤回済みなら案を出さない
        c2 = F.find_cancel_candidate(msgs(TARGET_EN, CANCEL), st)
        self.assertIsNone(F.cancel_reply_and_proposal(c2, "20261205040000-cancel")[1])

    def test_cancel_chat_added_english(self):
        st = {"chat-en:ZJ430/26": {**cn_item(), "own_id": "ZJ430/26", "title": "军事演习(英文版)—ZJ430/26",
                                   "manual": {"source": "chat-en"}}}
        c = F.find_cancel_candidate(msgs(CANCEL), st)
        self.assertEqual(c["targets"][0]["key"], "chat-en:ZJ430/26")
        _r, prop = F.cancel_reply_and_proposal(c, "20261205030000-cancel", now=NOW)
        F.merge_cancel(st, prop, NOW)
        self.assertTrue(st["chat-en:ZJ430/26"]["revoked"])


if __name__ == "__main__":
    unittest.main()
