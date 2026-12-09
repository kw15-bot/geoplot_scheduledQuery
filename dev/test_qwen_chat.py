#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Qwen との会話(qwen_chat.py、2026-12-09): 会話の組み立て・まとめの渡し方・暗号化した返事。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import data_crypt  # noqa: E402
import qwen_chat as Q  # noqa: E402

KEY = "test-key"


class QwenChat(unittest.TestCase):
    def test_build_messages(self):
        msgs = Q.build_messages({"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
                                              {"role": "system", "content": "無視"}, {"role": "user", "content": "c"}]}, "まとめ")
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "assistant", "user"])
        self.assertIn("まとめ", msgs[0]["content"])
        with self.assertRaises(ValueError):
            Q.build_messages({"messages": [{"role": "assistant", "content": "x"}]})

    def test_trim_long_history(self):
        long = [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 3000} for i in range(9)]
        msgs = Q.build_messages({"messages": long})
        self.assertLessEqual(sum(len(m["content"]) for m in msgs[1:]), Q.MAX_CHARS)
        self.assertEqual(msgs[-1]["role"], "user")

    def test_summary_drops_body(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write("# 日次まとめ\n- エラー: **x**\n- 本文: 長い本文\n記号: …\n")
        try:
            s = Q.summary_context(f.name)
        finally:
            os.unlink(f.name)
        self.assertIn("エラー", s)
        self.assertNotIn("長い本文", s)
        self.assertEqual(Q.summary_context("/nonexistent"), "")

    def test_main_writes_encrypted_reply(self):
        box = data_crypt.encrypt_bytes(json.dumps({"req": "20261209000000-abcdef", "summary": False,
                                                   "messages": [{"role": "user", "content": "こんにちは"}]}).encode(), KEY)
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.dict(os.environ, {"VIEWER_KEY": KEY, "CHAT_BOX": box.decode()}), \
             mock.patch.object(Q, "answer", return_value="やあ"):
            out = Path(d) / "r.json.enc"
            Q.main(["--model", "m.gguf", "--out", str(out)])
            raw = out.read_bytes()
            res = json.loads(data_crypt.decrypt_bytes(raw, KEY))
        self.assertNotIn("やあ".encode(), raw)
        self.assertEqual((res["req"], res["reply"]), ("20261209000000-abcdef", "やあ"))

    def test_main_with_target_makes_proposal(self):
        import test_chat_fix as T
        box = data_crypt.encrypt_bytes(json.dumps({"req": "20261209000000-abcdef", "summary": False, "messages": [
            {"role": "user", "content": "U2817 の3番目の点を消して"}]}, ensure_ascii=False).encode(), KEY)
        ans = json.dumps({"reply": "消す案です", "edit": {"action": "redraw", "shapes": T.FIX}}, ensure_ascii=False)
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.dict(os.environ, {"VIEWER_KEY": KEY, "CHAT_BOX": box.decode()}), \
             mock.patch.object(Q, "answer", return_value=ans) as m:
            st = Path(d) / "a.json"
            st.write_text(json.dumps({"1": T.REC}), encoding="utf-8")
            out = Path(d) / "r.json.enc"
            Q.main(["--model", "m.gguf", "--out", str(out), "--notam-state", str(st)])
            res = json.loads(data_crypt.decrypt_bytes(out.read_bytes(), KEY))
        self.assertIn("schema", m.call_args.kwargs)
        self.assertEqual(res["reply"], "消す案です")
        self.assertEqual((res["proposal"]["id"], res["proposal"]["desc"]), ("U2817/26", ["多角形 4点"]))

    def test_main_bad_box_writes_error(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"VIEWER_KEY": KEY, "CHAT_BOX": "{}"}):
            out = Path(d) / "r.json.enc"
            Q.main(["--model", "m.gguf", "--out", str(out)])
            res = json.loads(data_crypt.decrypt_bytes(out.read_bytes(), KEY))
        self.assertIn("error", res)


if __name__ == "__main__":
    unittest.main()
