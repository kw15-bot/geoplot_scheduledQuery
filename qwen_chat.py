#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qwen_chat.py
============

「Qwen との会話」(qwen.html、2026-12-09)の返事を作る。qwen-chat.yml(GitHub Actions)の中で動く。

ページが会話(これまでのやりとり + 新しい質問)を VIEWER_KEY で暗号化して workflow_dispatch の入力 box に入れて送る
→ ここで復号し、ランナーの中の Qwen2.5-7B-Instruct(notam_ai_fix.py と同じモデル・費用ゼロ)に答えさせる
→ 返事を暗号化して OUT(chat/<req>.json.enc)に書く。ワークフローが chat ブランチに push し、ページが読みに来る。
公開リポジトリなので、会話の平文はログにも入力にも出さない(入力・返事とも暗号化。ログには長さと時間だけ)。

入力(復号後の JSON): {"req": "...", "messages": [{"role": "user"|"assistant", "content": "..."}], "summary": true|false}
出力(暗号化前の JSON): {"req", "reply", "model", "took_s", "at"} または {"req", "error", "at"}

使い方(ワークフローから):
  CHAT_BOX=<暗号化した入力> VIEWER_KEY=... python qwen_chat.py --model <gguf> --out chat/<req>.json.enc [--summary-file 今日のまとめ.md]
"""

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

import data_crypt

MAX_MESSAGES = 24             # 古いやりとりは捨てる(入力の長さと考える時間を抑える)
MAX_CHARS = 12000
SUMMARY_CHARS = 2500          # 渡す「今日のまとめ」の上限(長いと読むのに時間がかかる)

SYSTEM = """あなたは Qwen。日本語で、簡潔に答えるアシスタントです。
利用者は、中国周辺の航行警報(中国海事局の航行警告)・NOTAM・報道を地図に表示するビューワ(geoplot)を運用しています。
毎日、警報が本文どおりに地図に描けているかを点検し、描けていないものは、あなた(Qwen)が本文から図形を読み直して直しています。
分からないこと・確かめられないことは、推測で答えずに「分からない」と言ってください。座標や数字を作らないでください。
座標の 30-34.68N は「北緯30度34.68分」(度-分.分)で、秒ではありません。時刻の 092320UTC は「9日23時20分 UTC」です。
「参考(決まった手順で読んだ結果)」があるときは、座標・期間・収集済みかどうかはそれをそのまま使ってください。"""


def summary_context(path):
    """日次まとめ(daily_summary.py)から、長い本文の行を除いて渡す。"""
    try:
        md = Path(path).read_text(encoding="utf-8")
    except (OSError, TypeError):
        return ""
    lines = [ln for ln in md.splitlines() if not ln.startswith("- 本文:") and not ln.startswith("記号:")]
    return "\n".join(lines)[:SUMMARY_CHARS]


def build_messages(req, summary=""):
    msgs = [m for m in req.get("messages") or [] if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()]
    msgs = msgs[-MAX_MESSAGES:]
    while len(msgs) > 1 and sum(len(m["content"]) for m in msgs) > MAX_CHARS:
        msgs = msgs[1:]
    if not msgs or msgs[-1]["role"] != "user":
        raise ValueError("最後のメッセージが質問になっていない")
    system = SYSTEM
    if summary:
        system += "\n\n参考: 今日の日次まとめ(点検のエラーと、あなたが直したかどうか)\n" + summary
    return [{"role": "system", "content": system}] + [{"role": m["role"], "content": str(m["content"])} for m in msgs]


def answer(model_path, messages, threads=4, schema=None):
    from llama_cpp import Llama
    llm = Llama(model_path=str(model_path), n_ctx=16384, n_threads=threads, verbose=False, seed=-1)
    # 2026-12-11: 読み込み結果(KV)を覚えておき、前の回と同じところまでは読み直さない(ユーザー指示「質は下げずに速く」)。
    # 入力・モデル・設定は同じなので答えの質は変わらない。遅いのは入力を読むところ(約13トークン/秒)で、
    # 続けての質問は前の回の入力がほぼそのまま頭に付くので、そこを飛ばせる。保存先は暗号化して Actions のキャッシュへ(qwen-chat.yml)
    kv = os.environ.get("QWEN_KV_DIR")
    if kv:
        from llama_cpp import LlamaDiskCache
        llm.set_cache(LlamaDiskCache(kv, capacity_bytes=int(os.environ.get("QWEN_KV_BYTES") or 1_200_000_000)))
    kw = {"response_format": {"type": "json_object", "schema": schema}, "temperature": 0.2} if schema else {"temperature": 0.6}
    out = llm.create_chat_completion(messages=messages, top_p=0.9, max_tokens=1800 if schema else 900, **kw)
    return out["choices"][0]["message"]["content"].strip()


def with_target(messages, ctx):
    """対象の警報があるとき: system に警報の情報と直し方の決まりを足し、例を前に置く(JSON で答えさせる)。"""
    import chat_fix as F
    sys_msg = {"role": "system", "content": messages[0]["content"] + "\n\n" + ctx + "\n" + F.EDIT_RULES}
    ex = []
    for c, q, a in F.EDIT_EXAMPLES:
        ex += [{"role": "user", "content": "(例)\n" + c + "\n\n" + q}, {"role": "assistant", "content": json.dumps(a, ensure_ascii=False)}]
    return [sys_msg] + ex + messages[1:]


def add_reply(model, messages, add, user_text, req_id, res, state=None):
    """英語版にしか出ていない航行警報を足す(chat_fix.find_add_candidate)。返事の文。案は res["proposal"] に。"""
    import chat_fix as F
    if add.get("url") and not F.parse_points(add["text"]):
        body = F.fetch_msa_text(add["url"])          # URL だけ貼られたとき: 記事を読む(取れないこともある)
        print(f"[chat] fetched article chars {len(body)}")
        if body:
            add = {**add, "text": body + "\n" + add["text"]}
    facts = F.facts_for(add["text"], state)
    dup = F.same_area(add["text"], state)
    if dup and not add.get("existing_key"):
        # 2026-12-10: 番号が違っても同じ区域の警報(中国語版)が収集済みなら、足さない(二重に描かない)
        print("[chat] add: same area already collected")
        _k, it = dup[0]
        # 答えは決まっているので、モデルを使わずに書く(番号・状態を確実に入れる。速い)
        return (f"{add['own_id']} は、同じ区域の {it.get('own_id')}(中国語版「{it.get('title')}」)として収集済みです"
                f"(今は{F._status_ja(it, dt.datetime.now(dt.timezone.utc))})。地図に足す必要はありません。\n\n" + facts)
    ctx = facts + "\n\n" + (f"足したい警報: {add['own_id']}(" + ("中国語版は収集済みだが軍事と判定されていない" if add.get("existing_key")
           else "収集していない") + f")\n今日: {dt.datetime.now(dt.timezone.utc):%Y-%m-%d}\n本文:\n" + add["text"][:4000])
    msgs = [{"role": "system", "content": messages[0]["content"] + "\n\n" + ctx + "\n" + F.ADD_RULES}] + messages[1:]
    raw = answer(model, msgs, schema=F.ADD_SCHEMA)
    try:
        ans = json.loads(raw)
    except ValueError:
        ans = {"reply": raw, "activity": "", "periods": [], "timezone": "UNKNOWN"}
    reply = str(ans.get("reply") or "")
    try:
        res["proposal"] = F.propose_add(add, ans, user_text, req_id, Path(model).name)
        print("[chat] add proposal ok")
    except F.Rejected as ex:
        if "期間" in str(ex) or "日付" in str(ex) or "時刻" in str(ex) or "月" in str(ex):
            # 期間だけが確かめられないときは、期間なし(期間不明)で案を出す
            res["rejected_periods"] = ans.get("periods")
            try:
                res["proposal"] = F.propose_add(add, {**ans, "periods": []}, user_text, req_id, Path(model).name)
                reply += f"\n\n(有効期間は確かめられなかったので、期間不明として足す案です: {ex})"
            except F.Rejected as ex2:
                reply += f"\n\n(地図に足せません: {ex2})"
        else:
            reply += f"\n\n(地図に足せません: {ex})"
            print("[chat] add rejected")
    return reply


def last_user(req):
    return next((str(m.get("content") or "") for m in reversed(req.get("messages") or []) if m.get("role") == "user"), "")


def _load(path, key):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--summary-file", default="")
    ap.add_argument("--notam-state", default="", help="notam_out/state_active.json(平文)。警報の番号が出たら直す案を作る")
    ap.add_argument("--msa-state", default="", help="msa_out/state.json(平文)")
    ap.add_argument("--notam-archive", default="", help="notam_out/archive を平文に戻したフォルダ(Archive の NOTAM を探す)")
    a = ap.parse_args(argv)
    key = data_crypt.load_key()
    at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    req_id = ""
    try:
        req = json.loads(data_crypt.decrypt_bytes(os.environ["CHAT_BOX"].encode("utf-8"), key))
        req_id = str(req.get("req") or "")
        messages = build_messages(req, summary_context(a.summary_file) if req.get("summary") else "")
        print(f"[chat] messages {len(messages) - 1}, chars {sum(len(m['content']) for m in messages)}")
        import chat_fix as F
        import notam_route_segments as RS
        idx = RS.load_index()          # AIP の索引(AIPDS_INDEX)。地点名・航空路を Qwen に渡す
        print(f"[chat] aip index {'yes' if idx else 'no'}")
        msa_state = _load(a.msa_state, key)
        cancel = F.find_cancel_candidate(req.get("messages") or [], msa_state)
        add = None if cancel else F.find_add_candidate(req.get("messages") or [], msa_state)
        target = None if (add or cancel) else F.find_target(req.get("messages") or [], _load(a.notam_state, key), msa_state,
                                                                archive_dir=a.notam_archive)
        user_text = "\n".join(str(m.get("content") or "") for m in req.get("messages") or [] if m.get("role") == "user")
        t0 = time.time()
        res = {"req": req_id, "model": Path(a.model).name, "at": at}
        if cancel:
            # 2026-12-10: 英語版の取り消し。答えは決まっているので、モデルを使わずに書く
            print("[chat] cancel navwarn")
            reply, prop = F.cancel_reply_and_proposal(cancel, req_id, Path(a.model).name)
            if prop:
                res["proposal"] = prop
        elif add:
            print("[chat] add navwarn")
            reply = add_reply(a.model, messages, add, user_text, req_id, res, msa_state)
        elif target and F.is_plain_paste(req.get("messages")):
            # 2026-12-11: 収集済みの警報の本文だけが貼られた → 状態を決まった手順で答える(NOTAM も航行警報も同じ形。モデルを使わない)
            kind, tkey, rec = target
            print(f"[chat] paste summary {kind}")
            reply = F.paste_summary(kind, rec)
        elif target:
            kind, tkey, rec = target
            print(f"[chat] target {kind}")
            aip = F.aip_knowledge(kind, rec, user_text, idx)
            raw = answer(a.model, with_target(messages, F.context_for(kind, rec, aip)), schema=F.EDIT_SCHEMA)
            try:
                ans = json.loads(raw)
            except ValueError:
                ans = {"reply": raw, "edit": {"action": "none"}}
            reply = str(ans.get("reply") or "")
            if (ans.get("edit") or {}).get("action") in (None, "none") and len(json.dumps(ans.get("edit") or {})) > 40:
                res["unused_edit"] = ans.get("edit")          # 確かめ用(暗号化した返事の中だけ)
            try:
                prop = F.propose(kind, tkey, rec, ans.get("edit"), user_text, req_id, Path(a.model).name, aip=aip, idx=idx)
                if prop:
                    res["proposal"] = prop
                    print("[chat] proposal ok")
            except F.Rejected as ex:
                reply += f"\n\n(この直し方は使えません: {ex})"
                res["rejected_edit"] = ans.get("edit")          # 確かめ用(暗号化した返事の中だけ)
                print("[chat] proposal rejected")
        elif F.is_plain_paste(req.get("messages")) and re.search(r"(?m)^\s*Q\)", last_user(req)) \
                and F.notam_not_collected(req.get("messages"), _load(a.notam_state, key)):
            num = F.notam_not_collected(req.get("messages"), _load(a.notam_state, key))
            arch = F.find_archived(req.get("messages"), a.notam_archive)      # 2026-12-11: 先に Archive を探す
            if arch:
                print("[chat] notam archived")
                reply = F.paste_summary("notam", arch[0], archived=arch[1])
            else:
                print("[chat] notam not collected")
                reply = f"{num} は収集していません(Archive にもありません。集めているのは中国周辺の NOTAM だけです)。"
        else:
            # 警報の番号が無い会話でも、出てきた航空路・地点名(3文字以上)は AIP の索引から渡す
            aip = F.aip_knowledge("notam", None, messages[-1]["content"], idx)
            if aip["lines"]:
                messages[0] = {"role": "system", "content": messages[0]["content"] + "\n\n参考: AIP(航空路・地点)のデータ\n"
                               + "\n".join(aip["lines"][:-1])}
            # 2026-12-10: 貼られた本文(直近の発言)の座標・期間・同じ区域の収集済みの警報を、決まった手順で読んで渡す
            pasted = next((str(m.get("content") or "") for m in reversed((req.get("messages") or [])[-8:])
                           if m.get("role") == "user" and F.parse_points(m.get("content"))), "")
            facts = F.facts_for(pasted, msa_state) if pasted else ""
            if F.notam_not_collected(req.get("messages"), _load(a.notam_state, key)):
                arch = F.find_archived(req.get("messages"), a.notam_archive)
                if arch:
                    facts = (facts + "\n\n" if facts else "") + "参考(収集の Archive で見つけた NOTAM。これをそのまま使う):\n" \
                        + F.paste_summary("notam", arch[0], archived=arch[1])
            if facts:
                messages[0] = {"role": "system", "content": messages[0]["content"] + "\n\n" + facts}
            reply = answer(a.model, messages)
        took = round(time.time() - t0)
        print(f"[chat] reply chars {len(reply)}, {took}s")
        res.update(reply=reply, took_s=took)
    except Exception as ex:  # noqa: BLE001
        # 例外の文に会話の中身が入ることはない(復号・JSON・モデルの失敗)が、念のため型と短い説明だけ
        msg = f"{type(ex).__name__}: {str(ex)[:200]}"
        print(f"[chat] error {type(ex).__name__}", file=sys.stderr)
        res = {"req": req_id, "error": msg, "at": at}
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data_crypt.encrypt_bytes(json.dumps(res, ensure_ascii=False).encode("utf-8"), key))
    return 0


if __name__ == "__main__":
    sys.exit(main())
