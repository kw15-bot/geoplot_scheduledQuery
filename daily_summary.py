#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
daily_summary.py
================

日次まとめ(2026-12-08)。毎日の点検(notam_check / msa_check / news_check)と、AI(Qwen)による補い
(notam_ai_fix / msa_ai_fix)を1枚にまとめる。並びは大事な順:

  1. エラーの有無とエラーの内容
  2. そのエラーに Qwen が対処できたか(直した / 直せず / 対象外 / まだ読んでいない)
  3. 直せたなら、その結果(読み取った図形)

AI の実行(notam-ai-fix.yml)の最後に動き、notam_out/reports/summary_YYYY-MM-DD.md に書く
(reports.html の「まとめ」タブ)。AI が直したものは点検ではもうエラーにならないので、
AI を動かしたときの元のエラー(ai["issues"])から「直したエラー」として載せる。

使い方:
  python daily_summary.py                 # notam_out/reports/summary_YYYY-MM-DD.md に書く
  python daily_summary.py --stdout        # 書かずに標準出力へ
"""

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

JST = dt.timezone(dt.timedelta(hours=9))
RECENT = dt.timedelta(hours=26)        # この時間内に AI が直したものを「直した」に載せる(1日1回 + 遅れ)
NOTAM_SHAPE_WORDS = ("になっていない", "描けていない", "線の両側")   # notam_ai_fix.shape_issues と同じ

FIXED, FAILED, PARTIAL, PENDING, SAME, OUT = "fixed", "failed", "partial", "pending", "same", "out"
MARK = {FAILED: "❌", PARTIAL: "⚠️", PENDING: "⏳", SAME: "➖", OUT: "・", FIXED: "✅"}
ORDER = {FAILED: 0, PARTIAL: 1, PENDING: 2, SAME: 3, OUT: 4, FIXED: 5}


def _load(p):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def _at(a):
    try:
        t = dt.datetime.fromisoformat(str((a or {}).get("at") or ""))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def _when(a):
    t = _at(a)
    m = str((a or {}).get("model") or "")
    m = "7B" if "7B" in m.upper() else "3B" if "3B" in m.upper() else m
    return (t.astimezone(JST).strftime("%m/%d %H:%M") if t else "") + (f"、{m}" if m else "")


def _pt(p):
    if isinstance(p, dict):
        return " ".join(str(p.get(k)) for k in ("lat", "lon") if p.get(k) is not None) or json.dumps(p, ensure_ascii=False)
    if isinstance(p, (list, tuple)):
        return " ".join(str(x) for x in p)
    return str(p)


def describe_shapes(shapes):
    """AI が読み取った図形(ai["shapes"])を短い日本語に。"""
    out = []
    for s in shapes or []:
        if isinstance(s, str):          # 会話での直し(chat_fix.py)は説明の文
            out.append(s)
            continue
        k = s.get("kind")
        unit = s.get("unit") or ""
        pts = s.get("points") or []
        if k == "polygon":
            out.append(f"多角形 {len(pts)}点(" + " / ".join(_pt(p) for p in pts) + ")")
        elif k == "circle":
            out.append(f"円 中心 {_pt(s.get('center'))} 半径 {s.get('radius')}{unit}")
        elif k in ("band", "line"):
            out.append(f"帯 中心線 {len(pts)}点・片側 {s.get('each_side')}{unit}(" + " / ".join(_pt(p) for p in pts) + ")")
        elif k == "sector":
            out.append(f"扇形 中心 {_pt(s.get('center'))} 半径 {s.get('radius')}{unit} {s.get('from_deg')}°〜{s.get('to_deg')}°")
        elif k == "sector_ends":
            out.append(f"扇形(円弧の両端) 中心 {_pt(s.get('center'))} 点 " + " / ".join(_pt(p) for p in pts)
                       + (f" 半径 {s.get('radius')}{unit}" if s.get("radius") else ""))
        else:
            out.append(json.dumps(s, ensure_ascii=False)[:200])
    return out


def _entry(status, name, issues, qwen, result=None, text=None, where=None, todo=None):
    return {"status": status, "name": name, "issues": list(issues or []), "qwen": qwen,
            "result": result or [], "text": text or "", "where": where or "", "todo": todo or ""}


def _qwen_for(ai, shape_issue, out_reason, recent_ok):
    """今もエラーが残っているものについて、Qwen の状態を (status, 文) で返す。"""
    st = (ai or {}).get("status")
    if st == "rejected":
        return FAILED, f"直せず — {ai.get('reason', '')}({_when(ai)})"
    if st == "accepted" and recent_ok:
        return PARTIAL, f"Qwen の図形を使っているが、まだ指摘が残っている({_when(ai)})"
    if st == "same":
        return SAME, f"Qwen も今の図形と同じ形を読んだ(図形はそのまま。{_when(ai)})"
    if not shape_issue:
        return OUT, f"対象外 — {out_reason}"
    return PENDING, "まだ読んでいない(次の AI 実行で読む。1回の上限を超えた分など)"


# ----------------------------------------------------------------------------- NOTAM
def notam_section(out_dir, now):
    import notam_check as NC
    out = Path(out_dir)
    geojson = _load(out / "notam_cn.geojson")
    if geojson is None:
        return None, []
    active = _load(out / "state_active.json") or {}
    ai_by = {}
    for r in active.values():
        if r.get("ai") and r.get("type") != "C":
            ai_by[r.get("number")] = r["ai"]
    rows = NC.run(geojson)
    entries, known, shown = [], [], set()
    for p, issues, kn in rows:
        num = p.get("number")
        if kn and not issues:
            known.append(f"{num} {p.get('fir')}: {kn}")
        if not issues:
            continue
        shown.add(num)
        shape = [i for i in issues if any(w in i for w in NOTAM_SHAPE_WORDS)]
        if p.get("classification") == "DOM":
            why = "国内(DOM)の NOTAM は AI の対象にしていない"
            shape = []
        else:
            why = "形の読み落とし以外の指摘(辺の交差・面積・Q項からの距離・期間など)で、本文から図形を読み直しても直らない"
        st, q = _qwen_for(ai_by.get(num), shape, why, True)
        e = " ".join(NC.C.e_section(p.get("raw_text"), "").split())
        entries.append(_entry(st, num, issues, q, text=e[:400],
                              where=f"{p.get('fir')} {p.get('q_code') or ''} / 図形: {p.get('geometry_source')}"))
    for num, a in ai_by.items():
        t = _at(a)
        if a.get("status") == "accepted" and num not in shown and t and now - t <= RECENT:
            entries.append(_entry(FIXED, num, a.get("issues") or ["(AI 実行前のエラーの記録なし)"],
                                  f"直した({'会話の指示で。' if a.get('source') == 'chat' else ''}{_when(a)})", describe_shapes(a.get("shapes"))))
    return entries, known


# ----------------------------------------------------------------------------- 航行警報
def navwarn_section(out_dir, now):
    import msa_check as MC
    out = Path(out_dir)
    state, geojson = _load(out / "state.json"), _load(out / "military.geojson")
    if state is None or geojson is None:
        return None
    rows = MC.run(state, geojson, now)
    entries, shown = [], set()
    for item, _feats, issues in rows:
        name = item.get("own_id") or item.get("title") or item.get("url")
        if not issues:
            continue
        shown.add(id(item))
        shape = [s for s in issues if any(w in s for w in MC.SHAPE_ISSUE_WORDS)]
        why = "形の読み落とし以外の指摘(沿岸の範囲外・面積・期間など)で、本文から図形を読み直しても直らない"
        st, q = _qwen_for(item.get("ai"), shape, why, True)
        entries.append(_entry(st, name, issues, q, text=" ".join(str(item.get("raw_text") or "").split())[:400],
                              where=item.get("url") or ""))
    for item in state.values():
        a = item.get("ai") or {}
        t = _at(a)
        if a.get("status") == "accepted" and id(item) not in shown and t and now - t <= RECENT:
            entries.append(_entry(FIXED, item.get("own_id") or item.get("title"),
                                  a.get("issues") or ["(AI 実行前のエラーの記録なし)"],
                                  f"直した({'会話の指示で。' if a.get('source') == 'chat' else ''}{_when(a)})", describe_shapes(a.get("shapes")),
                                  where=item.get("url") or ""))
    return entries


# ----------------------------------------------------------------------------- 報道
def news_section(out_dir, now):
    import news_check as NW
    out = Path(out_dir)
    state = _load(out / "news.json")
    if state is None:
        return None
    r = NW.run(state, now)
    _rows, jodd = NW.jfjb_check(state, out, now)
    entries = []
    why = "報道の収集・点検は Qwen の対象外(人の対応が要る)"
    for sid, meta in sorted((state.get("sources") or {}).items()):
        if meta.get("last_error"):
            fix = ""
            if sid == "weibo" and meta.get("auth_error_at"):
                fix = "PC のブラウザで微博にログインし直して cookie を取り、Secret WEIBO_COOKIE を更新"
            entries.append(_entry(OUT, meta.get("name") or sid,
                                  [f"{meta['last_error']}({meta.get('error_since', '')[:10] or meta.get('last_error_at')} から。"
                                   f"最後に読めた日 {meta.get('last_ok_date') or '-'})"],
                                  f"対象外 — {why}", todo=fix))
    for s in jodd:
        if s.startswith("微博"):
            continue                    # 上の「収集のエラー」と同じ
        entries.append(_entry(OUT, "解放军报", [s], f"対象外 — {why}"))
    for w, it in r["odd"]:
        entries.append(_entry(OUT, it.get("id") or "", [f"{w}: {str(it.get('published') or '')[:16]} {it.get('title') or ''}"],
                              f"対象外 — {why}"))
    return entries


# ----------------------------------------------------------------------------- 書き出し
def _block(e):
    o = [f"### {MARK[e['status']]} {e['name']}"]
    for s in e["issues"]:
        o.append(f"- エラー: **{s}**")
    o.append(f"- Qwen: {e['qwen']}")
    for s in e["result"]:
        o.append(f"- 結果: {s}")
    if e["todo"]:
        o.append(f"- 対応: {e['todo']}")
    if e["where"]:
        o.append(f"- {e['where']}")
    if e["text"]:
        o.append(f"- 本文: {e['text']}")
    return o + [""]


def hidden_list(notam_dir, msa_dir):
    """2026-12-10: 会話で地図から非表示にしている警報(chat_fix.py の hide)。エラーには数えず、参考として出す。"""
    import msa_scraper as M
    import notam_cn_collect as C
    out = []
    for r in (_load(Path(notam_dir) / "state_active.json") or {}).values():
        if r.get("type") != "C" and C.is_hidden(r):
            out.append((r.get("number"), r["hidden"]))
    for it in (_load(Path(msa_dir) / "state.json") or {}).values():
        if M.is_hidden(it):
            out.append((it.get("own_id") or it.get("title"), it["hidden"]))
    return [f"{n}: {(h.get('at') or '')[:10]} に会話で非表示 — {h.get('reason') or '(理由の記録なし)'}" for n, h in out]


def render(sections, known, now, hidden=None):
    day = now.astimezone(JST).strftime("%Y-%m-%d")
    errs = {k: [e for e in v if e["status"] != FIXED] for k, v in sections.items() if v is not None}
    fixed = sum(1 for v in sections.values() if v for e in v if e["status"] == FIXED)
    n_err = sum(len(v) for v in errs.values()) + fixed          # 直したものも「今日あったエラー」に数える
    cnt = {s: sum(1 for v in sections.values() if v for e in v if e["status"] == s) for s in MARK}
    o = [f"# 日次まとめ {day}", "", "## 結論", ""]
    if n_err == 0:
        o.append("- **エラーなし**")
    else:
        o.append(f"- **エラー {n_err} 件**(" + " / ".join(f"{k} {len(sections[k] or [])}" for k in sections
                                                          if sections[k] is not None) + ")")
        o.append(f"- Qwen: 直した {cnt[FIXED]} / 直せず {cnt[FAILED]} / まだ指摘あり {cnt[PARTIAL]} / "
                 f"未読 {cnt[PENDING]} / 同じ形 {cnt[SAME]} / 対象外 {cnt[OUT]}")
        need = [e["name"] for v in sections.values() if v for e in v if e["status"] != FIXED]
        if need:
            o.append("- 人の確認が要るもの: " + "、".join(need))
    missing = [k for k, v in sections.items() if v is None]
    if missing:
        o.append("- 読めなかったデータ: " + "、".join(missing))
    o += ["", "記号: ✅ Qwen が直した / ❌ Qwen でも直せず / ⚠️ Qwen の図形でもまだ指摘あり / ⏳ Qwen がまだ読んでいない / "
          "➖ Qwen も同じ形を読んだ / ・ Qwen の対象外", ""]
    for k, v in sections.items():
        if v is None:
            continue
        o += [f"## {k}({len(v)} 件)", ""]
        if not v:
            o += ["エラーなし", ""]
            continue
        for e in sorted(v, key=lambda e: (ORDER[e["status"]], str(e["name"]))):
            o += _block(e)
    if known:
        o += ["## 参考: NOTAM の既知の対応外(エラーには数えない)", ""] + [f"- {k}" for k in known] + [""]
    if hidden:
        o += ["## 参考: 会話で地図から非表示にしているもの(点検しない。本文が出し直されたら自動で表示に戻る)", ""] \
            + [f"- {k}" for k in hidden] + [""]
    return "\n".join(o).rstrip() + "\n"


def build(notam_dir, msa_dir, news_dir, now):
    notam, known = notam_section(notam_dir, now)
    sections = {"NOTAM": notam, "航行警報": navwarn_section(msa_dir, now), "報道": news_section(news_dir, now)}
    return render(sections, known, now, hidden_list(notam_dir, msa_dir))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--notam-dir", default="notam_out")
    ap.add_argument("--msa-dir", default="msa_out")
    ap.add_argument("--news-dir", default="news_out")
    ap.add_argument("--stdout", action="store_true")
    a = ap.parse_args(argv)
    now = dt.datetime.now(dt.timezone.utc)
    md = build(a.notam_dir, a.msa_dir, a.news_dir, now)
    if a.stdout:
        sys.stdout.write(md)
        return
    rep = Path(a.notam_dir) / "reports"
    rep.mkdir(parents=True, exist_ok=True)
    day = now.astimezone(JST).strftime("%Y-%m-%d")
    (rep / f"summary_{day}.md").write_text(md, encoding="utf-8")
    print(md.split("## 結論", 1)[1].split("記号:", 1)[0].strip())


if __name__ == "__main__":
    main()
