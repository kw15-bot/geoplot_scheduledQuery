"""2026-12-11: Qwen の会話の速さを比べる(一時的。qwen-bench.yml から)。見本の文(dev/test_chat_paste.py)だけを使う。
KV キャッシュ: 1回目(何も覚えていない)→ 続けての質問(1回目の読み込みを覚えている)で、本番と同じ qwen_chat.answer の時間を測る。"""
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_fix as F  # noqa: E402
import qwen_chat as Q  # noqa: E402
from test_chat_paste import TXT, rec, A, B, C_, D  # noqa: E402

SUMMARY = "\n".join(f"- 点検 {i}: 航行警報 琼航警{200 + i}/26 の座標の並びを確かめた(直した/直していない)" for i in range(40))[:2500]


def target(conv):
    return Q.with_target(Q.build_messages({"messages": conv}, SUMMARY), F.context_for("notam", rec([A, B, C_, D, A]), None))


def timed(label, msgs, schema):
    t = time.time()
    out = Q.answer(os.environ["AI_MODEL"], msgs, schema=schema)
    print(f"[bench] {label}: {time.time() - t:.1f}s out {len(out)} chars", flush=True)
    return out


def main():
    kv = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "kv"
    shutil.rmtree(kv, ignore_errors=True)
    os.environ["QWEN_KV_DIR"] = str(kv)
    u1 = {"role": "user", "content": TXT + "\n\nこの NOTAM の図形の点の順番がおかしいので直して"}
    timed("turn1 cold (target)", target([u1]), F.EDIT_SCHEMA)
    conv = [u1, {"role": "assistant", "content": "点の順番を本文どおりに並べ直す案を作りました。"}, {"role": "user", "content": "ありがとう、高さの制限は？"}]
    timed("turn2 warm (target follow-up)", target(conv), F.EDIT_SCHEMA)
    size = sum(f.stat().st_size for f in kv.rglob("*") if f.is_file())
    print(f"[bench] kv dir {size / 1e6:.0f} MB", flush=True)
    free = Q.build_messages({"messages": [{"role": "user", "content": "今日のまとめで直したものはある？"}]}, SUMMARY)
    timed("free chat (shares system+summary prefix)", free, None)
    os.environ.pop("QWEN_KV_DIR")
    timed("free chat no cache (reference)", free, None)


if __name__ == "__main__":
    main()
