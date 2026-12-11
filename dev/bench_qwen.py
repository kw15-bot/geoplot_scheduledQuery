"""2026-12-11: Qwen の会話の速さを比べる(一時的。qwen-bench.yml から)。
決まった見本(dev/test_chat_paste.py の G5429/26)で、設定ごとに「読む時間」(最初の1文字まで)と「書く時間」を測り、
temperature 0 の出力が基準と同じかを出す。収集データ・鍵は使わない。"""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_fix as F  # noqa: E402
import qwen_chat as Q  # noqa: E402
from test_chat_paste import TXT, rec, A, B, C_, D  # noqa: E402


SUMMARY = "\n".join(f"- 点検 {i}: 航行警報 琼航警{200 + i}/26 の座標の並びを確かめた(直した/直していない)" for i in range(40))[:2500]


def target_msgs():
    r = rec([A, B, C_, D, A])
    msgs = Q.build_messages({"messages": [{"role": "user", "content": TXT + "\n\nこの NOTAM の図形の点の順番がおかしいので直して"}]}, SUMMARY)
    return Q.with_target(msgs, F.context_for("notam", r, None))


def free_msgs():
    return Q.build_messages({"messages": [{"role": "user", "content": TXT + "\n\nこの NOTAM は何をする区域？期間も教えて"}]}, SUMMARY)


def run(model, msgs, schema, cfg):
    from llama_cpp import Llama
    from llama_cpp.llama_speculative import LlamaPromptLookupDecoding
    kw = dict(model_path=cfg.get("model") or model, n_ctx=16384, n_threads=cfg.get("threads", 4), verbose=False, seed=0)
    if cfg.get("flash"):
        kw["flash_attn"] = True
    if cfg.get("lookup"):
        kw["draft_model"] = LlamaPromptLookupDecoding(num_pred_tokens=cfg["lookup"])
    if cfg.get("batch"):
        kw["n_batch"] = cfg["batch"]
        kw["n_ubatch"] = cfg["batch"]
    t0 = time.time()
    llm = Llama(**kw)
    t_load = time.time() - t0
    gen = {"response_format": {"type": "json_object", "schema": schema}} if schema else {}
    t1 = time.time()
    first = None
    text = ""
    n = 0
    for ch in llm.create_chat_completion(messages=msgs, temperature=0, max_tokens=1800 if schema else 900, stream=True, **gen):
        d = ch["choices"][0]["delta"].get("content")
        if d:
            if first is None:
                first = time.time()
            text += d
            n += 1
    t2 = time.time()
    ntok = llm.n_tokens
    st = {}
    if cfg.get("state"):
        t3 = time.time(); s_ = llm.save_state(); st = {"state_mb": round(s_.llama_state_size / 1e6), "save": round(time.time() - t3, 1)}
    return {"ntok": ntok, **st,"load": round(t_load, 1), "read": round((first or t2) - t1, 1), "write": round(t2 - (first or t2), 1),
            "total": round(t2 - t1, 1), "chunks": n, "hash": hashlib.sha1(text.encode()).hexdigest()[:10], "text": text}


def main():
    model = os.environ["AI_MODEL"]
    cfgs = json.loads(os.environ.get("BENCH_CFGS") or '[{"name":"base"}]')
    cases = os.environ.get("BENCH_CASES", "target,free").split(",")
    for case, msgs, schema in [c for c in [("target", target_msgs(), F.EDIT_SCHEMA), ("free", free_msgs(), None)] if c[0] in cases]:
        chars = sum(len(m["content"]) for m in msgs)
        base = None
        for cfg in cfgs:
            r = run(model, msgs, schema, cfg)
            base = base or r["hash"]
            same = "same" if r["hash"] == base else "DIFF"
            print(f"[bench] {os.environ.get('BENCH_BUILD','?')} {case} chars={chars} {cfg['name']}: load {r['load']}s read {r['read']}s "
                  f"write {r['write']}s total {r['total']}s chunks {r['chunks']} tokens {r['ntok']} {r.get('state_mb','')}MB/{r.get('save','')}s {r['hash']} {same}", flush=True)
            print(f"[bench-out] {cfg['name']} {case}: {r['text'][:600]!r}", flush=True)


if __name__ == "__main__":
    main()
