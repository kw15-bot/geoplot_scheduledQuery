"""英語版にしか出ていない航行警報を会話で足す(chat_fix.find_add_candidate / propose_add / merge_add)。"""
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import chat_fix as F  # noqa: E402
import msa_scraper as M  # noqa: E402

EN = ("YUE HANG JING 0461/26. MILITARY EXERCISES. FROM 0800 TO 1700 BEIJING TIME ON 12 DEC 2026, "
      "MILITARY EXERCISES WILL BE HELD IN THE AREA BOUNDED BY 21-47.00N 113-38.00E, 21-47.00N 113-41.00E, "
      "21-44.00N 113-41.00E, 21-44.00N 113-38.00E. ENTERING PROHIBITED.")
NOW = dt.datetime(2026, 12, 10, 3, 0, tzinfo=dt.timezone.utc)
ANS = {"reply": "演習です", "activity": "军事演习", "periods": [{"start": "2026-12-12 08:00", "end": "2026-12-12 17:00"}],
       "timezone": "BEIJING"}


def msgs(t):
    return [{"role": "user", "content": t}]


class ChatAddTest(unittest.TestCase):
    def test_candidate(self):
        c = F.find_add_candidate(msgs("英語版にしか出てないから追加して\n" + EN), {})
        self.assertEqual(c["own_id"], "粤航警0461/26")
        self.assertNotIn("追加", c["text"])
        self.assertIsNone(c["existing_key"])
        # 収集済み(軍事)ならふつうの直し
        st = {"u": {"own_id": "粤航警461/26", "military": True}}
        self.assertIsNone(F.find_add_candidate(msgs(EN), st))
        # 収集済みだが軍事と判定されていない → その項目を軍事にする
        st = {"u": {"own_id": "粤航警461/26", "military": False, "title": "航行警告—粤航警461/26"}}
        self.assertEqual(F.find_add_candidate(msgs(EN), st)["existing_key"], "u")
        self.assertIsNone(F.find_add_candidate(msgs("粤航警461/26 って何？"), {}))

    def test_validity_checked(self):
        c = F.find_add_candidate(msgs(EN), {})
        v = F.validity_from(c["text"], EN, ANS, NOW)
        self.assertEqual(v["start"], "2026-12-12T00:00:00+00:00")
        self.assertEqual(v["end"], "2026-12-12T09:00:00+00:00")
        # 決まった手順で読めない書き方のときだけ、Qwen の periods を本文の数字で確かめて使う
        odd = EN.replace("FROM 0800 TO 1700 BEIJING TIME ON 12 DEC 2026", "TIME 0800-1700 BEIJING TIME, 12TH DECEMBER 2026")
        self.assertIsNone(F.english_validity(odd, NOW))
        v = F.validity_from(odd, odd, ANS, NOW)
        self.assertEqual((v["start"], v["end"]), ("2026-12-12T00:00:00+00:00", "2026-12-12T09:00:00+00:00"))
        with self.assertRaises(F.Rejected):          # 本文に無い日
            F.validity_from(odd, odd, {**ANS, "periods": [{"start": "2026-12-13 08:00", "end": "2026-12-13 17:00"}]}, NOW)
        rng = odd.replace("12TH DECEMBER", "12TH TO 14TH DECEMBER")      # 範囲の間の日(13日)は使える
        v = F.validity_from(rng, rng, {**ANS, "periods": [{"start": f"2026-12-{d} 08:00", "end": f"2026-12-{d} 17:00"} for d in (12, 13, 14)]}, NOW)
        self.assertEqual((v["period_count"], v["end"]), (3, "2026-12-14T09:00:00+00:00"))
        # 決まった手順で読めるなら、Qwen の periods は使わない
        v = F.validity_from(c["text"], EN, {**ANS, "periods": [{"start": "2026-12-13 08:00", "end": "2026-12-13 17:00"}]}, NOW)
        self.assertEqual(v["start"], "2026-12-12T00:00:00+00:00")

    def test_propose_and_merge_new(self):
        c = F.find_add_candidate(msgs(EN), {})
        prop = F.propose_add(c, ANS, EN, "20261210030000-abcdef", "m", NOW)
        self.assertEqual(prop["kind"], "navwarn_add")
        self.assertEqual(len(prop["after"]), 1)
        state = {}
        key, msg = F.merge_add(state, prop, NOW)
        self.assertEqual(key, "chat-en:粤航警0461/26")
        it = state[key]
        self.assertTrue(it["military"] and M.is_chinese_title(it["title"]))
        self.assertEqual(M.extract_own_id(it["title"]), "粤航警0461/26")
        self.assertEqual(it["bureau"], "广东海事局")
        self.assertEqual(it["ai"]["issues"], ["英語版にしか出ていない(収集の対象外)"])
        self.assertTrue(M._is_chat_added(it))
        feats = M.build_geojson(state)["features"]
        self.assertEqual(feats[0]["properties"]["kind"], "area")
        self.assertTrue(feats[0]["properties"]["ai_read"])
        self.assertIsNone(F.merge_add(state, prop, NOW)[1])          # 2回目は何もしない
        # 中国語版が軍事として収集されたら、足した方は地図に出さない
        state["u"] = {"own_id": "粤航警461/26", "military": True, "title": "军事演习—粤航警461/26",
                      "groups": it["groups"], "url": "u"}
        self.assertEqual([f["properties"]["url"] for f in M.build_geojson(state)["features"]], ["u"])
        with self.assertRaises(F.Rejected):
            F.merge_add({"u": state["u"]}, prop, NOW)

    def test_merge_existing_and_reparse(self):
        st = {"u": {"own_id": "粤航警461/26", "military": False, "title": "航行警告—粤航警461/26", "url": "u"}}
        c = F.find_add_candidate(msgs(EN), st)
        prop = F.propose_add(c, ANS, EN, "20261210030000-abcdef", "m", NOW)
        key, _ = F.merge_add(st, prop, NOW)
        it = st["u"]
        self.assertTrue(it["military"])
        self.assertEqual(it["military_by"], "chat")
        self.assertEqual(it["ai"]["issues"], ["中国語版は収集済みだが軍事判定から漏れていた"])
        self.assertEqual(len(it["groups"]), 1)
        # 中国語の本文から座標が読めないうちは残し、読めたらそちらを使う
        self.assertTrue(M._keep_ai_groups(it, [], "中文"))
        self.assertFalse(M._keep_ai_groups(it, [[{"lat": 1, "lon": 2}]], "中文"))
        self.assertEqual(it["ai"]["status"], "superseded")

    def test_find_target_english_id(self):
        st = {"a": {"own_id": "粤航警461/26", "military": True}}
        self.assertEqual(F.find_target(msgs("YUE HANG JING 0461/26 の形を直して"), {}, st)[1], "a")

    def test_chat_reply_then_apply(self):
        import json, os, subprocess, tempfile
        from unittest import mock
        import data_crypt
        import qwen_chat as Q
        key = "test-key"
        box = data_crypt.encrypt_bytes(json.dumps({"req": "20261210030000-abcdef", "summary": False, "messages": [
            {"role": "user", "content": "これ英語版にしか出てない。追加して\n" + EN}]}, ensure_ascii=False).encode(), key)
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.dict(os.environ, {"VIEWER_KEY": key, "CHAT_BOX": box.decode()}), \
             mock.patch.object(Q, "answer", return_value=json.dumps(ANS, ensure_ascii=False)) as m:
            st = Path(d) / "s.json"
            st.write_text("{}", encoding="utf-8")
            out = Path(d) / "r.json.enc"
            Q.main(["--model", "m.gguf", "--out", str(out), "--msa-state", str(st)])
            res = json.loads(data_crypt.decrypt_bytes(out.read_bytes(), key))
            self.assertEqual(m.call_args.kwargs["schema"], F.ADD_SCHEMA)
            prop = res["proposal"]
            self.assertEqual((prop["kind"], prop["id"]), ("navwarn_add", "粤航警0461/26"))
            # data の作業ツリーに当てる(push しない)
            w = Path(d) / "w"
            (w / "msa_out").mkdir(parents=True)
            (w / "msa_out/state.json.enc").write_bytes(data_crypt.encrypt_bytes(b"{}", key))
            msg = F.apply_to_data(prop, w, "20261210031000-zzzzzz", key, now=NOW, push=False)
            self.assertIn("追加", msg)
            state = json.loads(data_crypt.decrypt_bytes((w / "msa_out/state.json.enc").read_bytes(), key))
            gj = json.loads(data_crypt.decrypt_bytes((w / "msa_out/military.geojson.enc").read_bytes(), key))
        self.assertIn("chat-en:粤航警0461/26", state)
        self.assertEqual(gj["features"][0]["properties"]["valid_start"], "2026-12-12T00:00:00+00:00")

    def test_fix_keeps_area_validity(self):
        """会話で区域を直しても、区域ごとの有効期間は元の区域から引き継ぐ(2026-12-10)。"""
        sq = lambda la, lo: [{"lat": la + a, "lon": lo + b, "start": 0, "end": 0} for a, b in ((0, 0), (0, .2), (.2, .2), (.2, 0))]
        gv = [{"start": "2026-12-12T00:00:00+00:00", "end": "2026-12-12T09:00:00+00:00"},
              {"start": "2026-12-13T00:00:00+00:00", "end": "2026-12-13T09:00:00+00:00"}]
        rec = {"own_id": "粤航警1/26", "military": True, "groups": [sq(20, 110), sq(21, 111)], "group_validity": gv, "raw_text": ""}
        shapes = F.current_shapes("navwarn", rec)
        _r, parts = F.build("navwarn", rec, shapes, "", {})
        F.apply_to("navwarn", rec, parts, {})
        self.assertEqual(rec["group_validity"], gv)
        # 1つ目の区域を消しても、残った区域は自分の期間のまま
        _r, parts = F.build("navwarn", rec, shapes[1:], "", {})
        F.apply_to("navwarn", rec, parts, {})
        self.assertEqual(rec["group_validity"], [gv[1]])

    def test_zj_style_number_and_lookback(self):
        """2026-12-10 実例: 舟山海事局の英語版 ZJ434/26(中国語の番号に直せない番号・.jhtml の URL・UTC の期間)。"""
        t = ("・ROCKET DEBRIS FALL—ZJ434/26\n来源：舟山海事局 文号：ZJ434/26 发布时间：2026-12-08 15:06\n"
             "ZJ434/26 EAST CHINA SEA ROCKET DEBRIS FALL IN AREA BOUNDED BY THE LINES JOINING 30-34.68N 125-59.82E，"
             "30-04.08N 126-51.3E，29-37.32N 126-30.18E，30-07.74N 125-38.82E AND 30-34.68N 125-59.82E （CGCS2000）"
             "FROM 092320UTC TO 100021UTC DEC.ENTERING PROHIBITED.\n\nhttps://www.msa.gov.cn/81a946b0b5ea1acb.jhtml")
        msgs = [{"role": "user", "content": t}, {"role": "assistant", "content": "…"}, {"role": "user", "content": "追加案を作成して"}]
        c = F.find_add_candidate(msgs, {})
        self.assertEqual((c["own_id"], c["bureau"], c["date"]), ("ZJ434/26", "舟山海事局", "2026-12-08"))
        self.assertTrue(c["url"].endswith(".jhtml"))
        now = dt.datetime(2026, 12, 10, 7, tzinfo=dt.timezone.utc)
        prop = F.propose_add(c, {"activity": "火箭残骸坠落", "periods": [], "timezone": "UNKNOWN"}, t, "20261210070000-abcdef", "m", now)
        state = {}
        key, _ = F.merge_add(state, prop, now)
        it = state[key]
        self.assertEqual(it["validity"]["start"], "2026-12-09T23:20:00+00:00")
        self.assertEqual(it["validity"]["end"], "2026-12-10T00:21:00+00:00")
        self.assertEqual(F.find_target([{"role": "user", "content": "ZJ434/26 の形を直して"}], {}, state)[1], key)
        # 収集の番号の取り直しでも番号が残る(見出しから中国語の番号は取れない)
        self.assertIsNone(M.extract_own_id(it["title"]))
        self.assertEqual(M.extract_own_id(it["title"]) or (it.get("own_id") if M._is_chat_added(it) else None), "ZJ434/26")

    def test_same_area_already_collected(self):
        """英語版の番号が違っても、同じ区域の中国語版が収集済みなら足さない(実例 ZJ434/26 = 浙航警1110/26)。"""
        c = F.find_add_candidate(msgs(EN), {})
        groups = M.parse_coordinate_groups(EN)
        st = {"cn": {"own_id": "粤航警999/26", "military": True, "title": "军事演习—粤航警999/26", "groups": groups,
                     "validity": {"end": "2026-12-12T09:00:00+00:00"}}}
        self.assertEqual([k for k, _ in F.same_area(EN, st)], ["cn"])
        self.assertIn("粤航警999/26", F.facts_for(EN, st, NOW))
        prop = F.propose_add(c, ANS, EN, "20261210030000-abcdef", "m", NOW)
        with self.assertRaises(F.Rejected):
            F.merge_add(st, prop, NOW)
        import json, os, tempfile
        from unittest import mock
        import data_crypt
        import qwen_chat as Q
        box = data_crypt.encrypt_bytes(json.dumps({"req": "20261210030000-abcdef", "messages": [
            {"role": "user", "content": "追加して\n" + EN}]}, ensure_ascii=False).encode(), "k")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"VIEWER_KEY": "k", "CHAT_BOX": box.decode()}), \
             mock.patch.object(Q, "answer", return_value="粤航警999/26 として収集済みです") as m:
            sp = Path(d) / "s.json"
            sp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            out = Path(d) / "r.enc"
            Q.main(["--model", "m.gguf", "--out", str(out), "--msa-state", str(sp)])
            res = json.loads(data_crypt.decrypt_bytes(out.read_bytes(), "k"))
        self.assertNotIn("proposal", res)
        self.assertFalse(m.called)                       # 決まった答え(モデルを使わない)
        self.assertIn("粤航警999/26", res["reply"])

    def test_english_validity_formats(self):
        """英語版の期間のいろいろな書き方を、Qwen に頼らず読む(2026-12-10)。"""
        now = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)
        cases = {
            "FROM 092320UTC TO 100021UTC DEC": ("2026-12-09T23:20", "2026-12-10T00:21", 1),
            "FROM 092320UTC DEC TO 100021UTC DEC": ("2026-12-09T23:20", "2026-12-10T00:21", 1),
            "092320UTC TO 100021UTC DEC": ("2026-12-09T23:20", "2026-12-10T00:21", 1),
            "FROM 300000UTC NOV TO 020000UTC DEC": ("2026-11-30T00:00", "2026-12-02T00:00", 1),
            "FROM 300000UTC TO 020000UTC JAN 2027": ("2026-12-30T00:00", "2027-01-02T00:00", 1),
            "FROM 0800 TO 1700 BEIJING TIME ON 12 DEC": ("2026-12-12T00:00", "2026-12-12T09:00", 1),
            "DAILY 0000 TO 0900 UTC 14 TO 16 DEC": ("2026-12-14T00:00", "2026-12-16T09:00", 3),
        }
        for t, (a, b, n) in cases.items():
            v = F.english_validity(t, now)
            self.assertEqual((v["start"][:16], v["end"][:16], v["period_count"]), (a, b, n), t)
        self.assertIsNone(F.english_validity("AREA 21-47.00N 113-38.00E 21-44.00N 113-41.00E", now))

    def test_english_circle_same_area(self):
        """英語版の円「WITHIN 3 KM RADIUS OF …」を64点の円で読み、中国語版の円と同じ区域と分かる(GD735/26 = 粤航警859/26)。"""
        zh = "粤航警859/26，南海，11月27日至29日，每天0200时至0600时，在以20-26.31N 110-59.89E为圆心，半径3公里的圆形范围进行装备测试，禁止驶入。"
        en = ("GD735/26 SOUTH CHINA SEA EQUIPMENT TEST IN AREA WITHIN 3 KM RADIUS OF 20-26.31N 110-59.89E "
              "FROM 1800 UTC TO 2200 UTC DAILY FROM 26 TO 28 NOV.ENTERING PROHIBITED. GUANGDONG MSA CHINA")
        self.assertEqual([len(g) for g in M.parse_coordinate_groups(en)], [64])
        for t in ("CENTERED AT 20-26.31N 110-59.89E WITHIN A RADIUS OF 2NM.", "RADIUS 2NM CENTERED AT 20-26.31N 110-59.89E."):
            self.assertEqual([len(g) for g in M.parse_coordinate_groups(t)], [64], t)
        st = {"u": {"own_id": "粤航警859/26", "military": True, "title": "装备测试—粤航警859/26",
                    "groups": M.parse_coordinate_groups(zh), "url": "u"}}
        self.assertEqual([k for k, _ in F.same_area(en, st)], ["u"])
        st["u"]["groups"] = M.parse_coordinate_groups(zh.replace("半径3公里", "半径5公里"))
        self.assertEqual(F.same_area(en, st), [])

    def test_chinese_ship_name_and_beijing_time(self):
        """粤航警811/26: 「11月6日至11月16日，“未来”轮在以…」(日付と「在」の間に船名)を収集と同じ読み取りで北京時間として読む。
        読めない中国語の本文で Qwen が UTC と答えても、北京時間として扱う。"""
        t = ("粤航警811/26，南海，11月6日至11月16日，“未来”轮在以20-16.65N 113-32.50E为圆心，半径1海里水域，"
             "及以19-45.00N 113-47.50E为圆心，半径1海里水域范围内进行海上设备测试活动。注意避让。")
        v = F.validity_from(t, "", {})
        self.assertEqual((v["start"], v["end"]), ("2026-11-05T16:00:00+00:00", "2026-11-16T16:00:00+00:00"))
        self.assertEqual([len(g) for g in M.parse_coordinate_groups(t)], [64, 64])
        v = F.validity_from("XX，11月6日至11月16日，进行", "",
                            {"periods": [{"start": "2026-11-06 00:00", "end": "2026-11-16 23:59"}], "timezone": "UTC"})
        self.assertEqual(v["start"], "2026-11-05T16:00:00+00:00")

    def test_concave_ring_keeps_written_order(self):
        """粤航警808/26: へこみのある8点の区域は、書いてある順でつなぐ(角度順に並べ替えるとジグザグになる)。
        書いてある順が交差する(上の段→下の段の順で書いた四角)ときは、従来どおり角度順に直す。"""
        t = ("粤航警808/26，南海，11月6日至12日，每天0200时至0600时，在以下八点连线海域内进行装备测试：（1）110-31.58E，20-23.73N；"
             "（2）110-53.36E，20-25.86N；（3）110-53.41E，20-25.40N；（4）111-01.03E，20-26.05N；（5）111-01.13E，20-24.97N；"
             "（6）110-35.80E，20-22.80N；（7）110-35.74E，20-23.27N；（8）110-31.79E，20-22.62N。禁止驶入。")
        g = M.parse_coordinate_groups(t)[0]
        self.assertEqual(M._order_ring_points(g), g)
        sq = [{"lat": 1, "lon": 0}, {"lat": 1, "lon": 1}, {"lat": 0, "lon": 0}, {"lat": 0, "lon": 1}]   # 蝶ネクタイの順
        r = M._order_ring_points(sq)
        self.assertNotEqual(r, sq)
        self.assertFalse(M._ring_self_intersects(r))

    def test_english_formats_from_samples(self):
        """海事局の英語版の実例(2026-12-10、85件)にあった書き方。中国語版の組と同じ期間になること。"""
        now = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)
        cases = {
            # 1日に2つの時間帯(日をまたぐものあり)。中国語版 云航警206/26「自12月6日至8日每日0500时至1000时及1500时至1800时」と同じ
            "GUN FIRING 2100UTC TO 0200UTC AND 0700UTC TO 1000UTC DAILY FROM 5 DEC TO 8 DEC IN AREA": ("2026-12-05T21:00", "2026-12-08T10:00", 6),
            # 日時の組が続き、月が最後だけ
            "FROM 080400UTC TO 081000UTC，082200UTC TO 091000UTC DEC. WIDE BERTH": ("2026-12-08T04:00", "2026-12-09T10:00", 2),
            # 時刻なしの日付の範囲 = 北京時間の終日
            "SEA TRIAL WORK FROM 8 TO 17 DEC. CAUTION": ("2026-12-07T16:00", "2026-12-17T16:00", 1),
            "FROM 7 DEC. TO 9 DEC.CAUTION": ("2026-12-06T16:00", "2026-12-09T16:00", 1),
            "FROM 29 NOV TO 01 DEC,LENGTH": ("2026-11-28T16:00", "2026-12-01T16:00", 1),
            "24 HOURS DAILY FROM 6st TO 31st DEC 2026.SAND": ("2026-12-05T16:00", "2026-12-31T16:00", 1),
            # FROM NOW(始まりは発布时间)、年が2桁
            "发布时间：2026-12-03 10:20 X FROM NOW TO 061600 UTC JAN 27 IN AREA": ("2026-12-03T02:20", "2027-01-06T16:00", 1),
            "0100 UTC TO 0400 UTC DAILY FROM 26 TO 27 NOV. ENTERING": ("2026-11-26T01:00", "2026-11-27T04:00", 2),
        }
        for t, (a, b, n) in cases.items():
            v = F.english_validity(t, now)
            self.assertIsNotNone(v, t)
            self.assertEqual((v["start"][:16], v["end"][:16], v["period_count"]), (a, b, n), t)
        self.assertEqual(F.activity_from("GUN FIRING—LYG183/26"), "实弹射击")
        self.assertEqual(F.activity_from("WRECKAGE FROM THE ROCKET WILL FALL—HN265/26"), "火箭残骸掉落")
        self.assertEqual(F.activity_from("MILITARY EXERCISES—HN263/26"), "军事训练")
        self.assertEqual(F.activity_from("SOMETHING ELSE", {"activity": "军事活动"}), "军事活动")
        # 中国語: 1日に2つの時間帯
        v = M.summarize_validity("自12月6日至8日每日0500时至1000时及1500时至1800时在34-02.13N120-22.10E诸点连线范围内进行实弹射击。", 2026)
        self.assertEqual((v["start"].isoformat()[:16], v["end"].isoformat()[:16]), ("2026-12-05T21:00", "2026-12-08T10:00"))


if __name__ == "__main__":
    unittest.main()
