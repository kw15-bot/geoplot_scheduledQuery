#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai_notify.py — AI による補い(notam_ai_fix.py / msa_ai_fix.py)の結果を ntfy に1通で送る(2026-12-07)。

notam-ai-fix.yml の最後のジョブが、各ジョブの summary(JSON 1行: {"ok": [番号], "ng": [[番号, 理由]]})を
環境変数 AI_NOTAM / AI_NAVWAR で渡す。どちらも何も試していなければ送らない。
日次レポート(reports/*.md)は暗号化して保存されるだけで、ユーザーは Claude を介さないと読めないため、
直した・直せなかったはここで知らせる。
"""
import datetime as dt
import json
import os
import sys

import webpush

JST = dt.timezone(dt.timedelta(hours=9))


def _load(name):
    try:
        d = json.loads(os.environ.get(name) or "{}")
    except ValueError:
        d = {}
    return d.get("ok") or [], d.get("ng") or []


def message(notam, navwarn):
    lines = []
    for label, (ok, ng) in (("NOTAM", notam), ("航行警報", navwarn)):
        if ok:
            lines.append(f"{label} 直した {len(ok)}件: " + ", ".join(ok))
        if ng:
            lines.append(f"{label} 直せず {len(ng)}件: " + ", ".join(f"{n}（{why}）" for n, why in ng))
    return "\n".join(lines)


def main():
    text = message(_load("AI_NOTAM"), _load("AI_NAVWAR"))
    if not text:
        print("AI は何も試していないので送らない")
        return 0
    day = dt.datetime.now(JST).strftime("%m/%d")
    st = webpush.send_ntfy({"ntfy_title": f"AI 補い {day}（斜体が AI の図形）", "body": text,
                            "priority": 3, "tags": ["robot"]})
    print(f"ntfy: {st}")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
