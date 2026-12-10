"""2026-12-10: 英語版の航行警報の書き方を学ぶための、一回限りの実例集め(en-sample.yml から動かす)。
各局の一覧(数ページ)から英語版のタイトルを拾って本文を取り、同じ局・同じ日付・同じ座標の中国語版(state.json)と組にする。
結果は暗号化して samples ブランチの samples/en_navwarn.json.enc に置く(平文はログにもリポジトリにも出さない)。"""
import argparse, json, re, sys, time
from pathlib import Path
import requests
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import msa_scraper as M
import data_crypt as D


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=6)
    ap.add_argument("--max", type=int, default=200)
    ap.add_argument("--per", type=int, default=15)
    ap.add_argument("--state", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--delay", type=float, default=1.5)
    a = ap.parse_args()
    st = json.loads(Path(a.state).read_text(encoding="utf-8"))
    st = st.get("items", st)
    s = requests.Session()
    M.warm_up_session(s)

    class A:
        delay = a.delay
        insecure = False
    out = []
    fails = 0
    # 一覧のリンクに付くアクセス用の印(?hav=...)はすぐ切れるので、局ごとに「一覧 → その局の本文」をすぐ続けて取る
    for b in M.BUREAUS:
        try:
            items = M.fetch_bureau_items(s, b, a.pages, A)
        except Exception as e:  # noqa: BLE001
            print(f"{b['id']}: list failed {type(e).__name__}")
            continue
        en = [dict(it, bureau=b["name"]) for it in items if not M.is_chinese_title(it["title"])][: a.per]
        got = 0
        for it in en:
            if len(out) >= a.max:
                break
            try:
                # 英語版は短い .jhtml へ飛ばされることがある。飛び先は受け入れ、そのページに一覧のタイトルがあるかで本人か確かめる
                html = M.fetch(s, it["url"], delay=a.delay, referer=b["url"])
                key = re.sub(r"\s+", " ", it["title"])[:25]
                if key and key not in re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)):
                    raise RuntimeError("landed on a page without the listed title")
                text = M.extract_article_body(html)
            except Exception as e:  # noqa: BLE001
                print(f"{b['id']} detail failed {type(e).__name__}: {str(e).split('?')[0][:120]}")
                fails += 1
                if fails >= 8 and not out:
                    print("detail: 8 failures with nothing fetched, stopping")
                    break
                continue
            got += 1
            groups = M.parse_coordinate_groups(text)
            pts = sorted({(round(p["lat"], 3), round(p["lon"], 3)) for g in groups for p in g})
            pair = None
            for k, v in st.items():
                if v.get("bureau") != it["bureau"] or not v.get("raw_text") or v.get("date") != it["date"]:
                    continue
                q = sorted({(round(p["lat"], 3), round(p["lon"], 3)) for g in v.get("groups") or [] for p in g})
                if pts and q and len(set(pts) & set(q)) >= max(1, min(len(pts), len(q)) // 2):
                    pair = {"own_id": v.get("own_id"), "title": v.get("title"), "raw_text": v.get("raw_text"),
                            "military": bool(v.get("military")), "groups": v.get("groups"), "validity": v.get("validity")}
                    break
            out.append({"title": it["title"], "url": M._canonical_article_key(it["url"]), "date": it["date"], "bureau": it["bureau"],
                        "text": text, "n_groups": len(groups), "n_points": len(pts), "zh": pair})
            time.sleep(a.delay)
        print(f"{b['id']}: {len(items)} items, {len(en)} english picked, {got} fetched")
        if fails >= 8 and not out:
            break
    print(f"english details: {len(out)}, paired with Chinese: {sum(1 for o in out if o['zh'])}")
    Path(a.out).write_bytes(D.encrypt_bytes(json.dumps(out, ensure_ascii=False).encode("utf-8"), D.load_key()))


if __name__ == "__main__":
    main()
