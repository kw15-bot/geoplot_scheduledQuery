#!/usr/bin/env python3
"""pages_check.py — 公開後に、公開サイトが今回の版に切り替わったかを確かめる(2026-12-17)。

pages-deploy.yml の最後に動く。公開サイトの reports_index.json をキャッシュ回避つき(?v=時刻)で取り、
build(実行番号-試行)が今回の EXPECT_BUILD と同じになるまで最大3分待つ。
切り替わらないとき、公開サイトの generated(公開した時刻)から40分以上たっていれば ntfy に知らせる
(40分ちょうどの回と、そのあと2時間おき。10分おきの公開で何度も送らないため)。
中身(データ)には触れない。読むのは公開の時刻と番号だけ。
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.request

JST = dt.timezone(dt.timedelta(hours=9))
SITE_URL = "https://kw15-bot.github.io/geoplot_scheduledQuery/"
STALE_MIN = 40        # これ以上古いと知らせる(分)
REPEAT_MIN = 120      # 知らせ直す間隔(分)
STEP_MIN = 10         # 公開の間隔(分)。この幅の回だけ送る


def fetch_index(base, now_ms):
    url = base.rstrip("/") + f"/reports_index.json?v={now_ms}"
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "pages-check"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def age_minutes(generated, now):
    """'2026-12-17 06:12 JST' → now からの分。読めなければ None。"""
    try:
        t = dt.datetime.strptime(generated.replace(" JST", ""), "%Y-%m-%d %H:%M").replace(tzinfo=JST)
    except (AttributeError, ValueError):
        return None
    return (now - t).total_seconds() / 60


def should_notify(age):
    if age is None or age < STALE_MIN:
        return False
    return (age - STALE_MIN) % REPEAT_MIN < STEP_MIN


def check(expect, base=SITE_URL, fetch=fetch_index, sleep=time.sleep, now=lambda: dt.datetime.now(JST),
          tries=10, wait=20, notify=None):
    """切り替わったら ('ok', live)、切り替わらなければ ('stale', live)。live は最後に読めた reports_index。"""
    live = None
    for i in range(tries):
        try:
            live = fetch(base, int(now().timestamp() * 1000))
            if live.get("build") == expect:
                return "ok", live
        except Exception as e:   # 一時的な失敗は待って読み直す
            print(f"[pages_check] read failed: {e}", file=sys.stderr)
        if i < tries - 1:
            sleep(wait)
    age = age_minutes((live or {}).get("generated"), now())
    if should_notify(age) and notify:
        notify({"ntfy_title": "公開サイトの更新が止まっています",
                "body": f"公開サイトの内容が {int(age)} 分前({live.get('generated')})のままです。Pages deploy は成功しています。",
                "priority": 4, "tags": ["warning"]})
    return "stale", live


def main():
    expect = os.environ.get("EXPECT_BUILD", "")
    base = os.environ.get("SITE_URL") or SITE_URL
    import webpush
    st, live = check(expect, base, notify=lambda p: print(f"ntfy: {webpush.send_ntfy(p)}"))
    got = (live or {}).get("build"), (live or {}).get("generated")
    if st == "ok":
        print(f"live site switched to {expect} ({got[1]})")
        return 0
    print(f"::warning::live site still at build={got[0]} generated={got[1]} (expected {expect})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
