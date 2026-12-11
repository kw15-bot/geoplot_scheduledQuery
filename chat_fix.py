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


def find_target(messages, active, state, archive_dir=None):
    """会話(新しい利用者の発言から順に)に出てくる警報の番号 → ("notam"|"navwarn", key, rec)。無ければ None。
    2026-12-11: NOTAM が収集(Active・Upcoming)に無ければ、Archive(archive_dir)も探す(key は "archive:…")。"""
    for m in reversed([m for m in messages if m.get("role") == "user"]):
        t = str(m.get("content") or "")
        ids = [(_norm_id(g[1]), g[2]) for g in NAVWARN_RE.finditer(t)]
        ids += [(f"{_EN_PREFIX[g[1].upper()]}航警{g[2]}", g[3]) for g in _EN_ID_RE.finditer(t)]   # 英語版の番号
        ids += [(f"{g[1]}{g[2]}", g[3]) for g in _GEN_ID_RE.finditer(t.upper())]                  # ZJ434/26 の形
        for base, yy in ids:
            want = (re.sub(r"\d.*", "", base), int(re.search(r"\d+", base)[0]))
            hits = [(k, it) for k, it in (state or {}).items() if it.get("own_id") and it.get("military")
                    and (_int_id(it["own_id"]) or (None, None))[:2] == want and (not yy or it["own_id"].endswith("/" + yy))]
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
            if archive_dir:
                found = find_archived([{"role": "user", "content": t}], archive_dir)
                if found:
                    return "notam", found[0]["_key"], found[0]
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
    lines.append("地図での表示: " + (f"Archive({rec['_archived']}。{'非表示にしている' if rec.get('_hidden') else '表示中'}。図形の直し・非表示にできる)" if rec.get("_archived")
                                    else "非表示(会話で非表示にした)" if is_hidden(kind, rec) else "表示中"))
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
            "action": {"type": "string", "enum": ["none", "remove_points", "reorder", "add_point", "move_point", "redraw", "hide", "unhide"]},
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
- 警報を丸ごと地図から消す(非表示にする)ように頼まれたら {"action":"hide"}。非表示のものを戻すように頼まれたら {"action":"unhide"}。
  データは消さず、表示だけを切り替える(本文が出し直されたら自動で表示に戻る)。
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
    ("対象の警報: 辽航警2/26(航行警報)\n本文:\n...\n今の図形:\n- 区域1: 多角形 ...\n点検のエラー: なし\n地図での表示: 表示中",
     "辽航警2 は地図から消して",
     {"reply": "辽航警2/26 を地図から非表示にする案です(データは残り、戻すこともできます)。", "edit": {"action": "hide"}}),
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
        old_groups = rec.get("groups") or []
        old_gv = rec.get("group_validity") or []
        old_c = [(sum(q["lat"] for q in g) / len(g), sum(q["lon"] for q in g) / len(g)) for g in old_groups if g]

        def near(p):
            """2026-12-10: 直した区域ごとに、いちばん近い元の区域の番号(区域ごとの有効期間を引き継ぐため)。"""
            if not old_c:
                return None
            if len(parts) == len(old_c):
                return parts.index(p)
            c = p.get("center") or (sum(q[0] for q in p["points"]) / len(p["points"]), sum(q[1] for q in p["points"]) / len(p["points"]))
            return min(range(len(old_c)), key=lambda i: (old_c[i][0] - c[0]) ** 2 + (old_c[i][1] - c[1]) ** 2)

        groups = []
        src_idx = []
        for p in parts:
            i = near(p)
            src_idx.append(i)
            first = old_groups[i][0] if i is not None and old_groups[i] else {}
            st, en = first.get("start", 0), first.get("end", 0)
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
        gv = M.assign_group_validities(rec["raw_text"], groups) if rec.get("raw_text") else []
        if not any(gv) and any(old_gv):
            # 読み直しで割り当てられないときは、元の区域の期間をそのまま引き継ぐ
            gv = [old_gv[i] if i is not None and i < len(old_gv) else None for i in src_idx]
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


def is_hidden(kind, rec):
    """会話で非表示にした警報か(本文が変わっていれば False = 自動で表示に戻る)。"""
    if (rec or {}).get("_archived") is not None:
        return bool(rec.get("_hidden"))          # Archive の NOTAM(properties.hidden)
    h = (rec or {}).get("hidden") or {}
    return bool(h.get("text_hash")) and h["text_hash"] == text_hash(kind, rec)


def propose_visibility(kind, key, rec, action, user_text, req, model=""):
    """非表示にする/表示に戻す案。"""
    hidden = is_hidden(kind, rec)
    if action == "hide" and hidden:
        raise Rejected("もう非表示になっている")
    if action == "unhide" and not hidden:
        raise Rejected("非表示になっていない(地図に出ている)")
    last = user_text.strip().splitlines()[-1] if user_text.strip() else ""
    return {"kind": kind, "key": key, "id": rec.get("number") if kind == "notam" else rec.get("own_id"),
            "action": action, "reason": last[:200], "text_hash": text_hash(kind, rec), "req": req, "model": model,
            "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "before": [_round_ring(r) for r in current_rings(kind, rec)] if action == "hide" else [],
            "after": [] if action == "hide" else [_round_ring(r) for r in current_rings(kind, rec)],
            "desc": ["地図から非表示にする(データは残す。本文が出し直されたら自動で表示に戻る)" if action == "hide" else "地図の表示に戻す"]}


def propose(kind, key, rec, edit, user_text, req, model="", aip=None, idx=None):
    """Qwen の edit → ページに返す案(前後の図形つき)。直さないなら None。確かめに通らなければ Rejected。
    aip: aip_knowledge() の結果(地点名を座標に)。idx: 航空路の線(kind=route)を作る索引。"""
    if not edit or edit.get("action") in (None, "none"):
        return None
    if edit.get("action") in ("hide", "unhide"):
        return propose_visibility(kind, key, rec, edit["action"], user_text, req, model)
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


# ----------------------------------------------------------------------------- 英語版にしか出ない航行警報を足す
# 2026-12-10(ユーザー指示): 海事局の一覧は 1件の警報を中国語版と英語版の 2つに分けて載せ、収集は中国語版だけを読む
# (msa_scraper.is_chinese_title)。英語版にしか軍事(MILITARY 等)と書いていない・中国語版が出ていない警報は地図に出ない。
# 会話に英語版の本文(番号と座標)を貼ると、収集と同じ読み取り(parse_coordinate_groups)で区域を作り、
# 「追加して公開」で msa_out/state.json に足す。
#   - 新しい警報: キー "chat-en:<番号>"、manual = {"source": "chat-en", ...}。収集の一覧消失・本文取得の対象にしない
#     (msa_scraper.run_once)。中国語版が後から軍事として収集されたら、そちらを使ってこれは地図に出さない(build_geojson)。
#   - 中国語版が収集済みだが軍事と判定されていなかった警報: military=True(military_by="chat")にして区域を足す。
#     次の収集で中国語の本文から座標が読めたら、そちらを使う(_keep_ai_groups、source="chat-en")。
# Qwen に任せるのは返事と有効期間の読み取りだけ。有効期間の日・時刻の数字は本文か利用者の言葉にあるものだけを使う。
_EN_PREFIX = {  # 英語版の番号の頭 → 中国語の番号の頭(収集済みの own_id の頭と同じ)
    "YUE": "粤", "GUANGDONG": "粤", "QIONG": "琼", "HAINAN": "琼", "MIN": "闽", "FUJIAN": "闽",
    "ZHE": "浙", "ZHEJIANG": "浙", "HU": "沪", "SHANGHAI": "沪", "LU": "鲁", "SHANDONG": "鲁",
    "LIAO": "辽", "LIAONING": "辽", "JIN": "津", "TIANJIN": "津", "JI": "冀", "HEBEI": "冀",
    "SU": "苏", "JIANGSU": "苏", "GUI": "桂", "GUANGXI": "桂", "SHEN": "深", "SHENZHEN": "深",
    "YUN": "云", "LIANYUNGANG": "云",
}
_PREFIX_BUREAU = {"粤": "广东海事局", "琼": "海南海事局", "闽": "福建海事局", "浙": "浙江海事局", "沪": "上海海事局",
                  "鲁": "山东海事局", "辽": "辽宁海事局", "津": "天津海事局", "冀": "河北海事局", "苏": "江苏海事局",
                  "桂": "广西海事局", "深": "深圳海事局", "云": "连云港海事局"}
_EN_ID_RE = re.compile(r"\b(" + "|".join(sorted(_EN_PREFIX, key=len, reverse=True)) + r")\s*(?:HANG\s*JING|NAV(?:IGATION(?:AL)?)?\.?\s*WARNING|NAVWARN)"
                       r"\s*(?:NO\.?\s*)?(\d{1,4})\s*/\s*(\d{2})\b", re.I)
_MSA_URL_RE = re.compile(r"https?://(?:www\.)?msa\.gov\.cn/[^\s<>\"']+", re.I)
# 2026-12-10: 英語版の番号は「ZJ434/26」(舟山海事局など、頭が英字 2〜4 文字)の形もある。中国語の番号に直せないので、そのまま own_id にする
_GEN_ID_RE = re.compile(r"(?<![A-Z0-9/])([A-Z]{2,4})\s?(\d{2,4})/(\d{2})(?![\d/])")
_SRC_RE = re.compile(r"来源[:：]\s*([一-鿿]{2,8}海事局)")
_PUB_RE = re.compile(r"发布时间[:：]\s*(\d{4}-\d{2}-\d{2})")
ADD_LOOKBACK = 4                 # 「追加して」だけの発言なら、これだけ前の利用者の発言まで本文を探す
ADD_MIN_CHARS = 40
_MON = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def _int_id(own_id):
    m = re.search(r"(\d+)/(\d{2})$", own_id or "")
    return (re.sub(r"\d.*", "", own_id), int(m[1]), m[2]) if m else None


def find_add_candidate(messages, state):
    """新しい利用者の発言に、収集に無い(または軍事と判定されていない)航行警報の番号と座標があれば
    {"own_id", "text", "url", "existing_key"}。無ければ None。番号は英語(YUE HANG JING 0461/26 等)でも中国語でもよい。"""
    users = [m for m in messages if m.get("role") == "user"]
    for um in reversed(users[-ADD_LOOKBACK:]):
        t = str(um.get("content") or "")
        if parse_points(t) or _MSA_URL_RE.search(t):
            c = _add_candidate_in(t, state)
            if c is not None:
                return c or None          # {} = 収集済み(軍事) → ふつうの直し
    return None


def _add_candidate_in(t, state):
    own = None
    m = NAVWARN_RE.search(t)
    if m and m[2]:
        own = _norm_id(m[1]) + "/" + m[2]
    else:
        e = _EN_ID_RE.search(t)
        if e:
            own = f"{_EN_PREFIX[e[1].upper()]}航警{e[2]}/{e[3]}"
        else:
            g = _GEN_ID_RE.search(t.upper())
            if g:
                own = f"{g[1]}{g[2]}/{g[3]}"
    if not own:
        return None
    want = _int_id(own)
    hits = [(k, it) for k, it in (state or {}).items() if _int_id(it.get("own_id")) == want]
    if any(it.get("military") for _k, it in hits):
        return {}                       # 収集済み(軍事) → ふつうの直し(find_target)
    url = (_MSA_URL_RE.search(t) or [None])[0]
    if len(t) < ADD_MIN_CHARS and not url:
        return None
    existing = max(hits, key=lambda kv: str(kv[1].get("first_seen") or ""))[0] if hits else None
    # 本文として残すのは警報の文だけ(利用者の日本語の頼み=かなのある行と URL は除く)
    body = "\n".join(ln for ln in _MSA_URL_RE.sub("", t).splitlines() if not re.search(r"[ぁ-んァ-ヶ]", ln)).strip()
    src, pub = _SRC_RE.search(t), _PUB_RE.search(t)
    return {"own_id": own, "text": body or t, "url": url, "existing_key": existing,
            "bureau": src[1] if src else "", "date": pub[1] if pub else ""}


def _pts_of_text(text):
    import msa_scraper as M
    return _uniq([(p["lat"], p["lon"]) for g in M.parse_coordinate_groups(text) for p in g])


def same_area(text, state):
    """2026-12-10: 本文の座標と同じ点の組(順番は問わない、TOL 以内)を持つ、収集済み(軍事)の航行警報 [(key, item)]。
    英語版の番号(ZJ434/26)と中国語版の番号(浙航警1110/26)が違っても、同じ警報だと分かるように。"""
    pts = _pts_of_text(text)
    if not pts:
        return []
    out = []
    for k, it in (state or {}).items():
        if not it.get("military") or (it.get("manual") or {}).get("source") == "chat-en":
            continue
        q = _uniq([(p["lat"], p["lon"]) for g in it.get("groups") or [] for p in g])   # 円も、同じ中心・半径なら同じ64点
        if len(q) != len(pts):
            continue
        if all(any(abs(a[0] - b[0]) <= TOL and abs(a[1] - b[1]) <= TOL for b in q) for a in pts):
            out.append((k, it))
    return out


def _status_ja(it, now):
    import msa_scraper as M
    if M.is_hidden(it):
        return "会話で非表示にしている"
    if it.get("revoked") or it.get("list_missing"):
        return "取り消し済み"
    end = (it.get("validity") or {}).get("end")
    try:
        if end and dt.datetime.fromisoformat(end) < now:
            return "期限切れ(地図では Archive)"
    except ValueError:
        pass
    return "地図に表示中"


def facts_for(text, state, now=None):
    """Qwen に渡す「決まった手順で読んだ結果」(座標・有効期間・同じ区域の収集済みの警報)。Qwen が自分で読み違えないように。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    pts = _pts_of_text(text) or _uniq(parse_points(text))
    lines = []
    if pts:
        lines.append("座標(度-分.分。例 30-34.68N は北緯30度34.68分。秒ではない): "
                     + " / ".join(f"{fmt_pt(*p)}(10進 {p[0]:.4f}, {p[1]:.4f})" for p in pts[:30]))
    import msa_scraper as M
    v = M.summarize_validity(text)
    v = ({"start": v["start"].isoformat(), "end": v["end"].isoformat(), "raw": [p["raw"] for p in v["periods"]]} if v else english_validity(text, now))
    if v:
        bj = dt.timedelta(hours=8)
        a, b = dt.datetime.fromisoformat(v["start"]), dt.datetime.fromisoformat(v["end"])
        lines.append(f"有効期間: {a:%m/%d %H:%M}〜{b:%m/%d %H:%M} UTC(北京時間 {a + bj:%m/%d %H:%M}〜{b + bj:%m/%d %H:%M})")
        if any("終日とみなす" in r for r in (v.get("raw") or [])):
            lines.append("期間に時刻が書いていないので、北京時間の終日(0時〜24時)とみなした")
    act = next((zh for pat, zh in _EN_ACTIVITY if re.search(pat, str(text).upper())), None)
    if act:
        lines.append(f"活動(英語版の言い方 → 中国語版の言い方): {act}")
    for _k, it in same_area(text, state)[:3]:
        lines.append(f"同じ区域の警報が収集済み: {it.get('own_id')}「{it.get('title')}」— {_status_ja(it, now)}")
    return ("参考(決まった手順で読んだ結果。座標・期間・収集済みかどうかは、これをそのまま使い、自分で読み直したり計算したりしない):\n"
            + "\n".join("- " + ln for ln in lines)) if lines else ""


def fetch_msa_text(url):
    """海事局の記事 URL から本文(収集と同じ取り方)。取れなければ ""。Actions の中でだけ使う。"""
    try:
        import requests
        import msa_scraper as M
        s = requests.Session()
        M.warm_up_session(s)
        html = M.fetch(s, url, retries=2, delay=1.0, timeout=20)
        return M.extract_article_body(html) or ""
    except Exception:  # noqa: BLE001
        return ""


# 2026-12-10: 英語版の活動名 → 中国語版の活動名。海事局の英語版と中国語版の組(実例)から:
# MILITARY MISSION=军事任务(辽航警512) / MILITARY TRAINING=军事训练(桂航警234) / MILITARY ACTIVITIES=军事活动(云航警210) /
# GUN FIRING=实弹射击(云航警206) / ROCKET DEBRIS FALL・WRECKAGE FROM THE ROCKET WILL FALL=火箭残骸掉落(浙航警1110・琼航警273) /
# EMERGENCY EXERCISE=应急演习(粤航警897) / EQUIPMENT TEST=装备测试(粤航警859)。Qwen に任せず、ここで決める(当たらなければ Qwen の答え)。
_EN_ACTIVITY = [
    (r"ROCKET\s+DEBRIS|WRECKAGE\s+FROM\s+(?:THE\s+)?ROCKET|DEBRIS\s+(?:OF|FROM)\s+(?:THE\s+)?ROCKET|ROCKET\s+WRECKAGE", "火箭残骸掉落"),
    (r"ROCKET\s+LAUNCH", "火箭发射"),
    (r"MISSILE", "导弹试射"),
    (r"GUN\s*FIRING|LIVE[\s-]*(?:AMMUNITION\s+)?FIRING|FIRING\s+(?:EXERCISE|PRACTICE|TRAINING)|SHOOTING", "实弹射击"),
    (r"MILITARY\s+MISSION", "军事任务"),
    (r"MILITARY\s+TRAINING|MILITARY\s+EXERCISES", "军事训练"),     # MILITARY EXERCISES も中国語版は军事训练(琼航警266/271)
    (r"MILITARY\s+EXERCISE|NAVAL\s+EXERCISE|MILITARY\s+DRILL", "军事演习"),
    (r"MILITARY\s+ACTIVIT", "军事活动"),
    (r"MILITARY\s+OPERATION", "军事行动"),
    (r"EMERGENCY\s+EXERCISE", "应急演习"),
    (r"EQUIPMENT\s+TEST", "装备测试"),
    (r"SEA\s+TRIAL|TRIAL\s+TRIP", "试航"),
    (r"TOWING", "拖带作业"),
]


def activity_from(text, ans=None):
    """活動名(中国語)。英語の決まった言い方なら表から、無ければ Qwen の答え。"""
    u = str(text or "").upper()
    for pat, zh in _EN_ACTIVITY:
        if re.search(pat, u):
            return zh
    return (ans or {}).get("activity")


ADD_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "activity": {"type": "string"},
        "periods": {"type": "array", "maxItems": 8, "items": {"type": "object", "properties": {
            "start": {"type": "string"}, "end": {"type": "string"}}, "required": ["start", "end"]}},
        "timezone": {"type": "string", "enum": ["UTC", "BEIJING", "UNKNOWN"]},
    },
    "required": ["reply", "activity", "periods", "timezone"],
}

ADD_RULES = """
いまの会話には、収集していない航行警報(英語版など)の本文がある。利用者はこれを地図に足したい。答えは JSON で:
{"reply": 日本語の返事, "activity": 中国語の短い活動名(例 军事演习、实弹射击、军事活动), "periods": [{"start":"YYYY-MM-DD HH:MM","end":"YYYY-MM-DD HH:MM"}], "timezone": "UTC"|"BEIJING"|"UNKNOWN"}
- periods は本文に書いてある有効期間(日ごとに分かれていれば日ごと)。時刻の書いていない日は 00:00〜23:59。年が無ければ今年。
  本文に期間が無ければ []。日・時刻の数字は本文に書いてあるものだけ。作らない。
- timezone は本文の時刻が UTC か北京時間(BEIJING TIME、UTC+8)か。書いていなければ "UNKNOWN"。
- reply には、どんな警報か(活動・場所・期間)を短くまとめ、「確かめてから『追加して公開』を押してください」と添える。
  期間は「参考」にある値(北京時間)をそのまま書く。自分で UTC から計算しない。
- 英語版の決まった言い方(海事局の英語版と中国語版の組から):
  IN AREA BOUNDED BY (THE LINES JOINING) A, B AND C = A、B、C诸点连线范围内 / WITHIN 2 NM RADIUS OF P = 以P为圆心、半径2海里 /
  ENTERING PROHIBITED = 禁止驶入 / CAUTION ADVISED = 注意避让 / WIDE BERTH REQUESTED = 远离 /
  DAILY = 每天 / 092320UTC = 9日23時20分(UTC) / FROM 10 TO 16 DEC = 12月10日至16日 / FROM NOW TO … = 今から… /
  CANCEL ZJ430/26 = 撤销 ZJ430/26 / CANCEL THIS MSG AT … = …にこの警報を取り消す /
  MILITARY MISSION=军事任务、MILITARY TRAINING=军事训练、MILITARY EXERCISES=军事训练(海南の実例)、MILITARY ACTIVITIES=军事活动、
  GUN FIRING=实弹射击、ROCKET DEBRIS FALL=火箭残骸掉落、EQUIPMENT TEST=装备测试、SEA TRIAL=试航、TOWING=拖带作业。
  度-分.分(20-26.31N)は「度-分」。秒ではない(21-36-20.59N のように3つあるときだけ度-分-秒)。"""


def _period_ok(s, nums, months):
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})", str(s or "").strip())
    if not m:
        raise Rejected(f"期間の書き方がおかしい「{str(s)[:30]}」")
    y, mo, d, h, mi = map(int, m.groups())
    if d not in nums:
        raise Rejected(f"本文に無い日付 {d}日")
    if mo not in months and mo not in nums:
        raise Rejected(f"本文に無い月 {mo}月")
    if (h, mi) not in ((0, 0), (23, 59)) and not (h in nums or h * 100 + mi in nums):
        raise Rejected(f"本文に無い時刻 {h:02d}:{mi:02d}")
    return dt.datetime(y, mo, d, h, mi)


_MON_P = r"(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?"
_TZ_P = r"(UTC|GMT|Z|BEIJING\s+TIME|BJT|LOCAL\s+TIME)?"
_YR_P = r"(?:\s*,?\s*(\d{4}))?"
# 毎日: DAILY 0000 TO 0900 UTC 14 TO 16 DEC / 0000-0900 UTC DAILY FROM 14 TO 16 DEC
_EN_DAILY_RE = re.compile(r"(?:DAILY\s+)?(?:FROM\s+)?(?<!\d)(\d{4})(?!\d)\s*" + _TZ_P + r"\s*(?:TO|TILL|UNTIL|-)\s*(?<!\d)(\d{4})(?!\d)\s*"
                          + _TZ_P + r"\s+(?:DAILY\s+)?(?:FROM\s+)?(\d{1,2})\s*(?:TO|THRU|THROUGH|-)\s*(\d{1,2})\s+" + _MON_P + _YR_P, re.I)
# 日時の組: (FROM) 092320UTC (DEC) TO 100021UTC DEC (2026)
_EN_DTG_RE = re.compile(r"(?:FROM\s+)?(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)\s*" + _TZ_P + r"\s*(?:" + _MON_P + _YR_P + r")?\s*(?:TO|TILL|UNTIL|-)\s*"
                        r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)\s*" + _TZ_P + r"\s*" + _MON_P + _YR_P, re.I)
# 1日の中: (FROM) 0800 TO 1700 (BEIJING TIME|UTC) (ON) 12 DEC (2026)
_EN_DAY_RE = re.compile(r"(?:FROM\s+)?(?<!\d)(\d{4})(?!\d)\s*" + _TZ_P + r"\s*(?:TO|TILL|UNTIL|-)\s*(?<!\d)(\d{4})(?!\d)\s*" + _TZ_P
                        + r"\s+(?:ON\s+)?(\d{1,2})\s+" + _MON_P + _YR_P, re.I)


# 2026-12-10: 海事局の英語版の実例85件(dev/en_sample.py)から足した書き方
_ORD = r"(?:ST|ND|RD|TH)?"
_HM_TZ = r"(?<!\d)(\d{4})(?!\d)\s*" + _TZ_P
# 1日に2つ以上の時間帯: 2100UTC TO 0200UTC AND 0700UTC TO 1000UTC DAILY FROM 5 DEC TO 8 DEC(LYG183/26)
_EN_WINDOWS_DAILY_RE = re.compile(
    r"((?:" + _HM_TZ + r"\s*(?:TO|TILL|UNTIL|-)\s*" + _HM_TZ + r"\s*(?:AND|,|，|;|；)?\s*)+?)"
    r"\s*DAILY\s+(?:FROM\s+)?(\d{1,2})" + _ORD + r"\s*(?:" + _MON_P + r")?\s*(?:TO|THRU|THROUGH|-)\s*(\d{1,2})" + _ORD + r"\s+" + _MON_P + _YR_P, re.I)
_EN_WIN_RE = re.compile(_HM_TZ + r"\s*(?:TO|TILL|UNTIL|-)\s*" + _HM_TZ, re.I)
# 日時の組が「，」で続き、月が最後にだけある: FROM 080400UTC TO 081000UTC，082200UTC TO 091000UTC DEC(ZJ433/26)
_DTG_P = r"(?<!\d)\d{6}(?!\d)\s*(?:UTC|GMT|Z)?"
_EN_DTG_CHAIN_RE = re.compile(r"(?:FROM\s+)?((?:" + _DTG_P + r"\s*(?:TO|-)\s*" + _DTG_P + r"\s*(?:,|，|;|；|AND)\s*)+"
                              + _DTG_P + r"\s*(?:TO|-)\s*" + _DTG_P + r")\s*" + _MON_P + _YR_P, re.I)
_EN_DTG_PAIR_RE = re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)\s*(UTC|GMT|Z)?\s*(?:TO|-)\s*(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)\s*(UTC|GMT|Z)?", re.I)
# 時刻の無い日付の範囲(終日): FROM 10 TO 16 DEC / FROM 5 DEC TO 9 DEC / FROM 7 DEC. TO 9 DEC. / FROM 29 NOV TO 01 DEC /
# DAILY FROM 26 TO 27 NOV / 24 HOURS DAILY FROM 6ST TO 31ST DEC 2026。海事局の中国語版(北京時間の日付)の訳なので、北京時間の終日とみなす。
_EN_DATES_RE = re.compile(r"(?:24\s*HOURS\s+)?(?:DAILY\s+)?FROM\s+(\d{1,2})" + _ORD + r"\s*(?:" + _MON_P + r")?\s*(?:TO|THRU|THROUGH|-)\s*(\d{1,2})"
                          + _ORD + r"\s+" + _MON_P + _YR_P + r"(?!\s*\d)", re.I)
# FROM NOW TO 061600 UTC JAN 27(年が2桁)。始まりは本文の発布时间(無ければ今)
_EN_NOW_RE = re.compile(r"FROM\s+NOW\s+(?:TO|TILL|UNTIL)\s+(\d{2})(\d{2})(\d{2})\s*" + _TZ_P + r"\s*" + _MON_P + r"(?:\s*,?\s*(\d{4}|\d{2})\b)?", re.I)


def english_validity(text, now=None):
    """英語版の期間の書き方を、Qwen に頼らず読む(2026-12-10)。読めるもの:
      FROM 092320UTC TO 100021UTC DEC / FROM 092320UTC DEC TO 100021UTC DEC / 300000UTC NOV TO 020000UTC DEC(月をまたぐ)/
      FROM 0800 TO 1700 BEIJING TIME ON 12 DEC / DAILY 0000 TO 0900 UTC 14 TO 16 DEC(日ごとの期間)。
    時刻帯: UTC・GMT・Z は UTC、BEIJING TIME・BJT・LOCAL TIME は北京時間。書いていなければ、本文に BEIJING があれば北京時間、
    UTC があれば UTC、どちらも無ければ北京時間(海事局の地元の時刻)。年が無ければ、今に近い年。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    t = str(text or "")
    u = t.upper()
    default_utc = not re.search(r"BEIJING|BJT|北京", u) and bool(re.search(r"\bUTC\b|\d{4,6}\s*(?:UTC|Z)\b", u))

    def off(*tzs):
        z = next((x.upper() for x in tzs if x), None)
        utc = default_utc if z is None else z in ("UTC", "GMT", "Z")
        return dt.timedelta(0) if utc else dt.timedelta(hours=8)

    def mk(y, mo, d, hm_h, hm_m):
        return dt.datetime(y, mo, d, hm_h, hm_m)

    def years(y):
        return [int(y)] if y else [now.year - 1, now.year, now.year + 1]

    out, used = [], []

    def free(m):
        return not any(a < m.end() and m.start() < b for a, b in used)

    def add(cands, raw, span):
        cands = [c for c in cands if c]
        if not cands:
            return
        a, b = min(cands, key=lambda c: abs(c[0] - now))
        if b <= a or b - a > dt.timedelta(days=366):
            return
        out.append((a, b, raw))
        used.append(span)

    for m in _EN_WINDOWS_DAILY_RE.finditer(u):
        if not free(m):
            continue
        wins = [w for w in _EN_WIN_RE.finditer(m[1])]
        if len(wins) < 2:
            continue                                   # 1つだけなら下の _EN_DAILY_RE で読む
        mon2 = _MON[m[9][:3]]
        mon1 = _MON[m[7][:3]] if m[7] else mon2
        d1, d2 = int(m[6]), int(m[8])
        spans = []
        overnight = any(int(w[3]) <= int(w[1]) for w in wins)
        for w in wins:
            o = off(w[2], w[4])
            on = int(w[3]) <= int(w[1])
            # 日をまたぐ時間帯があるときの「FROM 5 TO 8」は、またぐ時間帯が5日に始まり8日に終わる書き方(中国語版 云航警206/26 と一致)。
            # またがない時間帯は翌日から。またぐ時間帯は最後の日には始まらない。
            first = 1 if (overnight and not on) else 0
            last = -1 if on else 0
            y = int(m[10]) if m[10] else None
            for yy in ([y] if y else [now.year - 1, now.year, now.year + 1]):
                try:
                    base1 = dt.datetime(yy - (1 if mon1 > mon2 else 0), mon1, d1)
                    base2 = dt.datetime(yy, mon2, d2)
                except ValueError:
                    continue
                days = (base2 - base1).days
                if not 0 <= days <= 62:
                    continue
                for k in range(first, days + 1 + last):
                    day = base1 + dt.timedelta(days=k)
                    a = day.replace(hour=int(w[1][:2]), minute=int(w[1][2:]))
                    b = day.replace(hour=int(w[3][:2]), minute=int(w[3][2:])) + (dt.timedelta(days=1) if on else dt.timedelta(0))
                    spans.append((yy, (a - o).replace(tzinfo=dt.timezone.utc), (b - o).replace(tzinfo=dt.timezone.utc)))
        if spans:
            best = min({x[0] for x in spans}, key=lambda yy: abs(min(x[1] for x in spans if x[0] == yy) - now))
            for _y, a, b in sorted(x for x in spans if x[0] == best):
                out.append((a, b, f"{m[0].strip()}({a:%d日%H:%M}〜)"))
            used.append((m.start(), m.end()))
    for m in _EN_DTG_CHAIN_RE.finditer(u):
        if not free(m):
            continue
        mon = _MON[m[2][:3]]
        for pm in _EN_DTG_PAIR_RE.finditer(m[1]):
            o = off(pm[4], pm[8])
            cands = []
            for y in years(m[3]):
                try:
                    b = mk(y, mon, int(pm[5]), int(pm[6]), int(pm[7]))
                    a = mk(y, mon, int(pm[1]), int(pm[2]), int(pm[3]))
                    if a > b:
                        a = mk(y if mon > 1 else y - 1, mon - 1 or 12, int(pm[1]), int(pm[2]), int(pm[3]))
                except ValueError:
                    continue
                cands.append(((a - o).replace(tzinfo=dt.timezone.utc), (b - o).replace(tzinfo=dt.timezone.utc)))
            cands = [c for c in cands if c[0] < c[1]]
            if cands:
                a, b = min(cands, key=lambda c: abs(c[0] - now))
                out.append((a, b, pm[0].strip() + " " + m[2]))
        used.append((m.start(), m.end()))
    for m in _EN_NOW_RE.finditer(u):
        if not free(m):
            continue
        o = off(m[4])
        yr = m[6]
        yy = (2000 + int(yr) if len(yr) == 2 else int(yr)) if yr else None
        pub = re.search(r"发布时间[:：]\s*(\d{4}-\d{2}-\d{2})(?:\s+(\d{1,2}:\d{2}))?", t)
        if pub:
            a = dt.datetime.fromisoformat(pub.group(1) + "T" + (pub.group(2) or "00:00").zfill(5)) - dt.timedelta(hours=8)
        else:
            a = now.replace(tzinfo=None)
        for y in ([yy] if yy else [a.year, a.year + 1]):
            try:
                b = mk(y, _MON[m[5][:3]], int(m[1]), int(m[2]), int(m[3])) - o
            except ValueError:
                continue
            if b > a:
                out.append((a.replace(tzinfo=dt.timezone.utc), b.replace(tzinfo=dt.timezone.utc), m[0].strip() + ("(始まりは発布时间)" if pub else "(始まりは今)")))
                used.append((m.start(), m.end()))
                break
    for m in _EN_DAILY_RE.finditer(u):
        if not free(m):
            continue
        o = off(m[2], m[4])
        mon = _MON[m[7][:3]]
        d1, d2 = int(m[5]), int(m[6])
        if not 1 <= d1 <= d2 <= 31:
            continue
        for d in range(d1, d2 + 1):
            cands = []
            for y in years(m[8]):
                try:
                    a = mk(y, mon, d, int(m[1][:2]), int(m[1][2:]))
                    b = mk(y, mon, d, int(m[3][:2]), int(m[3][2:]))
                except ValueError:
                    continue
                if b <= a:
                    b += dt.timedelta(days=1)          # 2300 TO 0100 は次の日まで
                cands.append(((a - o).replace(tzinfo=dt.timezone.utc), (b - o).replace(tzinfo=dt.timezone.utc)))
            add(cands, f"{m[0].strip()}({d}日)", (m.start(), m.end()))
    for m in _EN_DTG_RE.finditer(u):
        if not free(m):
            continue
        o = off(m[4], m[10])
        mon2 = _MON[m[11][:3]]
        mon1 = _MON[m[5][:3]] if m[5] else mon2
        cands = []
        for y in years(m[12] or m[6]):
            try:
                b = mk(y, mon2, int(m[7]), int(m[8]), int(m[9]))
                y1 = int(m[6]) if m[6] else (y - 1 if mon1 > mon2 else y)
                a = mk(y1, mon1, int(m[1]), int(m[2]), int(m[3]))
                if not m[5] and a > b:                # 月が1つだけで日が戻る(300000 TO 020000 DEC)→ 始まりは前の月
                    pm = mon2 - 1 or 12
                    a = mk(y if mon2 > 1 else y - 1, pm, int(m[1]), int(m[2]), int(m[3]))
            except ValueError:
                continue
            cands.append(((a - o).replace(tzinfo=dt.timezone.utc), (b - o).replace(tzinfo=dt.timezone.utc)))
        add(cands, m[0].strip(), (m.start(), m.end()))
    for m in _EN_DAY_RE.finditer(u):
        if not free(m):
            continue
        o = off(m[2], m[4])
        mon = _MON[m[6][:3]]
        cands = []
        for y in years(m[7]):
            try:
                a = mk(y, mon, int(m[5]), int(m[1][:2]), int(m[1][2:]))
                b = mk(y, mon, int(m[5]), int(m[3][:2]), int(m[3][2:]))
            except ValueError:
                continue
            if b <= a:
                b += dt.timedelta(days=1)
            cands.append(((a - o).replace(tzinfo=dt.timezone.utc), (b - o).replace(tzinfo=dt.timezone.utc)))
        add(cands, m[0].strip(), (m.start(), m.end()))
    if not out:
        # 時刻の無い日付の範囲(終日、北京時間)。時刻付きの書き方が1つも無いときだけ
        for m in _EN_DATES_RE.finditer(u):
            mon2 = _MON[m[4][:3]]
            mon1 = _MON[m[2][:3]] if m[2] else mon2
            d1, d2 = int(m[1]), int(m[3])
            cands = []
            for y in years(m[5]):
                try:
                    a = dt.datetime(y - (1 if mon1 > mon2 else 0), mon1, d1)
                    b = dt.datetime(y, mon2, d2) + dt.timedelta(days=1)
                except ValueError:
                    continue
                h8 = dt.timedelta(hours=8)
                cands.append(((a - h8).replace(tzinfo=dt.timezone.utc), (b - h8).replace(tzinfo=dt.timezone.utc)))
            add(cands, m[0].strip() + "(時刻なし: 北京時間の終日とみなす)", (m.start(), m.end()))
    if not out:
        return None
    out.sort()
    return {"start": min(x[0] for x in out).isoformat(), "end": max(x[1] for x in out).isoformat(),
            "period_count": len(out), "raw": [x[2] for x in out]}


def validity_from(text, user_text, ans, now=None):
    """有効期間: まず収集と同じ読み取り(中国語の本文ならこれで読める)、読めなければ Qwen の periods を本文の数字で確かめて使う。"""
    import msa_scraper as M
    v = M.summarize_validity(text)
    if v:
        return {"start": v["start"].isoformat(), "end": v["end"].isoformat(), "period_count": len(v["periods"]),
                "raw": [p["raw"] for p in v["periods"]]}
    v = english_validity(text, now)
    if v:
        return v
    periods = (ans or {}).get("periods") or []
    if not periods:
        return None
    src = f"{text}\n{user_text}"
    nums = {int(x) for x in re.findall(r"(?<!\d)(\d{1,4})(?!\d)", src)}
    nums |= {int(x[:2]) for x in re.findall(r"(?<!\d)(\d{4})(?!\d)", src)}
    for a, b in re.findall(r"(?<![\d.])(\d{1,2})(?:ST|ND|RD|TH|日)?\s*(?:TO|THROUGH|THRU|-|–|~|〜|至|到)\s*(\d{1,2})(?:ST|ND|RD|TH|日)?(?![\d.])", src, re.I):
        if 1 <= int(a) < int(b) <= 31:          # 「14 TO 16 DEC」「14日至16日」の間の日
            nums |= set(range(int(a), int(b) + 1))
    months = {_MON[x.upper()[:3]] for x in re.findall(r"\b(JAN|FEB|MAR|APR|MAY|JUNE?|JULY?|AUG|SEPT?|OCT|NOV|DEC)[A-Z]*\b", src, re.I)}
    months |= {int(x) for x in re.findall(r"(\d{1,2})\s*月", src)}
    tz = (ans or {}).get("timezone")
    # 2026-12-10: 中国語の本文(「11月6日」の書き方)は北京時間。Qwen が UTC と答えても北京時間として扱う(粤航警811/26 で8時間ずれた)
    zh_body = re.search(r"\d{1,2}\s*月\s*\d{1,2}\s*日", text) and not re.search(r"UTC|世界时", text, re.I)
    off = dt.timedelta(hours=8) if zh_body or tz == "BEIJING" or (tz != "UTC" and re.search(r"BEIJING|北京", src, re.I)) else dt.timedelta(0)
    out = []
    for p in periods:
        a, b = _period_ok(p.get("start"), nums, months), _period_ok(p.get("end"), nums, months)
        if b <= a or b - a > dt.timedelta(days=366):
            raise Rejected("有効期間の終わりが始まりより前、または長すぎる")
        out.append(((a - off).replace(tzinfo=dt.timezone.utc), (b - off).replace(tzinfo=dt.timezone.utc), p))
    tzj = "北京時間" if off else "UTC"
    return {"start": min(x[0] for x in out).isoformat(), "end": max(x[1] for x in out).isoformat(), "period_count": len(out),
            "raw": [f"{p['start']}〜{p['end']}({tzj}、会話で読み取り)" for _a, _b, p in out]}


def build_add_item(cand, validity, activity, now, req, model=""):
    """足す警報(state の 1件)を作る。区域は収集と同じ読み取り。読めなければ Rejected。"""
    import msa_scraper as M
    text = cand["text"]
    groups = M.parse_coordinate_groups(text)
    if not groups:
        raise Rejected("本文から座標が読めない(座標の書いてある本文を貼ってください)")
    for g in groups:
        for p in g:
            if not (LAT_RANGE[0] <= p["lat"] <= LAT_RANGE[1] and LON_RANGE[0] <= p["lon"] <= LON_RANGE[1]):
                raise Rejected(f"中国周辺の外の座標 {fmt_pt(p['lat'], p['lon'])}")
    gv = M.assign_group_validities(text, groups)
    act = re.sub(r"[^一-鿿]", "", str(activity or ""))[:12] or "军事活动"
    own = cand["own_id"]
    pre = re.sub(r"航警.*", "", own)
    bj = dt.timezone(dt.timedelta(hours=8))
    item = {
        "title": f"{act}(英文版)—{own}", "url": cand.get("url") or "",
        "date": cand.get("date") or now.astimezone(bj).strftime("%Y-%m-%d"),
        "bureau": cand.get("bureau") or _PREFIX_BUREAU.get(pre, ""), "military": True, "own_id": own, "cancels": [], "revoked": False,
        "groups": groups, "points": [p for g in groups for p in g], "raw_text": text, "validity": validity,
        "detail_fetched": True, "detail_fail_count": 0, "detail_gave_up": False,
        "extraction_version": M.DETAIL_EXTRACTION_VERSION, "first_seen": now.isoformat(timespec="seconds"),
        "manual": {"source": "chat-en", "chat_req": req, "model": model, "at": now.isoformat(timespec="seconds")},
    }
    if any(gv):
        item["group_validity"] = gv
    return item


def merge_add(state, prop, now):
    """案(kind=navwarn_add)を state に当てる。(key, 説明)。"""
    dup = same_area(prop["cand"]["text"], state)
    if dup and not prop["cand"].get("existing_key"):
        raise Rejected(f"同じ区域の {dup[0][1].get('own_id')} が収集済み(地図に出ています)")
    want = _int_id(prop["id"])
    for k, it in state.items():
        if _int_id(it.get("own_id")) == want and it.get("military") and not (it.get("manual") or {}).get("source") == "chat-en" \
                and (it.get("military_by") != "chat"):
            raise Rejected(f"{prop['id']} は中国語版が軍事として収集済み(そちらが地図に出ます)")
    item = build_add_item(prop["cand"], prop["validity"], prop["activity"], now, prop["req"], prop.get("model", ""))
    meta = {"status": "accepted", "source": "chat-en", "model": prop.get("model", ""), "at": now.isoformat(timespec="seconds"),
            "chat_req": prop["req"], "shapes": prop["desc"], "issues": ["中国語版は収集済みだが軍事判定から漏れていた" if prop["cand"].get("existing_key")
                       else "英語版にしか出ていない(収集の対象外)"]}
    ek = prop["cand"].get("existing_key")
    if ek and ek in state:
        it = state[ek]
        if (it.get("ai") or {}).get("chat_req") == prop["req"]:
            return ek, None
        it.update(military=True, military_by="chat", groups=item["groups"], points=item["points"])
        if not it.get("raw_text"):
            it["raw_text"] = item["raw_text"]
        if not it.get("validity") and item["validity"]:
            it["validity"] = item["validity"]
        if item.get("group_validity"):
            it["group_validity"] = item["group_validity"]
        it["ai"] = meta
        return ek, f"{prop['id']} を軍事の警報として地図に出しました"
    key = "chat-en:" + prop["id"]
    if (state.get(key, {}).get("manual") or {}).get("chat_req") == prop["req"]:
        return key, None
    item["ai"] = meta
    state[key] = item
    return key, f"{prop['id']} を英語版から追加しました"


def propose_add(cand, ans, user_text, req, model="", now=None):
    """足す案(ページに返す)。"""
    import msa_scraper as M
    now = now or dt.datetime.now(dt.timezone.utc)
    validity = validity_from(cand["text"], user_text, ans, now)
    item = build_add_item(cand, validity, activity_from(cand["text"], ans), now, req, model)
    feats = M.build_geojson({"k": item})["features"]
    after = []
    for f in feats:
        g = f.get("geometry") or {}
        if g.get("type") == "Polygon":
            after.append(g["coordinates"][0])
        elif g.get("type") == "LineString":
            after.append(g["coordinates"])
        elif g.get("type") == "Point":
            after.append([g["coordinates"]])
    v = validity or {}
    desc = [f"区域 {len(item['groups'])}つ(" + "・".join(f"{len(g)}点" for g in item["groups"]) + ")",
            ("有効 " + v["start"][:16].replace("T", " ") + "〜" + v["end"][:16].replace("T", " ") + " UTC") if v else "有効期間は読み取れず",
            "中国語版の未判定分を軍事にする" if cand.get("existing_key") else "英語版から新しく追加"]
    return {"kind": "navwarn_add", "key": cand.get("existing_key") or "chat-en:" + cand["own_id"], "id": cand["own_id"],
            "cand": {k: cand.get(k) for k in ("own_id", "text", "url", "existing_key", "bureau", "date")}, "validity": validity,
            "activity": item["title"].split("(")[0], "req": req, "model": model,
            "at": now.isoformat(timespec="seconds"), "before": [], "after": [_round_ring(r) for r in after], "desc": desc}


# ----------------------------------------------------------------------------- 英語版の取り消し(CANCEL)
# 2026-12-10(ユーザー指示): 英語版の取り消し(例「ZJ431/26 EAST CHINA SEA CANCEL ZJ430/26.」)を貼ったら、対象を撤回済みにする。
# 取り消しの記事そのものを state に足す(キー "chat-en:<番号>"、manual.source="chat-en"、military=False、cancels=[対象の own_id])。
# こうすると収集(msa_scraper.run_once)の撤回の突き合わせ(cancels ↔ own_id)が毎回同じ結果を出し、撤回が消えない。
# 対象の見つけ方: own_id が同じ警報(会話で足した英語版や、中国語の番号で書かれたもの)。英語の番号で中国語版が別の番号のときは、
# 対象の本文(座標入り)が会話にあれば区域で突き合わせる(same_area)。見つからなければ、対象の本文を貼るように頼む。
_CANCEL_RE = re.compile(r"\bCANCEL(?:LED)?\b\s+((?:[A-Z]{2,4}\s?\d{2,4}/\d{2}|[A-Z]+\s*HANG\s*JING\s*\d{1,4}/\d{2})"
                        r"(?:\s*(?:,|，|、|AND|&)\s*(?:[A-Z]{2,4}\s?\d{2,4}/\d{2}|[A-Z]+\s*HANG\s*JING\s*\d{1,4}/\d{2}))*)", re.I)


def _ids_in(t):
    """文の中の警報の番号(英語・中国語)を own_id の形で、出てきた順に。"""
    out = []
    for m in NAVWARN_RE.finditer(t):
        if m[2]:
            out.append(_norm_id(m[1]) + "/" + m[2])
    u = t.upper()
    for m in _EN_ID_RE.finditer(u):
        out.append(f"{_EN_PREFIX[m[1].upper()]}航警{m[2]}/{m[3]}")
    for m in _GEN_ID_RE.finditer(u):
        out.append(f"{m[1]}{m[2]}/{m[3]}")
    return list(dict.fromkeys(out))


def find_cancel_candidate(messages, state):
    """直近の利用者の発言に英語版の取り消しがあれば {"own_id", "text", "targets": [{"id", "key", "item"|None}], ...}。"""
    users = [m for m in messages if m.get("role") == "user"][-ADD_LOOKBACK:]
    for um in reversed(users):
        t = str(um.get("content") or "")
        m = _CANCEL_RE.search(t.upper())
        if not m:
            continue
        targets_ids = _ids_in(m[1])
        own = next((i for i in _ids_in(t) if i not in targets_ids), None)
        if not own or not targets_ids:
            continue
        targets = []
        for tid in targets_ids:
            want = _int_id(tid)
            hits = [(k, it) for k, it in (state or {}).items() if _int_id(it.get("own_id")) == want and it.get("military")]
            if not hits:     # 対象の本文が会話にあれば、区域で中国語版を探す
                for om in users:
                    ot = str(om.get("content") or "")
                    if om is not um and tid in _ids_in(ot) and parse_points(ot):
                        hits = same_area(ot, state)
                        if hits:
                            break
            k, it = max(hits, key=lambda kv: str(kv[1].get("first_seen") or "")) if hits else (None, None)
            targets.append({"id": tid, "key": k, "item": it})
        body = "\n".join(ln for ln in _MSA_URL_RE.sub("", t).splitlines() if not re.search(r"[ぁ-んァ-ヶ]", ln)).strip()
        src, pub = _SRC_RE.search(t), _PUB_RE.search(t)
        return {"own_id": own, "text": body or t, "url": (_MSA_URL_RE.search(t) or [None])[0], "targets": targets,
                "bureau": src[1] if src else "", "date": pub[1] if pub else ""}
    return None


def cancel_reply_and_proposal(cand, req, model="", now=None):
    """取り消しの返事(決まった文)と案。案が無ければ None。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    lines, ok, before = [], [], []
    for t in cand["targets"]:
        it = t["item"]
        if it is None:
            lines.append(f"- {t['id']}: 収集した警報に見つかりません。{t['id']} の本文(座標の入ったもの)も貼ってください(区域で中国語版を探します)。")
        elif it.get("revoked"):
            lines.append(f"- {t['id']}: {it.get('own_id')} はもう撤回済みです({'、'.join(it.get('revoked_by') or [])})。")
        else:
            same = "" if _int_id(it.get("own_id")) == _int_id(t["id"]) else f"(中国語版 {it.get('own_id')}「{it.get('title')}」)"
            lines.append(f"- {t['id']}{same}: 撤回済みにします。")
            ok.append(t)
            g = {"type": "FeatureCollection", "features": []}
            try:
                import msa_scraper as M
                g = M.build_geojson({"k": {**it, "military": True}})
            except Exception:  # noqa: BLE001
                pass
            for f in g["features"]:
                geo = f.get("geometry") or {}
                if geo.get("type") == "Polygon":
                    before.append(_round_ring(geo["coordinates"][0]))
                elif geo.get("type") == "LineString":
                    before.append(_round_ring(geo["coordinates"]))
    head = f"{cand['own_id']} は {'、'.join(t['id'] for t in cand['targets'])} の取り消しです。"
    reply = head + "\n" + "\n".join(lines)
    if not ok:
        return reply, None
    reply += "\n確かめてから「撤回済みにして公開」を押してください。"
    prop = {"kind": "navwarn_cancel", "key": "chat-en:" + cand["own_id"], "id": cand["own_id"],
            "cand": {k: cand.get(k) for k in ("own_id", "text", "url", "bureau", "date")},
            "targets": [{"id": t["id"], "key": t["key"], "own_id": t["item"].get("own_id")} for t in ok],
            "req": req, "model": model, "at": now.isoformat(timespec="seconds"), "before": before, "after": [],
            "desc": [f"{t['item'].get('own_id')} を撤回済みにする" for t in ok]}
    return reply, prop


def merge_cancel(state, prop, now):
    """取り消しの案を state に当てる。(key, 説明)。"""
    import msa_scraper as M
    key = prop["key"]
    if (state.get(key, {}).get("manual") or {}).get("chat_req") == prop["req"]:
        return key, None
    own_ids = []
    for t in prop["targets"]:
        it = state.get(t["key"])
        if it is None or it.get("own_id") != t["own_id"]:
            raise Rejected(f"{t['own_id']} が今のデータに無い")
        own_ids.append(it["own_id"])
    c = prop["cand"]
    bj = dt.timezone(dt.timedelta(hours=8))
    state[key] = {
        "title": f"撤销(英文版)—{c['own_id']}", "url": c.get("url") or "",
        "date": c.get("date") or now.astimezone(bj).strftime("%Y-%m-%d"), "bureau": c.get("bureau") or "",
        "military": False, "own_id": c["own_id"], "cancels": sorted(own_ids), "revoked": False,
        "groups": [], "points": [], "raw_text": c["text"], "validity": None,
        "detail_fetched": True, "detail_fail_count": 0, "detail_gave_up": False,
        "extraction_version": M.DETAIL_EXTRACTION_VERSION, "first_seen": now.isoformat(timespec="seconds"),
        "manual": {"source": "chat-en", "chat_req": prop["req"], "model": prop.get("model", ""), "at": now.isoformat(timespec="seconds")},
    }
    for t in prop["targets"]:      # 収集の突き合わせと同じ結果をすぐに書く(次の収集でも同じになる)
        it = state[t["key"]]
        it["revoked"] = True
        it["revoked_by"] = sorted(set(it.get("revoked_by") or []) | {c["own_id"]})
    return key, f"{'、'.join(own_ids)} を撤回済みにしました"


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
    adding = prop["kind"] == "navwarn_add"
    kind = "navwarn" if prop["kind"] in ("navwarn_add", "navwarn_cancel") else prop["kind"]
    w = Path(worktree)
    if kind == "notam" and str(prop.get("key") or "").startswith("archive:"):
        return apply_archive(prop, w, apply_req, key, now, push, log)
    st_path, gj_path = FILES[kind]
    for attempt in range(6):
        if push:
            _git(w, "fetch", "-q", "origin", "data")
            _git(w, "reset", "-q", "--hard", "FETCH_HEAD")
        state = json.loads(data_crypt.decrypt_bytes((w / (st_path + ".enc")).read_bytes(), key))
        if prop["kind"] == "navwarn_cancel":
            _k, done = merge_cancel(state, prop, now)
            if done is None:
                return "この案はもう当ててあります"
        elif adding:
            _k, done = merge_add(state, prop, now)
            if done is None:
                return "この案はもう当ててあります"
        else:
            rec = state.get(prop["key"])
            if rec is None:
                raise Rejected("その警報が今のデータに無い(終わった・取り消された可能性)")
            if text_hash(kind, rec) != prop["text_hash"]:
                raise Rejected("その警報の本文が更新された。もう一度頼んでください")
            if prop.get("action") in ("hide", "unhide"):
                if (rec.get("hidden") or rec.get("unhidden") or {}).get("chat_req") == prop["req"]:
                    return "この案はもう当ててあります"
                mark = {"by": "chat", "chat_req": prop["req"], "at": now.isoformat(timespec="seconds"),
                        "reason": prop.get("reason", ""), "text_hash": prop["text_hash"]}
                if prop["action"] == "hide":
                    rec["hidden"] = mark
                    rec.pop("unhidden", None)
                else:
                    rec.pop("hidden", None)
                    rec["unhidden"] = mark
            else:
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
        verb = "追加" if adding else "撤回済みに" if prop["kind"] == "navwarn_cancel" else \
            {"hide": "非表示に", "unhide": "表示に戻"}.get(prop.get("action"), "直")
        if not push:
            return f"{prop['id']} を{verb}しました"
        _git(w, "add", st_path + ".enc", gj_path + ".enc")
        # 2026-12-11: コミットの説明文は公開リポジトリで誰でも読めるので、警報の番号は入れない(ユーザー指示。中身は暗号化したファイルの中だけ)
        _git(w, "commit", "-q", "-m", f"Chat {'add' if adding else 'cancel' if prop['kind'] == 'navwarn_cancel' else prop.get('action') or 'fix'} ({apply_req}) [skip ci]")
        r = _git(w, "push", "-q", "origin", "HEAD:data", check=False)
        if r.returncode == 0:
            return f"{prop['id']} を{verb}して公開しました(地図に反映されるまで最大10分ほど)"
        log(f"[apply] push に失敗、やり直し {attempt + 1}")
    raise Rejected("data ブランチへの書き込みが混み合って失敗した。もう一度押してください")


def apply_archive(prop, w, apply_req, key, now, push=True, log=print):
    """2026-12-11: Archive(notam_out/archive/notam_YYYY-MM.geojson)の NOTAM の図形を直す。その月のファイルの
    その feature の geometry と geometry_source・qline_offset_nm を書き換え、chat_fix に会話の記録を残す。"""
    _a, fname, nms_id = str(prop["key"]).split(":", 2)
    if not re.fullmatch(r"notam_\d{4}-\d{2}\.geojson", fname):
        raise Rejected("Archive のファイル名が変")
    rel = f"notam_out/archive/{fname}"
    for attempt in range(6):
        if push:
            _git(w, "fetch", "-q", "origin", "data")
            _git(w, "reset", "-q", "--hard", "FETCH_HEAD")
        path = w / (rel + ".enc")
        if not path.exists():
            raise Rejected("その NOTAM の Archive が無い(古くなって消えた可能性)")
        fc = json.loads(data_crypt.decrypt_bytes(path.read_bytes(), key))
        feat = next((f for f in fc.get("features") or [] if str(f["properties"].get("nms_id")) == nms_id), None)
        if feat is None:
            raise Rejected("その NOTAM が Archive に無い")
        rec = archive_rec(feat, rel)
        if text_hash("notam", rec) != prop["text_hash"]:
            raise Rejected("その NOTAM の本文が変わった。もう一度頼んでください")
        if (feat["properties"].get("chat_fix") or {}).get("chat_req") == prop["req"] or \
                (feat["properties"].get("chat_visibility") or {}).get("chat_req") == prop["req"]:
            return "この案はもう当ててあります"
        mark = {"by": "chat", "chat_req": prop["req"], "at": now.isoformat(timespec="seconds"), "reason": prop.get("reason", "")}
        if prop.get("action") == "hide":
            feat["properties"]["hidden"] = True           # ビューアの Archive の一覧・地図が出さない
            feat["properties"]["chat_visibility"] = {**mark, "action": "hide"}
        elif prop.get("action") == "unhide":
            feat["properties"].pop("hidden", None)
            feat["properties"]["chat_visibility"] = {**mark, "action": "unhide"}
        if prop.get("action") in ("hide", "unhide"):
            verb = "非表示に" if prop["action"] == "hide" else "表示に戻"
            done = _commit_archive(w, path, fc, rel, prop, apply_req, key, push, f"{prop['id']} を{verb}しました(Archive)", log)
            if done:
                return done
            log(f"[apply] push に失敗、やり直し {attempt + 1}")
            continue
        _rings, parts = build("notam", rec, prop["shapes"], prop["user_text"], prop.get("names"))
        apply_to("notam", rec, parts, {})
        feat["geometry"] = rec["geometry"]
        feat["properties"].update(geometry_source=rec["geometry_source"], qline_offset_nm=rec.get("qline_offset_nm"),
                                  chat_fix={"by": "chat", "chat_req": prop["req"], "at": now.isoformat(timespec="seconds"),
                                            "shapes": prop["desc"], "model": prop.get("model", "")})
        done = _commit_archive(w, path, fc, rel, prop, apply_req, key, push, f"{prop['id']} を直しました(Archive)", log)
        if done:
            return done
        log(f"[apply] push に失敗、やり直し {attempt + 1}")
    raise Rejected("data ブランチへの書き込みが混み合って失敗した。もう一度押してください")


def _commit_archive(w, path, fc, rel, prop, apply_req, key, push, done_text, log=print):
    """Archive の月ファイルを書いて commit / push。成功したら説明の文、push に失敗したら None(やり直す)。"""
    text = json.dumps(fc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"   # 収集(write_if_changed)と同じ形
    path.write_bytes(data_crypt.encrypt_bytes(text.encode("utf-8"), key))
    if not push:
        return done_text
    _git(w, "add", rel + ".enc")
    _git(w, "commit", "-q", "-m", f"Chat {prop.get('action') or 'fix'} in archive ({apply_req}) [skip ci]")   # 番号は入れない(上と同じ)
    r = _git(w, "push", "-q", "origin", "HEAD:data", check=False)
    if r.returncode == 0:
        return done_text.replace("しました(Archive)", "して公開しました(Archive。地図に反映されるまで最大10分ほど)")
    return None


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


# ----------------------------------------------------------------------------- 本文だけ貼られたとき(2026-12-11)
_STATUS_NOTAM_JA = {"active": "地図に表示中", "upcoming": "開始前(地図では Upcoming)", "expired": "期限切れ(地図では Archive)",
                    "cancelled": "取り消し済み", "cancel-notice": "取り消しの NOTAM"}


def is_plain_paste(messages):
    """新しい利用者の発言が、警報の本文だけ(日本語の頼みが無い)か。そのときは決まった手順で状態を答える(モデルを使わない)。"""
    last = next((str(m.get("content") or "") for m in reversed(messages or []) if m.get("role") == "user"), "")
    return bool(last.strip()) and not re.search(r"[ぁ-んァ-ヶ]", last)


def _span_ja(start, end):
    bj = dt.timedelta(hours=8)
    f = lambda x: f"{x:%m/%d %H:%M}"
    return f"{f(start)}〜{f(end) if end else '(終わり未定)'} UTC(北京時間 {f(start + bj)}〜{f(end + bj) if end else ''})"


def paste_summary(kind, rec, now=None, archived=None):
    """2026-12-11(ユーザー指示「航行警報と反応を揃えて」): 収集済みの警報の本文だけが貼られたときの返事。NOTAM も航行警報も同じ形で、
    収集済みか・地図での状態・有効期間・図形(本文の座標どおりか)・点検のエラーを、決まった手順で書く。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    archived = archived or rec.get("_archived")
    if kind == "notam":
        name = rec.get("number")
        status = "会話で非表示にしている" if is_hidden(kind, rec) else _STATUS_NOTAM_JA.get(C.status_of(rec, now), "")
        extra = f"・{rec['ref_number']} を置き換え" if rec.get("type") == "R" and rec.get("ref_number") else ""
        head = f"{name} は収集済みです({rec.get('icao_location') or rec.get('location') or ''}{extra})。今は{status}。"
        if archived:
            head = f"{name} は Archive(終わった NOTAM の保管)にあります({rec.get('icao_location') or ''}{extra})。{archived}。"
        s, e = C.parse_dt(rec.get("effective_start")), C.effective_end(rec)
        span = _span_ja(s, e) if s else ""
    else:
        name = rec.get("own_id")
        head = f"{name} は収集済みです(「{rec.get('title')}」)。今は{_status_ja(rec, now)}。"
        v = rec.get("validity") or {}
        try:
            span = _span_ja(dt.datetime.fromisoformat(v["start"]), dt.datetime.fromisoformat(v["end"]) if v.get("end") else None)
        except (KeyError, TypeError, ValueError):
            span = ""
    lines = [head]
    lines.append(f"有効期間: {span}" if span else "有効期間: 読み取れていない(期間不明)")
    rings = current_rings(kind, rec)
    if not rings:
        lines.append("図形: 地図に描けていません。区域を教えてもらえれば描く案を作ります")
    else:
        kinds = []
        for r in rings:
            kinds.append("線" if not _closed(r) else ("円・帯" if len(r) > 21 else f"{len(_uniq(r[:-1]))}角形"))
        lines.append(f"図形: {len(rings)}つ({'・'.join(kinds)})")
        body = _uniq(parse_points(re.sub(r"Q\)\s*\S+", "", text_of(kind, rec))))   # 2部に分かれた NOTAM の Q 行の点は除く
        # 円・帯の頂点も含めて比べる。航空路の区間は AIP の航空路に沿って描くので、本文の点との一致は見ない
        drawn = current_points(kind, rec) + ([(q[1], q[0]) for r in rings for q in r] if kind == "notam" else [])
        if kind == "notam" and rec.get("geometry_source") == "route-segment":
            lines.append("航空路の区間は、AIP の航空路に沿って描いています(地点名は AIP の座標)")
        elif kind == "notam" and rec.get("geometry_source") == "qline-circle":
            lines.append("本文から区域を読み取れなかったので、Q 行の中心と半径の円で描いています")
        elif body and drawn:
            # 本文の電話番号などを座標と読み違えたもの(図形から 100km 以上離れた点)は比べない
            body = [b for b in body if any(_km(b, q) < 100 for q in drawn)]
        if body and drawn and not (kind == "notam" and rec.get("geometry_source") in ("route-segment", "qline-circle")):
            miss = [p for p in body if not any(abs(p[0] - q[0]) <= 3e-4 and abs(p[1] - q[1]) <= 3e-4 for q in drawn)   # 約30m
                    and not any(_closed(r) and _inside(p, r) for r in rings)]                                  # 円の中心など
            lines.append("本文の座標(" + f"{len(body)}点)は" + ("すべて図形に入っています" if not miss else
                         f"{len(miss)}点が図形に入っていません: " + " / ".join(fmt_pt(*p) for p in miss[:6])))
    iss = issues_of(kind, rec, now)
    lines.append("点検のエラー: " + ("、".join(iss) if iss else "なし"))
    lines.append("形がおかしければ正しい順番を、地図から外したければ「非表示にして」と言ってください(Archive でもできます)。" if archived
                 else "形や期間がおかしければ、正しい順番・期間を教えてください。直す案を作ります。")
    return "\n".join(lines)


def _inside(p, ring):
    """点 (lat, lon) がリング([[lon, lat], ...])の内側か(偶奇法)。"""
    y, x = p
    ins = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            ins = not ins
    return ins


def notam_not_collected(messages, active):
    """新しい利用者の発言にある NOTAM の番号のうち、収集に無いもの(最初の1つ)。無ければ None。"""
    last = next((str(m.get("content") or "") for m in reversed(messages or []) if m.get("role") == "user"), "")
    for g in NOTAM_RE.finditer(last.upper()):
        num = g[1] + ("/" + g[2] if g[2] else "")
        if not any(str(r.get("number") or "").split("/")[0] == g[1] for r in (active or {}).values()):
            return num
        return None
    return None


def find_archived(messages, archive_dir):
    """2026-12-11(ユーザー指示「アーカイブの場合は Archive 検索から」): 新しい利用者の発言の NOTAM 番号を、収集の Archive
    (notam_out/archive/notam_YYYY-MM.geojson、平文に戻したもの)で探す。見つかれば (rec, 状態の説明)。無ければ None。"""
    last = next((str(m.get("content") or "") for m in reversed(messages or []) if m.get("role") == "user"), "")
    ids = [(g[1], g[2]) for g in NOTAM_RE.finditer(last.upper())]
    if not ids or not archive_dir or not Path(archive_dir).is_dir():
        return None
    num, yy = ids[0]
    loc = re.search(r"A\)\s*([A-Z]{4})", last.upper())
    best = best_path = None
    for path in sorted(Path(archive_dir).glob("notam_*.geojson"), reverse=True):     # 新しい月から
        try:
            fc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for f in fc.get("features") or []:
            p = f.get("properties") or {}
            n = str(p.get("number") or "")
            if n.split("/")[0] != num or (yy and not n.endswith("/" + yy)) or p.get("notam_type") == "C":
                continue
            if loc and p.get("icao_location") and p["icao_location"] != loc[1]:
                continue
            if not best or str(p.get("last_updated") or "") > str(best["properties"].get("last_updated") or ""):
                best, best_path = f, path
        if best:
            break
    if not best:
        return None
    return archive_rec(best, best_path)


def archive_rec(feat, path):
    """Archive の feature → 会話で扱う rec(state_active の形に寄せる)。rec["_key"] = "archive:<ファイル名>:<nms_id>"。"""
    p = feat["properties"]
    raw = str(p.get("raw_text") or "")
    ref = re.search(r"NOTAM[RC]\s+([A-Z]\d{4}/\d{2})", raw)
    q = re.search(r"Q\)\s*[A-Z]{4}/[^/]*/[^/]*/[^/]*/[^/]*/\d{3}/\d{3}/(\d{4}[NS]\d{5}[EW])", raw)
    rec = {"number": p.get("number"), "type": p.get("notam_type"), "ref_number": ref[1] if ref else None,
           "icao_location": p.get("icao_location"), "icao_text": raw, "text": raw, "q_code": p.get("q_code"),
           "effective_start": p.get("valid_start"), "effective_end": p.get("valid_end"),
           "coordinates": q[1] if q else None,
           "geometry": feat.get("geometry"), "geometry_source": p.get("geometry_source"),
           "_hidden": bool(p.get("hidden")), "_key": f"archive:{Path(path).name}:{p.get('nms_id')}"}
    end = str(p.get("valid_end") or "")[:16].replace("T", " ")
    st = p.get("status")
    if st == "cancelled":
        why = f"{p.get('ended_by')} で取り消し済み" if p.get("ended_by") else "取り消し済み"
        why += f"({end} UTC まで)" if end else ""
    else:
        why = f"期限切れ({end} UTC に終了)" if end else "期限切れ"
    rec["_archived"] = why
    return rec, why
