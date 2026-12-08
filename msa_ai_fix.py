#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
msa_ai_fix.py
=============

航行警報(NAVWAR、msa_out/state.json)のうち、描画チェック(msa_check.py)で「形が本文どおりでない」と出たものを、
GitHub Actions のランナーの中で動く小さな AI(notam_ai_fix.LlamaReader、Qwen2.5 GGUF)に読ませて補う(2026-12-07)。
NOTAM 版(notam_ai_fix.py)と同じ考え方:

  - AI に答えさせるのは「区域の形と、本文に書いてある座標・半径・方位」だけ(JSON スキーマで縛る)。
  - 採用するかは決まった手順で確かめる: 座標が本文の座標と同じ値か、半径・方位の数字が単位つきで本文にあるか、
    多角形が3点以上か、面積・範囲(中国沿岸)の上限、本文の座標の半分以上を使っているか。
  - 通れば state の groups(区域ごとの点の並び。円・扇形は msa_scraper と同じく円周の点にする)を置き換え、
    item["ai"] = {status: accepted, model, at, shapes} を付ける(ビューアは警報名を斜体にする)。
  - 今の読み取りとほぼ同じ形なら置き換えない(status: same)。通らなければ status: rejected と理由を残し、
    次の日からは飛ばす(--retry で読み直し)。
  - 収集(msa_scraper.py)は、読み取りを直して形の問題が消えるまで AI の区域を残す(_keep_ai_groups)。

使い方:
  python msa_ai_fix.py --out-dir msa_out --model <gguf> [--limit 8] [--dry-run] [--retry] [--ids 辽航警423/26,...] [--list]
"""

import argparse
import datetime as dt
import json
import math
import os
import re
import sys
from pathlib import Path

import msa_check as K
import msa_scraper as M
from geo_checks import ring_area_km2
from notam_ai_fix import LlamaReader, Rejected, ask, write_output_summary

UNIT_KM = {"KM": 1.0, "NM": 1.852, "M": 0.001}
_UNIT_WORDS = {"KM": r"千米|公里|KM", "NM": r"海里|NM|NMI", "M": r"米|M"}
MAX_RADIUS_KM = 200
SAME_NM = 0.3                  # 今の読み取りと「同じ形」とみなす中心の差

SCHEMA = {
    "type": "object",
    "properties": {"shapes": {"type": "array", "maxItems": 12, "items": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["polygon", "circle", "sector", "sector_ends"]},
            "points": {"type": "array", "items": {"type": "string"}, "maxItems": 40},
            "center": {"type": "string"},
            "radius": {"type": "number"},
            "unit": {"type": "string", "enum": ["KM", "NM", "M"]},
            "from_deg": {"type": "number"},
            "to_deg": {"type": "number"},
        },
        "required": ["kind"],
    }}},
    "required": ["shapes"],
}

SYSTEM = """You read Chinese maritime navigation warnings (航行警告) and list the areas they define. Answer with JSON only.
Rules:
- Copy each coordinate exactly as written in the text, latitude and longitude together as one string (e.g. "38-31.70N 120-54.60E" or "N39°24′35″ E119°13′44″").
- 诸点连线 / 连线范围 / 顺次连接 / 连线内: a polygon with the points in the written order (do not repeat the first point).
- Several areas (区域一/二, A区/B区, ①②, separate brackets, 以及, 另在, 并在) are several shapes.
- 以P为圆心/为中心 with 半径R or R为半径 or R范围: a circle {"kind":"circle","center":P,"radius":R,"unit":...}.
- 以P为圆心，方位A°-B°，半径R的扇形: {"kind":"sector","center":P,"radius":R,"unit":...,"from_deg":A,"to_deg":B}.
- 以V为顶点 with two end points (端点) joined by an arc (圆弧): {"kind":"sector_ends","center":V,"points":[...]} where points are the other corner points in the written order and the LAST TWO are the two arc end points (add radius/unit only if written).
- Units: 海里 = NM, 千米 or 公里 = KM, 米 = M. Use only numbers written in the text; never compute or guess a radius or angle.
- List every area exactly once (do not give the same area both as a polygon and as a sector_ends). Do not leave out any area.
- Ignore dates, times and depths. If there is no area, answer {"shapes":[]}."""

EXAMPLES = [
    ("黄海北部，自9月14日0700时至1700时在38-31.70N120-54.60E、38-26.10N120-50.70E、38-21.32N121-01.47E诸点连线范围内执行军事任务。"
     "另在以38-10.00N 121-30.00E为圆心，半径3海里的圆形区域内实弹射击。禁止驶入。",
     {"shapes": [{"kind": "polygon", "points": ["38-31.70N120-54.60E", "38-26.10N120-50.70E", "38-21.32N121-01.47E"]},
                 {"kind": "circle", "center": "38-10.00N 121-30.00E", "radius": 3, "unit": "NM"}]}),
    ("渤海，7月21日0000时至7月23日2400时，以N 40°10′00″、E 120°10′00″为顶点，正东方向至N40°10′00″、E 120°20′00″，"
     "再至N40°05′00″、E 120°25′00″端点，顶点正南方向至N39°58′00″、E 120°10′00″端点，以顶点为中心半径22公里的部分圆弧将两个端点连接，"
     "形成不规则的闭合范围。该区域内进行实弹射击活动。",
     {"shapes": [{"kind": "sector_ends", "center": "N 40°10′00″、E 120°10′00″", "radius": 22, "unit": "KM",
                  "points": ["N40°10′00″、E 120°20′00″", "N40°05′00″、E 120°25′00″", "N39°58′00″、E 120°10′00″"]}]}),
    ("渤海，9月6日0000时至9月7日2400时，以N 40°10′00″、E 120°10′00″为顶点，正东方向至正南、圆心角为90°的扇形区域。"
     "该扇形区域所对应圆弧的2个端点坐标分别为N 40°10′00″、E 120°25′00″和N 39°59′00″、E 120°10′00″。",
     {"shapes": [{"kind": "sector_ends", "center": "N 40°10′00″、E 120°10′00″",
                  "points": ["N 40°10′00″、E 120°25′00″", "N 39°59′00″、E 120°10′00″"]}]}),
    ("东海，12月3日0800时至1600时，以31-24.54N/121-48.16E为圆心，方位158°-194°，半径5千米的扇形海域内进行实弹射击。",
     {"shapes": [{"kind": "sector", "center": "31-24.54N/121-48.16E", "radius": 5, "unit": "KM",
                  "from_deg": 158, "to_deg": 194}]}),
]

SHAPE_WORDS = re.compile(r"圆心|中心|半径|范围|圆形|扇形|圆弧")


# ----------------------------------------------------------------------------- 本文
def _norm(raw):
    return M.convert_chinese_labels(M.normalize_symbols(raw or ""))


def prep_text(raw):
    return re.sub(r"\s+", " ", M.normalize_symbols(raw or "")).strip()


def text_points(raw):
    """本文の座標(緯度と経度の組)。msa_scraper._prepare_points の最初の段と同じ(円・扇形に広げる前)。"""
    text = _norm(raw)
    pts, lat, lon = [], None, None
    for tok in M.extract_tokens(text):
        if tok["axis"] == "point":
            a, b = tok["value"]
            pts.append({"lat": a, "lon": b, "raw": tok["raw"], "fmt": tok["fmt"], "start": tok["start"], "end": tok["end"]})
            continue
        if tok["axis"] == "lat":
            lat = tok
        elif tok["axis"] == "lon":
            lon = tok
        if lat and lon:
            if M._valid_lat(lat["value"]) and M._valid_lon(lon["value"]):
                pts.append({"lat": lat["value"], "lon": lon["value"], "raw": lat["raw"] + " " + lon["raw"],
                            "fmt": lat["fmt"], "start": min(lat["start"], lon["start"]), "end": max(lat["end"], lon["end"])})
            lat = lon = None
    return pts


def _key(p):
    return (round(p["lat"], 4), round(p["lon"], 4))


def _value_in_text(value, unit, text):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    u = str(unit or "").upper()
    if u not in UNIT_KM or v <= 0:
        return False
    for uu, words in _UNIT_WORDS.items():       # 同じ長さなら単位を換えた答えも認める(本文 500米、答え 0.5KM)
        for m in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:" + words + r")", text):
            if abs(float(m.group(1)) * UNIT_KM[uu] - v * UNIT_KM[u]) <= 1e-9 * max(1.0, v * UNIT_KM[u]) + 1e-9:
                return True
    return False


def _deg_in_text(value, text):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return any(abs(float(m.group(1)) - v) < 1e-6 for m in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)\s*°", text))


def _point(tok, tpts):
    """答えの座標1つ → 本文の座標(同じ値のもの)。無ければ Rejected。"""
    got = M.parse_coordinate_text(str(tok or ""))
    if len(got) != 1:
        raise Rejected(f"座標として読めない {tok}")
    k = _key(got[0])
    for p in tpts:
        if _key(p) == k:
            return p
    raise Rejected(f"本文に無い座標 {tok}")


def _bearing(c, p):
    dy = (p["lat"] - c["lat"]) * 111.32
    dx = (p["lon"] - c["lon"]) * 111.32 * math.cos(math.radians(c["lat"]))
    return math.atan2(dx, dy), math.hypot(dx, dy)


def _copy(p, **kw):
    return {**{k: p[k] for k in ("lat", "lon", "raw", "fmt", "start", "end")}, **kw}


# ----------------------------------------------------------------------------- 答え → groups
def build_from_answer(answer, raw):
    try:
        shapes = json.loads(answer).get("shapes") or []
    except (ValueError, AttributeError):
        raise Rejected("答えが JSON でない")
    if not shapes:
        raise Rejected("形が無い")
    text = M.normalize_symbols(raw or "")
    tpts = text_points(raw)
    if not tpts:
        raise Rejected("本文に座標が無い")
    used, groups, desc = set(), [], []
    for s in shapes:
        kind = s.get("kind")
        if kind in ("circle", "sector", "sector_ends"):
            c = _point(s.get("center"), tpts)
            used.add(_key(c))
            if not SHAPE_WORDS.search(text):
                raise Rejected("本文に円・扇形の記述が無い")
            r_km = None
            if s.get("radius") is not None:
                if not _value_in_text(s.get("radius"), s.get("unit"), text):
                    raise Rejected(f"本文に無い半径 {s.get('radius')}{s.get('unit')}")
                r_km = float(s["radius"]) * UNIT_KM[str(s["unit"]).upper()]
            if kind == "circle":
                if not r_km or r_km > MAX_RADIUS_KM:
                    raise Rejected(f"円の半径がおかしい {s.get('radius')}{s.get('unit')}")
                label = f"{c['raw']}を中心とする半径{s['radius']}{s['unit']}の円(AI)"
                groups.append(M._circle_ring_points(c["lat"], c["lon"], r_km, label, c["start"], c["end"]))
            elif kind == "sector":
                a, b = s.get("from_deg"), s.get("to_deg")
                if not r_km or r_km > MAX_RADIUS_KM or a is None or b is None:
                    raise Rejected("扇形の半径か方位が無い")
                if not (_deg_in_text(a, text) and _deg_in_text(b, text)):
                    raise Rejected(f"本文に無い方位 {a}°-{b}°")
                span = (float(b) - float(a)) % 360 or 360
                label = f"{c['raw']}を中心とする方位{a}°-{b}°・半径{s['radius']}{s['unit']}の扇形(AI)"
                groups.append([_copy(c, fmt="SECTOR", raw=label)] + M._arc_points(
                    c["lat"], c["lon"], r_km, math.radians(float(a)), math.radians(span), label,
                    c["start"], c["end"], include_ends=True))
            else:
                path = [_point(t, tpts) for t in (s.get("points") or [])]
                if len(path) < 2 or _key(path[-2]) == _key(path[-1]):
                    raise Rejected("円弧の端点が2つでない")
                used.update(_key(p) for p in path)
                via, ends = path[:-2], path[-2:]
                (b1, d1), (b2, d2) = _bearing(c, ends[0]), _bearing(c, ends[1])
                r_km = r_km or (d1 + d2) / 2
                if not r_km or r_km > MAX_RADIUS_KM or abs(d1 - d2) > 0.2 * max(d1, d2):
                    raise Rejected("円弧の端点が頂点から同じ距離にない")
                span = (b2 - b1 + math.pi) % (2 * math.pi) - math.pi        # 短い側の弧
                label = f"{c['raw']}を頂点とする円弧(AI)"
                groups.append([_copy(c, fmt="SECTOR", raw=label)] + [_copy(p) for p in via] + [_copy(ends[0])]
                              + M._arc_points(c["lat"], c["lon"], r_km, b1, span, label, c["start"], c["end"])
                              + [_copy(ends[1])])
            desc.append({k: s.get(k) for k in ("kind", "center", "points", "radius", "unit", "from_deg", "to_deg")
                         if s.get(k) is not None})
            continue
        if kind != "polygon":
            raise Rejected(f"知らない形 {kind}")
        pts = []
        for t in s.get("points") or []:
            p = _point(t, tpts)
            used.add(_key(p))
            if not pts or _key(pts[-1]) != _key(p):
                pts.append(p)
        if len(pts) > 1 and _key(pts[0]) == _key(pts[-1]):
            pts = pts[:-1]
        if len({_key(p) for p in pts}) < 3:
            raise Rejected("多角形の点が3つ未満")
        groups.append([_copy(p) for p in pts])
        desc.append({"kind": "polygon", "points": s.get("points")})
    for g in groups:
        ring = [[p["lon"], p["lat"]] for p in M._order_ring_points(g)]
        ring.append(ring[0])
        a = ring_area_km2(ring)
        if a > K.AREA_MAX_KM2:
            raise Rejected(f"面積が大きすぎる({a:,.0f} km²)")
        if any(not (K.BBOX[0] <= p["lat"] <= K.BBOX[1] and K.BBOX[2] <= p["lon"] <= K.BBOX[3]) for p in g):
            raise Rejected("中国沿岸の範囲の外")
    distinct = {_key(p) for p in tpts}
    if len(distinct) >= 2 and len(used & distinct) < math.ceil(len(distinct) * 0.5):
        raise Rejected(f"本文の座標 {len(distinct)} 個のうち {len(used & distinct)} 個しか使っていない")
    return groups, desc


def _used_text_keys(groups, raw):
    """groups が使っている本文の座標(円・円弧の点は除く。円の中心は円周の平均で数える)。"""
    distinct = {_key(p) for p in text_points(raw)}
    used = set()
    for g in groups or []:
        ring = [p for p in g if p.get("fmt") == "CIRCLE"]
        if ring:
            used.add((round(sum(p["lat"] for p in ring) / len(ring), 4), round(sum(p["lon"] for p in ring) / len(ring), 4)))
        used.update(_key(p) for p in g if p.get("fmt") not in ("CIRCLE", "ARC"))
    return used & distinct


def _not_fewer_points(old_groups, new_groups, raw):
    """AI の区域が、今の図形より本文の座標を少なくしか使っていない(区域の読み落とし)なら Rejected。
    辽航警380/26 の試験で、8区域のうち7区域だけを正しく答えた例があった。"""
    old, new = _used_text_keys(old_groups, raw), _used_text_keys(new_groups, raw)
    if len(new) < len(old):
        raise Rejected(f"今の図形が使う本文の座標 {len(old)} 個のうち {len(old - new)} 個を使っていない(区域の読み落とし)")


# ----------------------------------------------------------------------------- 比べる
def _rings(groups):
    out = []
    for g in groups:
        if len(g) >= 3:
            ring = [[p["lon"], p["lat"]] for p in M._order_ring_points(g)]
            out.append(ring + [ring[0]])
    return out


def _centroid(ring):
    pts = ring[:-1]
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def _nm(a, b):
    dy = (a[1] - b[1]) * 60
    dx = (a[0] - b[0]) * 60 * math.cos(math.radians((a[1] + b[1]) / 2))
    return math.hypot(dx, dy)


def compare(old_groups, new_groups):
    """(同じ形か, 説明)。区域ごとに一番近い区域と、中心の差・面積比を比べる。"""
    old, new = _rings(old_groups or []), _rings(new_groups)
    if not old:
        return False, f"これまでの区域なし→{len(new)}区域"
    worst_d, ratios = 0.0, []
    for r in new:
        c = _centroid(r)
        o = min(old, key=lambda x: _nm(_centroid(x), c))
        worst_d = max(worst_d, _nm(_centroid(o), c))
        ratios.append(ring_area_km2(r) / max(ring_area_km2(o), 1e-9))
    same = len(old) == len(new) and worst_d < SAME_NM and all(0.95 <= x <= 1.05 for x in ratios)
    return same, (f"区域 {len(old)}→{len(new)}・中心の差 最大{worst_d:.1f}NM・面積比 "
                  + ",".join(f"{x:.2f}" for x in ratios))


# ----------------------------------------------------------------------------- 対象
def candidates(state, geojson, ids=None, retry=False, now=None):
    if ids:
        return [(k, it, []) for k, it in sorted(state.items()) if it.get("own_id") in ids and it.get("raw_text")]
    now = now or dt.datetime.now(dt.timezone.utc)
    out = []
    key_of = {id(v): k for k, v in state.items()}
    for item, _feats, issues in K.run(state, geojson, now):
        st = (item.get("ai") or {}).get("status")
        if st in ("accepted", "same") or (st == "rejected" and not retry):
            continue
        shape = [s for s in issues if any(w in s for w in K.SHAPE_ISSUE_WORDS)]
        if shape:
            out.append((key_of[id(item)], item, shape))   # shape: 元のエラー(日次まとめ用に ai["issues"] に残す)
    return out


def run(state, geojson, reader, limit=8, ids=None, retry=False, model_name="", log=print):
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    results = []
    for key, it, issues in candidates(state, geojson, ids, retry)[:limit]:
        name = it.get("own_id") or it.get("title") or key
        try:
            answer = ask(reader, prep_text(it.get("raw_text")), bool(text_points(it.get("raw_text"))))
        except Exception as ex:  # noqa: BLE001
            results.append((name, "error", str(ex)))
            log(f"[ai] {name}: AI の実行に失敗 {ex}")
            continue
        try:
            groups, desc = build_from_answer(answer, it.get("raw_text"))
        except Rejected as ex:
            it["ai"] = {"status": "rejected", "model": model_name, "at": now, "reason": str(ex), "answer": answer[:2000], "issues": issues}
            results.append((name, "rejected", str(ex)))
            log(f"[ai] {name}: 使わない — {ex} / 答え {answer[:300]}")
            continue
        try:
            _not_fewer_points(it.get("groups"), groups, it.get("raw_text"))
        except Rejected as ex:
            it["ai"] = {"status": "rejected", "model": model_name, "at": now, "reason": str(ex), "answer": answer[:2000], "issues": issues}
            results.append((name, "rejected", str(ex)))
            log(f"[ai] {name}: 使わない — {ex} / 答え {answer[:300]}")
            continue
        same, cmp = compare(it.get("groups"), groups)
        if same:
            it["ai"] = {"status": "same", "model": model_name, "at": now, "issues": issues}
            results.append((name, "same", cmp))
            log(f"[ai] {name}: 今の読み取りと同じ形 — {cmp}")
            continue
        it["groups"] = groups
        it["points"] = [p for g in groups for p in g]
        it["ai"] = {"status": "accepted", "model": model_name, "at": now, "shapes": desc, "issues": issues}
        results.append((name, "accepted", cmp))
        log(f"[ai] {name}: 地図にした — {cmp} / {json.dumps(desc, ensure_ascii=False)[:300]}")
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", default="msa_out")
    ap.add_argument("--model", default="")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--limit", type=int, default=8)
    ap.add_argument("--ids", default="", help="この警報番号だけ(カンマ区切り。今の読み取りで描けているものも試す。試験用)")
    ap.add_argument("--retry", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    out = Path(a.out_dir)
    state = json.loads((out / "state.json").read_text(encoding="utf-8"))
    geojson = json.loads((out / "military.geojson").read_text(encoding="utf-8"))
    ids = {n.strip() for n in re.split(r"[,，]", a.ids) if n.strip()} or None
    todo = candidates(state, geojson, ids, a.retry)
    print(f"[ai] 航行警報 対象 {len(todo)} 件(上限 {a.limit} 件): " + ", ".join(it.get("own_id") or "?" for _, it, _ in todo[:30]))
    if a.list:
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"n={len(todo)}\n")
        return 0
    if not todo:
        return 0
    if not a.model:
        sys.exit("--model が要ります")
    reader = LlamaReader(a.model, system=SYSTEM, examples=EXAMPLES, schema=SCHEMA)
    res = run(state, geojson, reader, a.limit, ids, a.retry, reader.name)
    write_output_summary(res)
    try:
        with open(os.environ.get("GITHUB_STEP_SUMMARY", os.devnull), "a", encoding="utf-8") as f:
            f.write(f"## AI による航行警報の補い\n\n対象 {len(todo)} 件、試した {len(res)} 件、"
                    f"地図にした {sum(1 for r in res if r[1] == 'accepted')} 件\n\n")
            for name, st, info in res:
                f.write(f"- {name}: {st} {info[:200]}\n")
    except OSError:
        pass
    if a.dry_run:
        print("[ai] 書き込まない(dry-run)")
        return 0
    for it in state.values():
        if (it.get("ai") or {}).get("status") == "accepted" and it.get("raw_text") and it.get("groups"):
            gv = M.assign_group_validities(it["raw_text"], it["groups"])
            if any(gv):
                it["group_validity"] = gv
            else:
                it.pop("group_validity", None)
    M.save_state(str(out / "state.json"), state)
    with open(out / "military.geojson", "w", encoding="utf-8") as f:
        json.dump(M.build_geojson(state), f, ensure_ascii=False, indent=2)
    print("[ai] 書き込んだ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
