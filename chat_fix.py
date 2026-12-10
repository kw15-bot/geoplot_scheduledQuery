#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
chat_fix.py
===========

「Qwen との会話」(qwen.html)から、エラーのある警報 1件の **描画だけ** を直す(2026-12-09、ユーザー指示)。
Qwen に任せるのは「人の指示 → その警報の図形(形と座標)」の読み替えだけ。プログラム(読み取りの規則)は書き換えない。

流れ:
  1. 会話に警報の番号(NOTAM: A1234/26、航行警報: 辽航警480/26)が出てきたら、その本文・今の図形・点検のエラーを
     Qwen に見せる(context_for)。Qwen は返事と一緒に、直すなら直した後の図形全体を JSON で答える。
  2. propose(): 決まった手順で確かめる。座標は「本文・今の図形・利用者の言葉」に出てくるものだけ、
     半径・幅・方位の数字も「本文か利用者の言葉」に書いてあるものだけ(Qwen が作った数字は使わない)。
     辺の交差・面積・範囲も確かめる。通れば「案」(前後の図形つき)をページに返す。
  3. ページで前後の図形を見て「直して公開」を押すと、apply() が data ブランチの最新に同じ手順で当て直して push し、
     Pages の公開を起動する(ワークフロー qwen-chat.yml の mode=apply)。
  直した警報は AI 補いと同じ印(NOTAM: geometry_source=ai-polygon、航行警報: ai_read)で、警報名が斜体になる。
  rec["ai"] = {"status": "accepted", "source": "chat", ...}。航行警報は読み取り直しても chat の図形を残す(msa_scraper._keep_ai_groups)。
"""

import datetime as dt
import hashlib
import json
import math
import re
import subprocess
import sys
from pathlib import Path

import data_crypt
import notam_cn_collect as C
import notam_check as NK
from geo_checks import ring_area_km2, ring_self_intersects

TOL = 0.002                    # 座標が「同じ点」とみなす差(度。約200m)
MAX_RADIUS_NM = 300
MAX_BAND_NM = 60
LAT_RANGE, LON_RANGE = (0.0, 60.0), (70.0, 150.0)
PROPOSAL_TTL = dt.timedelta(hours=48)

NOTAM_RE = re.compile(r"(?<![A-Z0-9])([A-Z]\d{4})(?:\s*/\s*(\d{2}))?(?!\d)")
NAVWARN_RE = re.compile(r"([一-鿿]{1,4}航警\s*\d{1,4})(?:\s*/\s*(\d{2}))?")


class Rejected(Exception):
    pass


# ----------------------------------------------------------------------------- 座標
def fmt_pt(lat, lon):
    """Qwen に見せる座標の書き方(度-分.分)。parse_points で読める。"""
    def dm(v, pos, neg, w):
        h = pos if v >= 0 else neg
        v = abs(v)
        d = int(v)
        m = round((v - d) * 60, 2)
        if m >= 60:
            d, m = d + 1, 0.0
        return f"{d:0{w}d}-{m:05.2f}{h}"
    return f"{dm(lat, 'N', 'S', 2)} {dm(lon, 'E', 'W', 3)}"


_DM = re.compile(r"(\d{1,2})\s*[-°]\s*(\d{1,2}(?:\.\d+)?)\s*['′]?\s*([NS])[\s,、/]*(\d{1,3})\s*[-°]\s*(\d{1,2}(?:\.\d+)?)\s*['′]?\s*([EW])", re.I)
_DEC = re.compile(r"(\d{1,2}\.\d+)\s*°?\s*([NS])[\s,、/]*(\d{1,3}\.\d+)\s*°?\s*([EW])", re.I)
_DEC2 = re.compile(r"([NS])\s*(\d{1,2}\.\d+)\s*°?[\s,、/]*([EW])\s*(\d{1,3}\.\d+)", re.I)


def parse_points(text):
    """文の中の座標を (lat, lon) のリストで。度-分.分・10進・NOTAM の形(N301200E1203000 / 3012N12030E)・
    海事局の形(msa_scraper の読み取り)を読む。"""
    out = []
    t = str(text or "")
    for m in _DM.finditer(t):
        lat = int(m[1]) + float(m[2]) / 60
        lon = int(m[4]) + float(m[5]) / 60
        out.append((-lat if m[3].upper() == "S" else lat, -lon if m[6].upper() == "W" else lon))
    for m in _DEC.finditer(t):
        out.append((float(m[1]) * (-1 if m[2].upper() == "S" else 1), float(m[3]) * (-1 if m[4].upper() == "W" else 1)))
    for m in _DEC2.finditer(t):
        out.append((float(m[2]) * (-1 if m[1].upper() == "S" else 1), float(m[4]) * (-1 if m[3].upper() == "W" else 1)))
    u = t.upper()
    for m in C._TEXT_COORD.finditer(u):
        pt = C._coord_pt(m)
        if pt:
            out.append((pt[1], pt[0]))
    try:
        import msa_ai_fix
        out += [(p["lat"], p["lon"]) for p in msa_ai_fix.text_points(t)]
    except Exception:  # noqa: BLE001
        pass
    return out


def numbers_in(text):
    return {float(x) for x in re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)", str(text or ""))}


# ----------------------------------------------------------------------------- 対象を探す
def _norm_id(s):
    return re.sub(r"\s+", "", s)


def find_target(messages, active, state):
    """会話(新しい利用者の発言から順に)に出てくる警報の番号 → ("notam"|"navwarn", key, rec)。無ければ None。"""
    for m in reversed([m for m in messages if m.get("role") == "user"]):
        t = str(m.get("content") or "")
        for g in NAVWARN_RE.finditer(t):
            base, yy = _norm_id(g[1]), g[2]
            hits = [(k, it) for k, it in (state or {}).items() if it.get("own_id")
                    and _norm_id(it["own_id"]).split("/")[0] == base and (not yy or it["own_id"].endswith("/" + yy))]
            if hits:
                k, it = max(hits, key=lambda kv: str(kv[1].get("first_seen") or ""))
                return "navwarn", k, it
        for g in NOTAM_RE.finditer(t.upper()):
            num, yy = g[1], g[2]
            hits = [(k, r) for k, r in (active or {}).items() if r.get("type") != "C"
                    and str(r.get("number") or "").split("/")[0] == num and (not yy or str(r.get("number")).endswith("/" + yy))]
            if hits:
                k, r = max(hits, key=lambda kv: str(kv[1].get("last_updated") or ""))
                return "notam", k, r
    return None


def text_of(kind, rec):
    return C.e_section(rec.get("icao_text"), rec.get("text")) if kind == "notam" else str(rec.get("raw_text") or "")


def text_hash(kind, rec):
    return hashlib.sha256(text_of(kind, rec).encode("utf-8")).hexdigest()[:16]


def current_rings(kind, rec):
    """今の図形のリング([[lon, lat], ...] のリスト)。"""
    if kind == "notam":
        g = rec.get("geometry") or {}
        if g.get("type") == "Polygon":
            return [g["coordinates"][0]]
        if g.get("type") == "MultiPolygon":
            return [p[0] for p in g["coordinates"]]
        if g.get("type") == "LineString":           # 航空路の区間(route-segment)など。閉じていない
            return [g["coordinates"]]
        if g.get("type") == "MultiLineString":
            return list(g["coordinates"])
        return []
    import msa_scraper as M
    tmp = {**rec, "military": True}
    out = []
    for f in M.build_geojson({"k": tmp})["features"]:
        g = f.get("geometry") or {}
        if g.get("type") == "Polygon":
            out.append(g["coordinates"][0])
        elif g.get("type") == "LineString":
            out.append(g["coordinates"])
        elif g.get("type") == "Point":
            out.append([g["coordinates"]])
    return out


def current_points(kind, rec):
    """今の図形の頂点(円などの曲線は除く)。[(lat, lon)]"""
    if kind == "navwarn":
        return [(p["lat"], p["lon"]) for g in rec.get("groups") or [] for p in g
                if p.get("fmt") not in ("CIRCLE", "ARC") and "AI" not in str(p.get("raw") or "")]
    out = []
    for r in current_rings(kind, rec):
        if len(r) <= 21 or not _closed(r):
            out += [(p[1], p[0]) for p in r]
    return out


def issues_of(kind, rec, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        if kind == "notam":
            feat = C.to_feature(rec, now)
            props = dict(feat["properties"], raw_text=rec.get("icao_text") or rec.get("text"))
            return NK.check_notam(props, [rec["geometry"]] if rec.get("geometry") else [])[0]
        import msa_check as MC
        import msa_scraper as M
        tmp = {**rec, "military": True}
        return MC.check_item(tmp, M.build_geojson({"k": tmp})["features"])
    except Exception:  # noqa: BLE001
        return []


def _uniq(pts):
    out = []
    for p in pts:
        if not any(abs(p[0] - q[0]) < 1e-6 and abs(p[1] - q[1]) < 1e-6 for q in out):
            out.append(p)
    return out


def _closed(r):
    return len(r) > 2 and r[0] == r[-1]


def context_for(kind, rec, aip=None):
    """Qwen に見せる対象の警報の情報。aip: aip_knowledge() の結果(AIP の地点と航空路)。"""
    name = rec.get("number") if kind == "notam" else rec.get("own_id")
    lines = [f"対象の警報: {name}({'NOTAM' if kind == 'notam' else '航行警報'})", "本文:", text_of(kind, rec)[:1800]]
    tp = _uniq(parse_points(text_of(kind, rec)))
    if tp:
        lines.append("本文の座標(この書き方で答える): " + " / ".join(fmt_pt(*p) for p in tp[:40]))
    lines.append("今の図形:")
    if kind == "notam":
        rings = current_rings(kind, rec)
        if not rings:
            lines.append("- なし(地図に描けていない)")
        for i, r in enumerate(rings, 1):
            if not _closed(r):
                lines.append(f"- 図形{i}: 線 " + " → ".join(f"({j}) {fmt_pt(p[1], p[0])}" for j, p in enumerate(r[:40], 1)))
            elif len(r) > 21:
                lines.append(f"- 図形{i}: 円か帯(曲線、{len(r)}点)")
            else:
                lines.append(f"- 図形{i}: 多角形 " + " → ".join(f"({j}) {fmt_pt(p[1], p[0])}" for j, p in enumerate(r[:-1], 1)))
    else:
        if not rec.get("groups"):
            lines.append("- なし(地図に描けていない)")
        for i, g in enumerate(rec.get("groups") or [], 1):
            curve = [p for p in g if p.get("fmt") in ("CIRCLE", "ARC", "SECTOR")]
            if curve:
                lines.append(f"- 区域{i}: 円・扇形({curve[0].get('raw', '')[:60]})")
            else:
                lines.append(f"- 区域{i}: 多角形 " + " → ".join(f"({j}) {fmt_pt(p['lat'], p['lon'])}" for j, p in enumerate(g, 1)))
    iss = issues_of(kind, rec)
    lines.append("点検のエラー: " + ("、".join(iss) if iss else "なし"))
    if aip and aip.get("lines"):
        lines += aip["lines"]
    return "\n".join(lines)


# ----------------------------------------------------------------------------- AIP(地点・航空路)
AIP_NEAR_KM = 600              # 航空路は、警報の近く(この距離まで)の点だけ見せる
AIP_ROUTE_MAX = 40
_RTE_RE = re.compile(r"(?<![A-Z0-9])([A-Z]{1,2}\d{1,4})(?![0-9])")
_NAME_RE = re.compile(r"(?<![A-Z0-9])([A-Z]{2,5})(?![A-Z0-9])")
_KIND_JA = {"VOR": "VOR", "VORDME": "VOR/DME", "NDB": "NDB", "DME": "DME", "WPT": "ウェイポイント"}


def _ref_point(kind, rec):
    pts = current_points(kind, rec) or parse_points(text_of(kind, rec))
    if pts:
        return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    qc = C.parse_qline_coord(rec.get("coordinates")) if kind == "notam" else None
    return (qc[1], qc[0]) if qc else None


def _km(a, b):
    return C.nm_between([a[1], a[0]], [b[1], b[0]]) * 1.852


def aip_knowledge(kind, rec, user_text, idx):
    """警報の本文と利用者の言葉に出てくる地点名・航空路を AIP の索引で引く。
    返す: {"lines": Qwen に見せる文, "names": {名前: [lat, lon]}}。索引が無ければ空。"""
    if not idx:
        return {"lines": [], "names": {}}
    import notam_ai_fix
    text = text_of(kind, rec) if rec else ""
    words = (notam_ai_fix._words(text) if rec and kind == "notam" else set()) \
        | {w for w in _NAME_RE.findall(str(user_text or "").upper()) if rec or len(w) >= 3}
    ref = _ref_point(kind, rec) if rec else None

    def pick(uids):
        if not uids:
            return None
        return min(uids, key=lambda u: _km(idx.ll(u), ref)) if ref else uids[0]

    names, out = {}, []
    for w in sorted(words):
        u = pick(idx.by_name.get(w) or [])
        if u is None or (ref and _km(idx.ll(u), ref) > 2000):
            continue
        names[w] = list(idx.ll(u))
        out.append(f"{w}({_KIND_JA.get(idx.kinds.get(u, 'WPT'), idx.kinds.get(u))}) {fmt_pt(*idx.ll(u))}")
    lines = []
    if out:
        lines.append("AIP の地点(座標の代わりに名前で答えてよい): " + " / ".join(out[:40]))
    rtes = sorted({r for r in _RTE_RE.findall(text.upper() + " " + str(user_text or "").upper()) if r in idx.graph})
    for r in rtes[:4]:
        import notam_route_segments as RS
        g = idx.graph[r]
        chains = _route_chains_uids(g)
        seq = []
        for ch in chains:
            near = [u for u in ch if not ref or _km(idx.ll(u), ref) <= AIP_NEAR_KM]
            if near:
                seq.append(near)
        shown = 0
        parts = []
        for ch in seq:
            items = []
            for u in ch[:AIP_ROUTE_MAX - shown]:
                nm = idx.points[u][0]
                names.setdefault(nm, list(idx.ll(u)))
                items.append(f"{nm} {fmt_pt(*idx.ll(u))}")
            shown += len(items)
            parts.append(" → ".join(items))
            if shown >= AIP_ROUTE_MAX:
                break
        if parts:
            lines.append(f"航空路 {r}(警報の近くの部分、並び順): " + " / ".join(parts))
    if lines:
        lines.append("(航空路の区間の線は {\"kind\":\"route\",\"route\":\"W66\",\"from\":地点名,\"to\":地点名} で答えられる)")
    return {"lines": lines, "names": names, "routes": rtes}


def _route_chains_uids(g):
    """notam_route_segments._route_chains と同じたどり方で、点の uid の列を返す。"""
    seen, chains = set(), []
    ends = [u for u in g if len(g[u]) != 2] or list(g)[:1]
    for start in ends:
        for nxt in g[start]:
            if frozenset((start, nxt)) in seen:
                continue
            path, prev, cur = [start], start, nxt
            seen.add(frozenset((prev, cur)))
            while True:
                path.append(cur)
                if len(g[cur]) != 2:
                    break
                nx = [n for n in g[cur] if n != prev][0]
                if frozenset((cur, nx)) in seen:
                    path.append(nx)
                    break
                seen.add(frozenset((cur, nx)))
                prev, cur = cur, nx
            chains.append(path)
    return chains


def expand_routes(shapes, idx, names):
    """{"kind":"route",...} を、索引で航空路に沿った {"kind":"line","points":[座標の文字列]} に置き換える。
    置き換えた点は names(使ってよい点)にも足す。"""
    out = []
    for s in shapes:
        if s.get("kind") != "route":
            out.append(s)
            continue
        if not idx:
            raise Rejected("航空路の索引が無いので、航空路の線は作れない")
        import notam_route_segments as RS
        r = str(s.get("route") or "").upper().replace(" ", "")
        g = idx.graph.get(r)
        if not g:
            raise Rejected(f"航空路 {r} が AIP の索引に無い")
        la, lb = RS._resolve(g, idx, str(s.get("from") or "").upper()), RS._resolve(g, idx, str(s.get("to") or "").upper())
        if la is None or lb is None:
            raise Rejected(f"航空路 {r} の上に {s.get('from')} か {s.get('to')} が無い")
        pts = RS._path(g, idx, la, lb)
        if not pts:
            raise Rejected(f"航空路 {r} で {s.get('from')} から {s.get('to')} までつながっていない")
        for k, p in enumerate(pts):
            names[f"__route_{r}_{k}"] = [p[0], p[1]]
        out.append({"kind": "line", "points": [fmt_pt(p[0], p[1]) for p in pts], "route": f"{r} {s.get('from')}-{s.get('to')}"})
    return out


# ----------------------------------------------------------------------------- Qwen の答え → 図形
EDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "edit": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["none", "remove_points", "reorder", "add_point", "move_point", "redraw"]},
            "area": {"type": "integer"},
            "indices": {"type": "array", "items": {"type": "integer"}, "maxItems": 40},
            "order": {"type": "array", "items": {"type": "integer"}, "maxItems": 60},
            "after": {"type": "integer"},
            "index": {"type": "integer"},
            "point": {"type": "string"},
            "shapes": {"type": "array", "maxItems": 12, "items": {"type": "object", "properties": {
                "kind": {"type": "string", "enum": ["polygon", "circle", "band", "sector", "line", "route"]},
                "route": {"type": "string"},
                "from": {"type": "string"},
                "to": {"type": "string"},
                "points": {"type": "array", "items": {"type": "string"}, "maxItems": 60},
                "center": {"type": "string"},
                "radius": {"type": "number"},
                "each_side": {"type": "number"},
                "unit": {"type": "string", "enum": ["KM", "NM", "M"]},
                "from_deg": {"type": "number"},
                "to_deg": {"type": "number"},
            }, "required": ["kind"]}},
        }, "required": ["action"]},
    },
    "required": ["reply", "edit"],
}

EDIT_RULES = """
いまの会話には、上の「対象の警報」がある。答えは JSON で {"reply": 日本語の返事, "edit": {...}}。
- 利用者がこの警報の図形を直すように頼んだときだけ edit を書く。頼まれていなければ {"action": "none"}。
- 今の図形の点を直すときは、番号で答える(「n番目の点」は今の図形の (n) の点。area は図形/区域の番号、ふつう 1):
  点を消す {"action":"remove_points","area":1,"indices":[消す点の番号,...]}
  順番を変える {"action":"reorder","area":1,"order":[新しい順に並べた点の番号,...]}(全部の点の番号を書く)
  点を足す {"action":"add_point","area":1,"after":この番号の点の後に,"point":座標}
  点を動かす {"action":"move_point","area":1,"index":点の番号,"point":新しい座標}
- 形を作り直すとき(円にする・描けていない警報を描くなど)は {"action":"redraw","shapes":[...]} に直した後の図形全体を書く:
  多角形 {"kind":"polygon","points":[座標,...]}、円 {"kind":"circle","center":座標,"radius":数,"unit":"NM"|"KM"|"M"}、
  帯 {"kind":"band","points":[座標,...],"each_side":数,"unit":...}、扇形 {"kind":"sector","center":座標,"radius":数,"unit":...,"from_deg":数,"to_deg":数}、
  線 {"kind":"line","points":[座標,...]}、航空路の区間 {"kind":"route","route":"W66","from":地点名,"to":地点名}(線は航空路に沿って作られる)。
- 「AIP の地点」「航空路」に出てくる地点は、座標の代わりに名前(例 PDO、KILOT)で書いてよい。AIP に無い地点名は使わない。
- 座標は「本文の座標」「今の図形」「利用者の言葉」に出てくるものだけを、上と同じ書き方(例 30-12.30N 120-30.00E)で写す。作らない。
  「n番目の点」は今の図形の (n) の点のこと。(n) の番号そのものは書かない。
- 半径・幅・方位の数字は、本文か利用者の言葉に書いてあるものだけ。
- reply には、何をどう直す案か、または質問への答えを書く。質問に答えるときは、答えの中身(地点の名前と座標など)を reply の中に
  全部書く(「以下の通り」で終わらせない。edit には書かない)。直す案は、利用者が画面で確かめてから公開される。"""

EDIT_EXAMPLES = [
    ("対象の警報: X1000/26(NOTAM)\n本文:\nAREA: N300000E1200000-N300000E1210000-N310000E1200000-N310000E1210000.\n"
     "本文の座標(この書き方で答える): 30-00.00N 120-00.00E / 30-00.00N 121-00.00E / 31-00.00N 120-00.00E / 31-00.00N 121-00.00E\n"
     "今の図形:\n- 図形1: 多角形 (1) 30-00.00N 120-00.00E → (2) 30-00.00N 121-00.00E → (3) 31-00.00N 120-00.00E → (4) 31-00.00N 121-00.00E\n"
     "点検のエラー: 多角形の辺が交差している",
     "X1000 の形が蝶ネクタイみたいになってる。3番目と4番目の点を入れ替えて",
     {"reply": "3番目と4番目の点を入れ替えて、四角形に描き直す案です。",
      "edit": {"action": "reorder", "area": 1, "order": [1, 2, 4, 3]}}),
    ("対象の警報: X2000/26(NOTAM)\n本文:\n...\n今の図形:\n- 図形1: 多角形 (1) 20-00.00N 110-00.00E → (2) 20-30.00N 110-30.00E → "
     "(3) 20-30.00N 110-31.00E → (4) 20-00.00N 111-00.00E\n点検のエラー: なし",
     "X2000 の2番目の点は余計だから消して",
     {"reply": "2番目の点を消す案です。", "edit": {"action": "remove_points", "area": 1, "indices": [2]}}),
    ("対象の警報: 辽航警1/26(航行警報)\n本文:\n在以38-10.00N 121-20.00E为中心、半径5海里的圆形海域内进行实弹射击。\n"
     "本文の座標(この書き方で答える): 38-10.00N 121-20.00E\n今の図形:\n- なし(地図に描けていない)\n点検のエラー: 円・円弧・扇形の記述があるのに、その形で描けていない",
     "辽航警1 は半径5海里の円だよ。直して",
     {"reply": "38-10.00N 121-20.00E を中心とする半径5海里の円で描く案です。",
      "edit": {"action": "redraw", "shapes": [{"kind": "circle", "center": "38-10.00N 121-20.00E", "radius": 5, "unit": "NM"}]}}),
    ("対象の警報: X1000/26(NOTAM)\n本文:\n...\n今の図形:\n- 図形1: 多角形 ...\n点検のエラー: なし",
     "X1000 ってどういう警報？",
     {"reply": "本文によると…(説明)。図形の直しは頼まれていないので、変えません。", "edit": {"action": "none"}}),
]


def _match(tok, allowed, names=None):
    nm = str(tok or "").strip().upper()
    if names and nm in names:                     # AIP の地点名
        return tuple(names[nm])
    pts = parse_points(tok)
    if not pts:
        raise Rejected(f"座標として読めない「{str(tok)[:40]}」")
    lat, lon = pts[0]
    best = min(allowed, key=lambda q: abs(q[0] - lat) + abs(q[1] - lon), default=None)
    if best is None or abs(best[0] - lat) > TOL or abs(best[1] - lon) > TOL:
        raise Rejected(f"本文・今の図形・あなたの言葉のどこにも無い座標 {fmt_pt(lat, lon)}")
    return best


def _num(v, allowed_nums, what):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise Rejected(f"{what}の数字が無い")
    if x not in allowed_nums:
        raise Rejected(f"本文にもあなたの言葉にも無い{what} {v}")
    return x


def _unit_nm(v, unit):
    return C._to_nm(float(v), str(unit or "NM").upper())


def build(kind, rec, shapes, user_text, names=None):
    """図形の案 → (新しいリング, 当てる関数の材料)。確かめに通らなければ Rejected。
    names: AIP の地点(名前 → [lat, lon])。名前でも答えられ、その座標も使ってよい点になる。"""
    if not shapes:
        raise Rejected("図形が無い")
    names = {k.upper(): v for k, v in (names or {}).items()}
    text = text_of(kind, rec)
    allowed = _uniq(parse_points(text) + current_points(kind, rec) + parse_points(user_text)
                    + [tuple(v) for v in names.values()])
    nums = numbers_in(text) | numbers_in(user_text)
    rings, out = [], []
    for s in shapes:
        k = s.get("kind")
        if k in ("circle", "sector"):
            c = _match(s.get("center", ""), allowed, names)
            r = _num(s.get("radius"), nums, "半径")
            r_nm = _unit_nm(r, s.get("unit"))
            if not 0 < r_nm <= MAX_RADIUS_NM:
                raise Rejected(f"半径がおかしい {r}{s.get('unit')}")
            if k == "circle":
                ring = C.circle_ring(c[0], c[1], r_nm)
                out.append({"kind": "circle", "center": c, "r_nm": r_nm, "label": f"{fmt_pt(*c)} 半径{r:g}{s.get('unit') or 'NM'}"})
            else:
                if kind == "notam":
                    raise Rejected("NOTAM の扇形はまだ扱えない")
                a, b = _num(s.get("from_deg"), nums, "方位"), _num(s.get("to_deg"), nums, "方位")
                ring = _sector_ring(c, r_nm, a, b)
                out.append({"kind": "sector", "center": c, "r_nm": r_nm, "from": a, "to": b,
                            "label": f"{fmt_pt(*c)} 方位{a:g}°-{b:g}° 半径{r:g}{s.get('unit') or 'NM'}"})
        elif k in ("polygon", "band", "line"):
            pts = []
            for t in s.get("points") or []:
                p = _match(t, allowed, names)
                if not pts or p != pts[-1]:
                    pts.append(p)
            if k == "line":
                if kind == "navwarn":
                    raise Rejected("航行警報の線はまだ扱えない")
                if len(pts) < 2:
                    raise Rejected("線の点が2つ未満")
                ring = [[p[1], p[0]] for p in pts]
                out.append({"kind": "line", "points": pts, "label": ("航空路 " + s["route"]) if s.get("route") else f"線 {len(pts)}点"})
            elif k == "band":
                if kind == "navwarn":
                    raise Rejected("航行警報の帯はまだ扱えない")
                w = _num(s.get("each_side"), nums, "幅")
                w_nm = _unit_nm(w, s.get("unit"))
                if len(pts) < 2 or not 0 < w_nm <= MAX_BAND_NM:
                    raise Rejected("帯の点か幅がおかしい")
                ring = C._corridor_ring([[p[1], p[0]] for p in pts], w_nm)
                out.append({"kind": "band", "points": pts, "w_nm": w_nm})
            else:
                if len(pts) > 1 and pts[-1] == pts[0]:
                    pts = pts[:-1]
                if len(set(pts)) < 3:
                    raise Rejected("多角形の点が3つ未満")
                ring = [[p[1], p[0]] for p in pts] + [[pts[0][1], pts[0][0]]]
                if kind == "notam" and ring_self_intersects(ring):
                    raise Rejected("多角形の辺が交差する(点の順番を確かめて)")
                out.append({"kind": "polygon", "points": pts})
        else:
            raise Rejected(f"知らない形 {k}")
        for lon, lat in ring:
            if not (LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LON_RANGE[0] <= lon <= LON_RANGE[1]):
                raise Rejected("中国周辺の範囲の外に点がある")
        if _closed(ring) and ring_area_km2(ring) > NK.AREA_MAX_KM2:
            raise Rejected("面積が大きすぎる")
        rings.append(ring)
    if len({_closed(r) for r in rings}) > 1:
        raise Rejected("線と面を1つの NOTAM に混ぜられない")
    return rings, out


def _sector_ring(c, r_nm, a, b, step=3.0):
    span = (b - a) % 360 or 360
    n = max(2, int(span / step))
    r_km = r_nm * 1.852
    pts = [[c[1], c[0]]]
    for i in range(n + 1):
        ang = math.radians(a + span * i / n)
        pts.append([c[1] + r_km / (111.32 * math.cos(math.radians(c[0]))) * math.sin(ang), c[0] + r_km / 111.32 * math.cos(ang)])
    pts.append(pts[0])
    return pts


# ----------------------------------------------------------------------------- 当てる
def apply_to(kind, rec, parts, meta):
    """確かめた図形(build の 2番目)を rec に書き込む。meta: ai に残すもの。"""
    if kind == "notam":
        rings = []
        for p in parts:
            if p["kind"] == "circle":
                rings.append(C.circle_ring(p["center"][0], p["center"][1], p["r_nm"]))
            elif p["kind"] == "band":
                rings.append(C._corridor_ring([[q[1], q[0]] for q in p["points"]], p["w_nm"]))
            elif p["kind"] == "line":
                rings.append([[q[1], q[0]] for q in p["points"]])
            else:
                pts = p["points"]
                rings.append([[q[1], q[0]] for q in pts] + [[pts[0][1], pts[0][0]]])
        if all(p["kind"] == "line" for p in parts):
            rec["geometry"] = {"type": "LineString", "coordinates": rings[0]} if len(rings) == 1 else \
                {"type": "MultiLineString", "coordinates": rings}
        else:
            rec["geometry"] = {"type": "Polygon", "coordinates": [rings[0]]} if len(rings) == 1 else \
                {"type": "MultiPolygon", "coordinates": [[r] for r in rings]}
        rec["geometry_source"] = "ai-polygon"
        qc = C.parse_qline_coord(rec.get("coordinates"))
        mid = C.ring_centroid(rings[0]) if _closed(rings[0]) else rings[0][len(rings[0]) // 2]
        rec["qline_offset_nm"] = round(C.nm_between(mid, qc), 1) if qc else None
    else:
        import msa_scraper as M
        first = next((p for g in rec.get("groups") or [] for p in g), {})
        st, en = first.get("start", 0), first.get("end", 0)
        groups = []
        for p in parts:
            if p["kind"] == "circle":
                groups.append(M._circle_ring_points(p["center"][0], p["center"][1], p["r_nm"] * 1.852,
                                                    p["label"] + "の円(会話で修正)", st, en))
            elif p["kind"] == "sector":
                label = p["label"] + "の扇形(会話で修正)"
                c = {"lat": p["center"][0], "lon": p["center"][1], "raw": label, "fmt": "SECTOR", "start": st, "end": en}
                span = (p["to"] - p["from"]) % 360 or 360
                groups.append([c] + M._arc_points(p["center"][0], p["center"][1], p["r_nm"] * 1.852, math.radians(p["from"]),
                                                  math.radians(span), label, st, en, include_ends=True))
            else:
                groups.append([{"lat": q[0], "lon": q[1], "raw": fmt_pt(*q), "fmt": "CHAT", "start": st, "end": en}
                               for q in p["points"]])
        rec["groups"] = groups
        rec["points"] = [q for g in groups for q in g]
        if rec.get("raw_text"):
            gv = M.assign_group_validities(rec["raw_text"], groups)
            if any(gv):
                rec["group_validity"] = gv
            else:
                rec.pop("group_validity", None)
    rec["ai"] = {"status": "accepted", "source": "chat", **meta}


def current_shapes(kind, rec):
    """今の図形を shapes(座標は fmt_pt の文字列)で。曲線(円など)があるときは None(点の操作はできない)。"""
    out = []
    if kind == "notam":
        for r in current_rings(kind, rec):
            if not _closed(r):
                out.append({"kind": "line", "points": [fmt_pt(p[1], p[0]) for p in r]})
                continue
            if len(r) > 21:
                return None
            out.append({"kind": "polygon", "points": [fmt_pt(p[1], p[0]) for p in r[:-1]]})
    else:
        for g in rec.get("groups") or []:
            if any(p.get("fmt") in ("CIRCLE", "ARC", "SECTOR") for p in g):
                return None
            out.append({"kind": "polygon", "points": [fmt_pt(p["lat"], p["lon"]) for p in g]})
    return out


def edit_to_shapes(kind, rec, edit):
    """Qwen の edit(点の操作 or 作り直し) → (直した後の図形全体, 説明)。"""
    act = edit.get("action")
    if act == "redraw":
        return edit.get("shapes") or [], "作り直し"
    cur = current_shapes(kind, rec)
    if not cur:
        raise Rejected("今の図形に円などの曲線があるか、図形が無いので、点の番号では直せない(形ごと伝えてください)")
    try:
        area = int(edit.get("area") or 1)
    except (TypeError, ValueError):
        area = 1
    if not 1 <= area <= len(cur):
        raise Rejected(f"図形{area} は無い")
    pts = list(cur[area - 1]["points"])
    n = len(pts)

    def idx(v):
        try:
            k = int(v)
        except (TypeError, ValueError):
            raise Rejected(f"点の番号がおかしい {v}")
        if not 1 <= k <= n:
            raise Rejected(f"{k}番目の点は無い(1〜{n})")
        return k

    if act == "remove_points":
        ks = sorted({idx(v) for v in edit.get("indices") or []})
        if not ks:
            raise Rejected("消す点が無い")
        pts = [p for k, p in enumerate(pts, 1) if k not in ks]
        what = f"{'、'.join(map(str, ks))}番目の点を消す"
    elif act == "reorder":
        order = [idx(v) for v in edit.get("order") or []]
        if sorted(order) != list(range(1, n + 1)):
            raise Rejected("並べ替えの番号が全部の点になっていない")
        pts = [pts[k - 1] for k in order]
        what = "点の順番を " + "→".join(map(str, order)) + " にする"
    elif act == "add_point":
        a = 0 if int(edit.get("after") or 0) == 0 else idx(edit.get("after"))
        pts = pts[:a] + [str(edit.get("point") or "")] + pts[a:]
        what = f"{a}番目の点の後に点を足す"
    elif act == "move_point":
        k = idx(edit.get("index"))
        pts[k - 1] = str(edit.get("point") or "")
        what = f"{k}番目の点を動かす"
    else:
        raise Rejected(f"知らない直し方 {act}")
    cur[area - 1] = {"kind": cur[area - 1]["kind"], "points": pts}
    return cur, (f"図形{area}の" if len(cur) > 1 else "") + what


def propose(kind, key, rec, edit, user_text, req, model="", aip=None, idx=None):
    """Qwen の edit → ページに返す案(前後の図形つき)。直さないなら None。確かめに通らなければ Rejected。
    aip: aip_knowledge() の結果(地点名を座標に)。idx: 航空路の線(kind=route)を作る索引。"""
    if not edit or edit.get("action") in (None, "none"):
        return None
    names = dict((aip or {}).get("names") or {})
    shapes, what = edit_to_shapes(kind, rec, edit)
    shapes = expand_routes(shapes, idx, names)
    rings, parts = build(kind, rec, shapes, user_text, names)
    after = {**rec}
    apply_to(kind, after, parts, {})
    return {"kind": kind, "key": key, "id": rec.get("number") if kind == "notam" else rec.get("own_id"),
            "shapes": shapes, "names": names, "user_text": user_text[-4000:], "text_hash": text_hash(kind, rec), "req": req, "model": model,
            "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "before": [_round_ring(r) for r in current_rings(kind, rec)],
            "after": [_round_ring(r) for r in current_rings(kind, after)],
            "desc": ([what] if what != "作り直し" else []) + [
                p.get("label") or (f"多角形 {len(p['points'])}点" if p["kind"] == "polygon" else f"帯 {len(p['points'])}点")
                for p in parts]}


def _round_ring(r):
    return [[round(x, 4), round(y, 4)] for x, y in r]


# ----------------------------------------------------------------------------- data ブランチに当てる
FILES = {"notam": ("notam_out/state_active.json", "notam_out/notam_cn.geojson"),
         "navwarn": ("msa_out/state.json", "msa_out/military.geojson")}


def _git(w, *args, check=True):
    return subprocess.run(["git", "-C", str(w), *args], check=check, capture_output=True, text=True)


def apply_to_data(prop, worktree, apply_req, key=None, now=None, push=True, log=print):
    """案を data の作業ツリー(worktree)の最新に当てて commit / push する。成功したら説明の文、だめなら Rejected。"""
    key = key or data_crypt.load_key()
    now = now or dt.datetime.now(dt.timezone.utc)
    at = dt.datetime.fromisoformat(prop["at"])
    if now - at > PROPOSAL_TTL:
        raise Rejected("案が古い(48時間より前)。もう一度頼んでください")
    kind = prop["kind"]
    w = Path(worktree)
    st_path, gj_path = FILES[kind]
    for attempt in range(6):
        if push:
            _git(w, "fetch", "-q", "origin", "data")
            _git(w, "reset", "-q", "--hard", "FETCH_HEAD")
        state = json.loads(data_crypt.decrypt_bytes((w / (st_path + ".enc")).read_bytes(), key))
        rec = state.get(prop["key"])
        if rec is None:
            raise Rejected("その警報が今のデータに無い(終わった・取り消された可能性)")
        if text_hash(kind, rec) != prop["text_hash"]:
            raise Rejected("その警報の本文が更新された。もう一度頼んでください")
        if (rec.get("ai") or {}).get("chat_req") == prop["req"]:
            return "この案はもう当ててあります"
        _rings, parts = build(kind, rec, prop["shapes"], prop["user_text"], prop.get("names"))
        apply_to(kind, rec, parts, {"model": prop.get("model", ""), "at": now.isoformat(timespec="seconds"),
                                    "chat_req": prop["req"], "shapes": prop["desc"],
                                    "issues": issues_of(kind, rec, now) or ["会話で利用者が指摘"]})
        if kind == "notam":
            import notam_commit_state as NCS
            st_text = json.dumps(state, ensure_ascii=False, sort_keys=True, indent=1, separators=(",", ": ")) + "\n"
            gj = NCS.rebuild_geojson(state, now)
            gj_text = json.dumps(gj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        else:
            import tempfile
            import msa_scraper as M
            with tempfile.TemporaryDirectory() as d:
                M.save_state(str(Path(d) / "s.json"), state)
                st_text = (Path(d) / "s.json").read_text(encoding="utf-8")
            gj_text = json.dumps(M.build_geojson(state), ensure_ascii=False, indent=2)
        (w / (st_path + ".enc")).write_bytes(data_crypt.encrypt_bytes(st_text.encode("utf-8"), key))
        (w / (gj_path + ".enc")).write_bytes(data_crypt.encrypt_bytes(gj_text.encode("utf-8"), key))
        if not push:
            return f"{prop['id']} を直しました"
        _git(w, "add", st_path + ".enc", gj_path + ".enc")
        _git(w, "commit", "-q", "-m", f"Chat fix {prop['id']} ({apply_req}) [skip ci]")
        r = _git(w, "push", "-q", "origin", "HEAD:data", check=False)
        if r.returncode == 0:
            return f"{prop['id']} を直して公開しました(地図に出るまで最大10分ほど)"
        log(f"[apply] push に失敗、やり直し {attempt + 1}")
    raise Rejected("data ブランチへの書き込みが混み合って失敗した。もう一度押してください")


def main(argv=None):
    import argparse
    import os
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--worktree", required=True, help="data ブランチの作業ツリー")
    ap.add_argument("--chat-ref", default="origin/chat")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    key = data_crypt.load_key()
    at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    req = ""
    try:
        box = json.loads(data_crypt.decrypt_bytes(os.environ["CHAT_BOX"].encode("utf-8"), key))
        req, pr = str(box.get("req") or ""), str(box.get("apply") or "")
        if not re.fullmatch(r"[0-9]{14}-[a-z0-9]{6}", pr):
            raise Rejected("案の番号がおかしい")
        r = subprocess.run(["git", "show", f"{a.chat_ref}:chat/{pr}.json.enc"], capture_output=True)
        if r.returncode != 0:
            raise Rejected("案が見つからない")
        prop = json.loads(data_crypt.decrypt_bytes(r.stdout, key)).get("proposal")
        if not prop:
            raise Rejected("その返事には直す案が無い")
        msg = apply_to_data(prop, a.worktree, req, key)
        res = {"req": req, "reply": msg, "applied": prop["id"], "at": at}
        print("[apply] ok")
    except Rejected as ex:
        res = {"req": req, "reply": f"直せませんでした: {ex}", "at": at}
        print("[apply] rejected")
    except Exception as ex:  # noqa: BLE001
        res = {"req": req, "error": f"{type(ex).__name__}: {str(ex)[:200]}", "at": at}
        print(f"[apply] error {type(ex).__name__}", file=sys.stderr)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_bytes(data_crypt.encrypt_bytes(json.dumps(res, ensure_ascii=False).encode("utf-8"), key))
    print("APPLIED=" + ("1" if res.get("applied") else "0"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
