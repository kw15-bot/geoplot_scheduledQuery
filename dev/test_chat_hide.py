#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会話で警報を地図から非表示にする・戻す(chat_fix.py の hide / unhide、2026-12-10)。"""
import copy
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chat_fix as F  # noqa: E402
import data_crypt  # noqa: E402
import msa_check  # noqa: E402
import msa_scraper as M  # noqa: E402
import notam_check  # noqa: E402
import notam_cn_collect as C  # noqa: E402
from test_chat_fix import NAV, REC  # noqa: E402

KEY = "test-key"
NOW = dt.datetime(2026, 12, 10, 3, 0, tzinfo=dt.timezone.utc)
REQ = "20261210030000-hidea1"


def worktree(d, kind, state):
    w = Path(d) / "w"
    st, _gj = F.FILES[kind]
    (w / st).parent.mkdir(parents=True)
    (w / (st + ".enc")).write_bytes(data_crypt.encrypt_bytes(json.dumps(state, ensure_ascii=False).encode(), KEY))
    return w


def read(w, rel):
    return json.loads(data_crypt.decrypt_bytes((w / (rel + ".enc")).read_bytes(), KEY))


class ChatHide(unittest.TestCase):
    def test_navwarn_hide_and_unhide(self):
        nav = {**copy.deepcopy(NAV), "first_seen": "2026-12-10T00:00:00+00:00"}
        p = F.propose("navwarn", "u", nav, {"action": "hide"}, "粤航警603 は地図から消して", REQ)
        self.assertEqual((p["action"], p["after"]), ("hide", []))
        self.assertTrue(p["before"])
        with self.assertRaises(F.Rejected):                       # 出ているものは「戻す」はできない
            F.propose("navwarn", "u", nav, {"action": "unhide"}, "戻して", REQ)
        with tempfile.TemporaryDirectory() as d:
            w = worktree(d, "navwarn", {"u": nav})
            self.assertIn("非表示に", F.apply_to_data(p, w, "20261210031000-zzzzzz", KEY, now=NOW, push=False))
            st, gj = read(w, "msa_out/state.json"), read(w, "msa_out/military.geojson")
        it = st["u"]
        self.assertEqual(it["hidden"]["reason"], "粤航警603 は地図から消して")
        self.assertTrue(all(f["properties"].get("hidden") for f in gj["features"]))
        self.assertTrue(M.is_hidden(it) and F.is_hidden("navwarn", it))
        self.assertEqual(msa_check.run({"u": it}, gj, NOW, all_items=True), [])     # 点検しない
        # 戻す
        p2 = F.propose("navwarn", "u", it, {"action": "unhide"}, "やっぱり戻して", "20261210040000-hideb2")
        with tempfile.TemporaryDirectory() as d:
            w = worktree(d, "navwarn", {"u": it})
            F.apply_to_data(p2, w, "20261210041000-zzzzzz", KEY, now=NOW, push=False)
            gj = read(w, "msa_out/military.geojson")
        self.assertFalse(any(f["properties"].get("hidden") for f in gj["features"]))

    def test_text_change_shows_again(self):
        it = copy.deepcopy(NAV)
        it["hidden"] = {"text_hash": F.text_hash("navwarn", it)}
        self.assertTrue(M.is_hidden(it))
        it["raw_text"] += "(更正)"
        self.assertFalse(M.is_hidden(it))
        r = copy.deepcopy(REC)
        r["hidden"] = {"text_hash": F.text_hash("notam", r)}
        self.assertTrue(C.is_hidden(r))
        r["icao_text"] = r["text"] = r["text"].replace("251059N", "251100N")
        self.assertFalse(C.is_hidden(r))

    def test_notam_hide(self):
        r = copy.deepcopy(REC)
        r.update(area_group="CN", account_id="ZBBB", first_seen="2026-12-10T00:00:00Z")
        p = F.propose("notam", "1", r, {"action": "hide"}, "U2817 を消して", REQ)
        r["hidden"] = {"text_hash": p["text_hash"]}
        f = C.to_feature(r, NOW)
        self.assertTrue(f["properties"]["hidden"])
        self.assertEqual(notam_check.run({"features": [f]}), [])

    def test_schema_and_example(self):
        self.assertIn("hide", F.EDIT_SCHEMA["properties"]["edit"]["properties"]["action"]["enum"])
        self.assertTrue(any(a["edit"]["action"] == "hide" for _c, _q, a in F.EDIT_EXAMPLES))


if __name__ == "__main__":
    unittest.main()
