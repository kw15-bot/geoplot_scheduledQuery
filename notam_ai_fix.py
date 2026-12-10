#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
notam_ai_fix.py
===============
いつもの読み取り(notam_cn_collect.py)で地図にできなかった NOTAM を、GitHub Actions の中で動かす小さな公開 AI
(Qwen2.5 3B、llama.cpp。無料・外部に送らない)に読ませて補う(2026-12-06、ユーザー指示「A で試してテストまで」。
HANDOFF_NOTAM.md 参照)。

AI にプログラムを書き換えさせることはしない。AI は本文から「区域の頂点の並び」を、本文に書かれた文字のまま
(座標 N220216E1130000 や地点名 GURIN・ZUH)返すだけ。それを機械で厳しく確かめ、全部通ったものだけ使う:
  - 座標は本文に実際に書かれているものだけ。地点名は本文にあり、AIP 索引で座標が引けるものだけ
  - 多角形は3点以上で辺が交差しない。円は半径が上限以内。帯は2点以上
  - 面積が大きすぎない。Q項の中心から離れすぎていない
  - 本文の座標のうち半分以上を使っている(一部だけ拾った形にしない)
通ったものは geometry_source "ai-polygon"、レコードに ai(使ったモデル・頂点の並び)を残す。だめだったものも
ai.status="rejected" と理由を残し、同じ NOTAM を毎日読み直さない(--retry で読み直す)。

使い方:
  python notam_ai_fix.py --out-dir notam_out --model <gguf のパス> [--limit 8] [--dry-run] [--retry] [--numbers A6237/26,...]
  AIPDS_INDEX(地点名を座標にする索引)が無いと、地点名を含む形は作れない(座標だけの形は作れる)。
"""
import argparse
import html
import datetime as dt
import json
import math
import re
import sys
from pathlib import Path

import notam_cn_collect as C
import notam_check as K
from geo_checks import ring_self_intersects, ring_area_km2

SOURCE = "ai-polygon"
DRAWN = ("api", "text-polygon", "route-segment", "aip-chart-line", SOURCE)
MAX_BAND_NM = 60
MAX_FROM_Q_NM = 100            # Q項の半径に足す、中心からの許容距離

SCHEMA = {
    "type": "object",
    "properties": {"shapes": {"type": "array", "maxItems": 8, "items": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["polygon", "circle", "band"]},
            "points": {"type": "array", "items": {"type": "string"}, "maxItems": 40},
            "center": {"type": "string"},
            "radius": {"type": "number"},
            "each_side": {"type": "number"},
            "unit": {"type": "string", "enum": ["KM", "NM", "M"]},
        },
        "required": ["kind"],
    }}},
    "required": ["shapes"],
}

SYSTEM = """You read aviation NOTAM text and list the map shapes it defines. Answer with JSON only.
Rules:
- List EVERY point between "BOUNDED BY" (or "WI") and "BACK TO START" in the written order; never skip or invent one.
- Copy every point exactly as written in the text: a coordinate like N220216E1130000 or 2210N11320E, or a point name.
- For a navigation aid written like NAME 'ABC' VOR/DME or NAME VOR ABC, use its 2-3 letter identifier ABC.
- A closed area is {"kind":"polygon","points":[...]} with the points in the written order (do not repeat the first point at the end).
- A circle is {"kind":"circle","center":"<point>","radius":<number>,"unit":"KM"|"NM"|"M"}.
- A strip "N KM EACH SIDE OF" / "EITHER SIDE OF" a line is {"kind":"band","points":[...],"each_side":<number>,"unit":"KM"|"NM"}.
- An area written as "AREA(BOUNDED BY: ... BACK TO START)", "WI FLW AREA ...", "SEGMENT WI FLW AREA ... CLSD" is a polygon: list its points.
- Ignore a closure of a single route segment between two points (e.g. "W66 SEGMENT ABC-DEF CLSD"), temporary waypoint definitions, frequencies, altitudes and times.
- Coordinates listed after "AREA AS FLW", "WI FLW AREA", "AREA 1:" etc. form a polygon even without "BACK TO START"; several numbered areas are several polygons.
- Use circle or band ONLY when the text says RADIUS / CIRCLE or EACH SIDE / WIDTH, with the number written in the text.
- Never compute or guess a number; use only numbers written in the text.
- If the text defines no shape, answer {"shapes":[]}."""

EXAMPLES = [
    ("A TEMPORARY RESTRICTED AREA ESTABLISHED BOUNDED BY: N300000E1200000-ABCDE-N301000E1203000-HUANGPU 'XYZ' VOR/DME, "
     "BACK TO START. VERTICAL LIMITS:SFC-6000M.",
     {"shapes": [{"kind": "polygon", "points": ["N300000E1200000", "ABCDE", "N301000E1203000", "XYZ"]}]}),
    ("ALL ACFT ARE FORBIDDEN TO FLY INTO THE AREA(BOUNDED BY: N401447E0870152-N375936E0870641-ABCDE-FGHIJ BACK TO START) "
     "AT 11,300M AND ABOVE.",
     {"shapes": [{"kind": "polygon", "points": ["N401447E0870152", "N375936E0870641", "ABCDE", "FGHIJ"]}]}),
    ("THE AREA WITHIN A CIRCLE CENTERED AT N250000E1210000 WITH RADIUS OF 15KM. AND THE AREA WITHIN KILOT-N261000E1191000-"
     "PUDONG VOR PDO WITH EACH SIDE OF 10KM CLSD.",
     {"shapes": [{"kind": "circle", "center": "N250000E1210000", "radius": 15, "unit": "KM"},
                 {"kind": "band", "points": ["KILOT", "N261000E1191000", "PDO"], "each_side": 10, "unit": "KM"}]}),
]


# ----------------------------------------------------------------------------- AI
class LlamaReader:
    """llama.cpp(llama-cpp-python)で GGUF のモデルを読み、答えを JSON の形に縛って返す。"""

    def __init__(self, model_path, threads=4, system=None, examples=None, schema=None):
        from llama_cpp import Llama
        self.system, self.examples, self.schema = system or SYSTEM, examples or EXAMPLES, schema or SCHEMA
        self.name = Path(model_path).name
        self.llm = Llama(model_path=str(model_path), n_ctx=8192, n_threads=threads, verbose=False, seed=0)

    def __call__(self, e_text):
        msgs = [{"role": "system", "content": self.system}]
        for q, a in self.examples:
            msgs += [{"role": "user", "content": q}, {"role": "assistant", "content": json.dumps(a, ensure_ascii=False)}]
        msgs.append({"role": "user", "content": e_text})
        out = self.llm.create_chat_completion(messages=msgs, temperature=0, max_tokens=3000,
                                              response_format={"type": "json_object", "schema": self.schema})
        return out["choices"][0]["message"]["content"]


# ----------------------------------------------------------------------------- 確かめる
def _text_coords(e_text):
    """本文の座標 {(lon, lat) を丸めたもの}。"""
    t = re.sub(r"(\d)\s+\.(\d)", r"\1.\2", C.clean_e_text(e_text))     # E4625/26「N405104\r\n.3E」
    out = set()
    for m in C._TEXT_COORD.finditer(t):
        pt = C._coord_pt(m)
        if pt:
            out.add((round(pt[0], 5), round(pt[1], 5)))
    return out


def _words(e_text):
    t = html.unescape(C.clean_e_text(html.unescape(e_text or ""))).upper()
    t = C.notam_route_segments._NAVAID.sub(r"\1 ", t)
    t = C._NAVAID_QUOTED_FIRST.sub(r"\1 ", t)
    t = C._NAVAID_NO_QUOTE.sub(r"\1 ", t)
    return set(re.findall(r"[A-Z0-9]+", t)) | set(re.findall(r"'([A-Z0-9]{2,3})'", t))


def prep_text(e_text):
    """AI に渡す前に本文を整える: &apos; などを戻し、改行・空白をまとめ、航法施設は識別記号だけにする
    (LIANSHENGWEI 'ZUH' VOR/DME → ZUH)。座標・地点名の並びはそのまま。"""
    t = html.unescape(C.clean_e_text(html.unescape(e_text or ""))).upper()
    t = re.sub(r"\s+", " ", t)
    t = C.notam_route_segments._NAVAID.sub(r"\1 ", t)
    t = C._NAVAID_QUOTED_FIRST.sub(r"\1 ", t)
    t = C._NAVAID_NO_QUOTE.sub(r"\1 ", t)
    t = re.sub(r"(\d)\s+\.(\d)", r"\1.\2", t)
    t = re.sub(r" *- *", "-", t)
    return re.sub(r"\s+", " ", t).strip()


def write_output_summary(res):
    """結果を GITHUB_OUTPUT の summary(1行の JSON)に書く。ワークフローの最後の通知(ai_notify.py)が使う。
    'same'(今の読み取りと同じ形)は数えない。"""
    import os
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    out = {"ok": [r[0] for r in res if r[1] == "accepted"],
           "ng": [[r[0], (r[2] or "")[:60]] for r in res if r[1] in ("rejected", "error")]}
    with open(path, "a", encoding="utf-8") as f:
        f.write("summary=" + json.dumps(out, ensure_ascii=False) + "\n")


RETRY_HINT = "\n\n(Note: this text contains coordinates. If they define an area, circle or strip, list it.)"


def ask(reader, text, has_coords):
    """AI に聞く。座標があるのに「形なし」と答えたら、一言添えてもう1回だけ聞く。"""
    answer = reader(text)
    if has_coords:
        try:
            empty = not (json.loads(answer).get("shapes"))
        except (ValueError, AttributeError):
            empty = False
        if empty:
            answer = reader(text + RETRY_HINT)
    return answer


class Rejected(Exception):
    pass


def _point(tok, coords, words, idx):
    """答えの1点 → [lon, lat]。本文に無い・索引に無いなら Rejected。"""
    tok = str(tok).strip().upper().replace(" ", "")
    m = C._TEXT_COORD.fullmatch(tok)
    if m:
        pt = C._coord_pt(m)
        if not pt or (round(pt[0], 5), round(pt[1], 5)) not in coords:
            raise Rejected(f"本文に無い座標 {tok}")
        return pt, "coord"
    if not re.fullmatch(r"[A-Z]{2,3}|[A-Z]{5}", tok) or tok not in words:
        raise Rejected(f"本文に無い地点名 {tok}")
    if not idx:
        raise Rejected(f"地点名 {tok} を引く索引が無い")
    uids = idx.by_name.get(tok) or []
    navs = [u for u in uids if idx.kinds.get(u, "WPT") != "WPT"]
    uid = (navs or uids or [None])[0]
    if uid is None:
        raise Rejected(f"索引に無い地点名 {tok}")
    lat, lon = idx.ll(uid)
    return [round(lon, 6), round(lat, 6)], "name"


def _to_nm(v, unit):
    return C._to_nm(float(v), (unit or "NM").upper())


_UNIT_WORDS = {"KM": r"KM|KMS|KILOMET(?:ER|RE)S?", "NM": r"NM|NMI|NAUTICAL MILES?",
               "M": r"M|METERS?|METRES?"}
_CIRCLE_WORDS = re.compile(r"RADIUS|CIRCLE|CENTRED|CENTERED|CENTER|CENTRE")
_BAND_WORDS = re.compile(r"EACH SIDE|EITHER SIDE|BOTH SIDES|WIDTH|WIDE")


_UNIT_M = {"KM": 1000.0, "NM": 1852.0, "M": 1.0}


def _value_in_text(value, unit, text):
    """半径・幅の数字が、その単位つきで本文に書いてあるか(AI が作った数字を使わないため)。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    u = str(unit or "").upper()
    if u not in _UNIT_M or v <= 0:
        return False
    # 本文の「数字＋単位」と同じ長さなら、単位を換えた答え(本文 500M、答え 0.5KM)も認める(U2960/26)
    for uu, words in _UNIT_WORDS.items():
        for m in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(" + words + r")(?![A-Z])", text):
            if abs(float(m.group(1)) * _UNIT_M[uu] - v * _UNIT_M[u]) <= 1e-6 * max(1.0, v * _UNIT_M[u]):
                return True
    return False


def build_from_answer(answer, e_text, rec, idx):
    """AI の答え(JSON 文字列) → (geometry, 使った頂点の並び)。確かめに通らなければ Rejected。"""
    try:
        shapes = json.loads(answer).get("shapes") or []
    except (ValueError, AttributeError):
        raise Rejected("答えが JSON でない")
    if not shapes:
        raise Rejected("形が無い")
    coords, words = _text_coords(e_text), _words(e_text)
    plain = prep_text(e_text)
    used, rings, desc = set(), [], []
    for s in shapes:
        kind = s.get("kind")
        if kind == "circle":
            pt, _ = _point(s.get("center", ""), coords, words, idx)
            r = _to_nm(s.get("radius") or 0, s.get("unit"))
            if not 0 < r <= C.TEXT_CIRCLE_MAX_NM:
                raise Rejected(f"円の半径がおかしい {s.get('radius')}{s.get('unit')}")
            if not _CIRCLE_WORDS.search(plain) or not _value_in_text(s.get("radius"), s.get("unit"), plain):
                raise Rejected(f"本文に無い円の半径 {s.get('radius')}{s.get('unit')}")
            used.add((round(pt[0], 5), round(pt[1], 5)))
            rings.append(C.circle_ring(pt[1], pt[0], r))
            desc.append({"kind": "circle", "center": s.get("center"), "radius": s.get("radius"), "unit": s.get("unit")})
            continue
        pts = []
        for tok in s.get("points") or []:
            pt, _ = _point(tok, coords, words, idx)
            if not pts or pt != pts[-1]:
                pts.append(pt)
            used.add((round(pt[0], 5), round(pt[1], 5)))
        if kind == "band":
            w = _to_nm(s.get("each_side") or 0, s.get("unit"))
            if len(pts) < 2 or not 0 < w <= MAX_BAND_NM:
                raise Rejected("帯の点か幅がおかしい")
            if not _BAND_WORDS.search(plain) or not _value_in_text(s.get("each_side"), s.get("unit"), plain):
                raise Rejected(f"本文に無い帯の幅 {s.get('each_side')}{s.get('unit')}")
            rings.append(C._corridor_ring(pts, w))
        elif kind == "polygon":
            if len(pts) > 1 and pts[-1] == pts[0]:
                pts = pts[:-1]
            if len({tuple(p) for p in pts}) < 3:
                raise Rejected("多角形の点が3つ未満")
            ring = C._untangle_quad(pts + [pts[0]])
            if ring_self_intersects(ring):
                raise Rejected("多角形の辺が交差する")
            rings.append(ring)
        else:
            raise Rejected(f"知らない形 {kind}")
        desc.append({k: s.get(k) for k in ("kind", "points", "each_side", "unit") if s.get(k) is not None})
    big = max(ring_area_km2(r) for r in rings)
    if big > K.AREA_MAX_KM2:
        raise Rejected(f"面積が大きすぎる({big:,.0f} km²)")
    if len(coords) >= 3 and len(used & coords) < math.ceil(len(coords) * 0.5):
        raise Rejected(f"本文の座標 {len(coords)} 個のうち {len(used & coords)} 個しか使っていない")
    qc = C.parse_qline_coord(rec.get("coordinates"))
    if qc:
        try:
            qr = float(rec.get("radius_nm") or 0)
        except (TypeError, ValueError):
            qr = 0
        for r in rings:
            d = C.nm_between(C.ring_centroid(r), qc)
            if d > qr + MAX_FROM_Q_NM:
                raise Rejected(f"Q項の中心から {d:.0f}NM 離れている")
    geom = {"type": "Polygon", "coordinates": [rings[0]]} if len(rings) == 1 \
        else {"type": "MultiPolygon", "coordinates": [[r] for r in rings]}
    return geom, desc


# ----------------------------------------------------------------------------- 対象を選ぶ
def candidates(active, numbers=None, retry=False):
    """地図にできていない(DRAWN 以外)で、描画チェックが「本文に形がある」と言う NOTAM。"""
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    for rid, rec in active.items():
        if rec.get("type") == "C" or rec.get("classification") == "DOM" or C.is_hidden(rec):
            continue
        if numbers and rec.get("number") not in numbers:
            continue
        if not numbers and rec.get("geometry_source") in DRAWN:
            continue
        if not retry and not numbers and (rec.get("ai") or {}).get("status") == "rejected":
            continue
        e = C.e_section(rec.get("icao_text"), rec.get("text"))
        if not e.strip():
            continue
        if not numbers and not shape_issues(rec, now):
            continue
        out.append((rid, rec, e))
    return out


def shape_issues(rec, now=None):
    """描画チェック(notam_check)の文のうち、AI が直す対象になるもの(本文に形があるのに描けていない)。
    2026-12-08: 日次まとめ(daily_summary.py)のために、AI を動かしたときの元のエラーとして rec["ai"]["issues"] にも残す。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    feat = C.to_feature(rec, now)
    props = dict(feat["properties"], raw_text=rec.get("icao_text") or rec.get("text"))
    issues, _known = K.check_notam(props, [rec["geometry"]] if rec.get("geometry") else [])
    return [i for i in issues if "になっていない" in i or "描けていない" in i or "線の両側" in i]


def _first_ring(g):
    if not g or g.get("type") not in ("Polygon", "MultiPolygon"):
        return None
    return g["coordinates"][0] if g["type"] == "Polygon" else g["coordinates"][0][0]


def _compare(old, new):
    """試験用: それまでの図形(読み取りで作ったもの)と比べた差。"""
    a, b = _first_ring(old), _first_ring(new)
    if not a or not b:
        return ""
    try:
        d = C.nm_between(C.ring_centroid(a), C.ring_centroid(b))
        ra = ring_area_km2(b) / max(ring_area_km2(a), 1e-9)
    except Exception:  # noqa: BLE001
        return ""
    n_old = len(old["coordinates"]) if old["type"] == "MultiPolygon" else 1
    n_new = len(new["coordinates"]) if new["type"] == "MultiPolygon" else 1
    return f" / 読み取りとの差: 中心 {d:.1f}NM・面積比 {ra:.2f}・図形数 {n_old}→{n_new}"


def run(active, reader, idx, limit=8, numbers=None, retry=False, model_name="", log=print):
    """対象を AI に読ませて、通ったものを active に書き込む。[(番号, "accepted"|"rejected", 内容)] を返す。"""
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    results = []
    for rid, rec, e in candidates(active, numbers, retry)[:limit]:
        num = rec.get("number")
        try:
            issues = shape_issues(rec)
        except Exception:  # noqa: BLE001
            issues = []
        try:
            answer = ask(reader, prep_text(e), bool(_text_coords(e)))
        except Exception as ex:  # noqa: BLE001
            results.append((num, "error", str(ex)))
            log(f"[ai] {num}: AI の実行に失敗 {ex}")
            continue
        try:
            geom, desc = build_from_answer(answer, e, rec, idx)
        except Rejected as ex:
            rec["ai"] = {"status": "rejected", "reason": str(ex), "model": model_name, "at": now, "answer": answer[:600], "issues": issues}
            results.append((num, "rejected", str(ex)))
            log(f"[ai] {num}: 使わない — {ex} / 答え {answer[:200]}")
            continue
        cmp = _compare(rec.get("geometry"), geom) if numbers else ""
        rec["geometry"], rec["geometry_source"] = geom, SOURCE
        qc = C.parse_qline_coord(rec.get("coordinates"))
        ring = geom["coordinates"][0] if geom["type"] == "Polygon" else geom["coordinates"][0][0]
        rec["qline_offset_nm"] = round(C.nm_between(C.ring_centroid(ring), qc), 1) if qc else None
        rec["ai"] = {"status": "accepted", "model": model_name, "at": now, "shapes": desc, "issues": issues}
        results.append((num, "accepted", json.dumps(desc, ensure_ascii=False)))
        log(f"[ai] {num}: 地図にした — {json.dumps(desc, ensure_ascii=False)}{cmp}")
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", default="notam_out")
    ap.add_argument("--model", default="")
    ap.add_argument("--list", action="store_true", help="対象の件数と番号を出すだけ(AI は動かさない。GITHUB_OUTPUT に n=件数)")
    ap.add_argument("--limit", type=int, default=8)
    ap.add_argument("--numbers", default="", help="この番号だけ(カンマ区切り。地図にできているものも試す。試験用)")
    ap.add_argument("--retry", action="store_true", help="前に使わなかった NOTAM も読み直す")
    ap.add_argument("--dry-run", action="store_true", help="書き込まない")
    ap.add_argument("--archive", action="store_true",
                    help="試験用: --numbers の番号を過去分(archive)からも探す。書き込まない(dry-run になる)")
    a = ap.parse_args(argv)
    out = Path(a.out_dir)
    active = C.read_json(out / "state_active.json", {})
    numbers = {n.strip() for n in a.numbers.split(",") if n.strip()} or None
    if a.archive and numbers:
        a.dry_run = True
        have = {r.get("number") for r in active.values()}
        for f in sorted((out / "archive").glob("*.geojson")):
            for ft in C.read_json(f, {}).get("features", []):
                p = ft.get("properties") or {}
                if p.get("number") in numbers and p.get("number") not in have:
                    raw = p.get("raw_text") or ""
                    q = re.search(r"Q\)[^\n]*/(\d{4}[NS]\d{5}[EW])(\d{3})", raw)
                    active[f"archive:{p['number']}"] = {**p, "icao_text": raw, "geometry": ft.get("geometry"),
                                                        "type": p.get("notam_type") or "N",
                                                        "coordinates": q.group(1) if q else None}
                    have.add(p.get("number"))
    todo = candidates(active, numbers, a.retry)
    print(f"[ai] 対象 {len(todo)} 件(1回の上限 {a.limit} 件): " + ", ".join(r.get("number") or "?" for _, r, _ in todo[:30]))
    if a.list:
        import os
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"n={len(todo)}\n")
        return 0
    if not todo:
        return 0
    if not a.model:
        sys.exit("--model が要ります")
    reader = LlamaReader(a.model)
    idx = C.notam_route_segments.load_index()
    res = run(active, reader, idx, a.limit, numbers, a.retry, reader.name)
    ok = [r for r in res if r[1] == "accepted"]
    write_output_summary(res)
    summary = Path(__import__("os").environ.get("GITHUB_STEP_SUMMARY", "/dev/null"))
    try:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## AI による NOTAM の補い\n\n対象 {len(todo)} 件、試した {len(res)} 件、地図にした {len(ok)} 件\n\n")
            for num, st, info in res:
                f.write(f"- {num}: {st} {info[:200]}\n")
    except OSError:
        pass
    if a.dry_run or not numbers and not res:
        print("[ai] 書き込まない(dry-run)" if a.dry_run else "[ai] 変更なし")
        return 0
    C.write_if_changed(out / "state_active.json", active, indent=1)
    now = dt.datetime.now(dt.timezone.utc)
    features = sorted((C.to_feature(r, now) for r in active.values() if r.get("type") != "C" and r.get("geometry")),
                      key=C.sort_key)
    C.write_if_changed(out / "notam_cn.geojson", {"type": "FeatureCollection", "features": features})
    print(f"[ai] 書き込んだ(地図にした {len(ok)} 件)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
