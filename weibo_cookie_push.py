"""微博の cookie を Chrome の拡張機能(weibo-cookie-ext/)から受け取り、収集(news-collect.yml)が使う cookie.json を作る。
2026-12-10(ユーザー指示「cookie自動取得を何とかしてくれ」、HANDOFF_NOTAM.md §32)。

拡張機能はビューアのパスワードの鍵で暗号化した箱(data_crypt.py の v1)を workflow_dispatch の入力 box で送ってくる。
ここで開いて、東部戦区の微博を1回読んでログインできるか確かめ、使えるときだけ書く(書いたファイルは Actions の
キャッシュに保存される。リポジトリには置かない)。cookie の値はログに出さない。終了コード: 0 = 書いた / 1 = 使えない。

    BOX=… VIEWER_KEY=… WEIBO_COOKIE=… python weibo_cookie_push.py --out cookie.json
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path

import data_crypt
import news_collect as nc

MAX_AGE = dt.timedelta(hours=24)   # 古い箱(待たされていた・使い回し)は受け付けない


def receive(box, key, secret, now=None, get=None):
    """箱 → 書く内容(dict)。使えなければ ValueError。get は試験用(url, jar → 応答)。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        d = json.loads(data_crypt.decrypt_bytes(box.encode(), key).decode("utf-8"))
    except Exception:
        raise ValueError("箱を開けられない(拡張機能に入れたビューアのパスワードが違う)") from None
    cookie = str(d.get("cookie") or "").strip()
    if not any(p.startswith("SUB=") for p in cookie.split("; ")):
        raise ValueError("cookie に SUB が無い(Chrome で微博にログインしていない)")
    try:
        sent = dt.datetime.fromisoformat(str(d.get("sent_at")).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("送った時刻が無い") from None
    if not (-dt.timedelta(minutes=10) < now - sent < MAX_AGE):
        raise ValueError(f"古い箱(送ったのは {d.get('sent_at')})")
    jar = nc.WeiboCookies(cookie)
    get = get or (lambda url, jar: nc._weibo_get(url, None, jar=jar))
    acct = nc.WEIBO_ACCOUNTS[0]
    try:
        data = get(nc.WEIBO_LIST.format(uid=acct["uid"]), jar)
    except nc.WeiboAuthError as e:
        raise ValueError(f"この cookie では微博にログインできない({e})") from None
    if not (data.get("data") or {}).get("list"):
        raise ValueError("ログインはできたが投稿を読めなかった")
    sent_iso = sent.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
    return {"secret_hash": hashlib.sha256(secret.strip().encode()).hexdigest(), "cookie": jar.header(),
            "updated_at": now.isoformat(timespec="seconds"), "since": sent_iso, "pushed": True,
            "push_id": hashlib.sha256((cookie + sent_iso).encode()).hexdigest()[:12],
            "sub_expires": d.get("sub_expires")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    try:
        out = receive(os.environ.get("BOX", ""), data_crypt.load_key(), os.environ.get("WEIBO_COOKIE", ""))
    except ValueError as e:
        print(f"[weibo-push] 使わない: {e}", file=sys.stderr)
        return 1
    p = Path(a.out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"[weibo-push] 受け取った(送信 {out['since']}・SUB の期限 {out['sub_expires'] or '不明'})。次の収集から使う", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
