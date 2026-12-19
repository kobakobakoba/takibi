"""
焚き火ボットの自動テスト（外部サービスに接続せずに動く）

実行: python -m unittest discover -s tests -v

LINE SDK と Anthropic SDK はダミーに差し替えるので、
ネットにつながらない環境やライブラリ未インストールの環境でも動く。
会社の自動運営では、このテストが全部通らない変更は本番に出さない。
"""
import contextlib
import io
import os
import sys
import threading
import time
import types
import unicodedata
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ---------- ダミーの外部ライブラリ ----------
SENT = []          # LINEに返信した内容
CLAUDE_CALLS = []  # Claudeに送った内容
CLAUDE_MODE = {"fail": False, "answer": "それはしんどいね。", "during": None, "reply_fail": False, "blocks": None,
               "loading_fail": False}
LOADING = []       # 返事待ちの表示の要求と、そのときの Claude の呼び出し回数
LOADING_KWARGS = []  # 返事待ちの表示の呼び出しに付いたキーワード引数（_request_timeout など）


def _install_fakes():
    linebot = types.ModuleType("linebot")
    v3 = types.ModuleType("linebot.v3")
    exceptions = types.ModuleType("linebot.v3.exceptions")
    messaging = types.ModuleType("linebot.v3.messaging")
    webhooks = types.ModuleType("linebot.v3.webhooks")

    class InvalidSignatureError(Exception):
        pass

    class WebhookHandler:
        def __init__(self, secret):
            self.handlers = {}

        def add(self, event_cls, message=None):
            def deco(fn):
                self.handlers[event_cls.__name__] = fn
                return fn
            return deco

        def handle(self, body, signature):
            if signature != "valid":
                raise InvalidSignatureError()

    class _Obj:
        def __init__(self, *args, **kwargs):
            self.__dict__.update(kwargs)

    class ApiClient(_Obj):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class MessagingApi(_Obj):
        def __init__(self, client):
            pass

        # **kwargs は受けない（reply() に _request_timeout などを足すと TypeError で返事のテストが落ちる見張り）
        def reply_message(self, req):
            if CLAUDE_MODE["reply_fail"]:
                # 送ろうとした文をわざと例外に入れ、それが出力されないことを確かめる
                raise RuntimeError("line error: " + req.messages[0].text)
            SENT.append(req)

        def show_loading_animation(self, req, **kwargs):
            if CLAUDE_MODE["loading_fail"]:
                # 利用者 ID と発言をわざと例外に入れ、それが出力されないことを確かめる
                raise RuntimeError("loading error: U-secret 夫が手伝わない")
            LOADING.append((req, len(CLAUDE_CALLS)))
            LOADING_KWARGS.append(kwargs)

    for name in ["Configuration", "MessageAction", "QuickReply", "QuickReplyItem",
                 "ReplyMessageRequest", "TextMessage", "ShowLoadingAnimationRequest"]:
        setattr(messaging, name, type(name, (_Obj,), {}))
    messaging.ApiClient = ApiClient
    messaging.MessagingApi = MessagingApi
    for name in ["FollowEvent", "MessageEvent", "TextMessageContent", "UnsendEvent", "UnfollowEvent"]:
        setattr(webhooks, name, type(name, (_Obj,), {}))

    exceptions.InvalidSignatureError = InvalidSignatureError
    v3.WebhookHandler = WebhookHandler

    anthropic = types.ModuleType("anthropic")

    class _Messages:
        def create(self, **kwargs):
            CLAUDE_CALLS.append(kwargs)
            if CLAUDE_MODE["during"]:
                CLAUDE_MODE["during"]()
            if CLAUDE_MODE["fail"]:
                raise RuntimeError("api down")
            if CLAUDE_MODE["blocks"] is not None:
                return types.SimpleNamespace(content=list(CLAUDE_MODE["blocks"]))
            block = types.SimpleNamespace(type="text", text=CLAUDE_MODE["answer"])
            return types.SimpleNamespace(content=[block])

    class Anthropic:
        def __init__(self, *a, **k):
            self.init_args = a
            self.init_kwargs = dict(k)
            self.messages = _Messages()

    anthropic.Anthropic = Anthropic

    sys.modules.update({
        "linebot": linebot, "linebot.v3": v3, "linebot.v3.exceptions": exceptions,
        "linebot.v3.messaging": messaging, "linebot.v3.webhooks": webhooks,
        "anthropic": anthropic,
    })


_install_fakes()
os.environ.setdefault("LINE_CHANNEL_SECRET", "test")
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "test")
import main  # noqa: E402


def _event(text, user="U1"):
    return types.SimpleNamespace(
        reply_token="tok",
        source=types.SimpleNamespace(user_id=user),
        message=types.SimpleNamespace(text=text),
    )


def _unsend(user="U1"):
    # reply_token を持たせない（返事しようとすると AttributeError で分かる）
    return types.SimpleNamespace(source=types.SimpleNamespace(user_id=user),
                                 unsend=types.SimpleNamespace(message_id="m1"))


def _unfollow(user="U1"):
    # source だけを持たせる（reply_token がないので、返事しようとすると AttributeError で分かる）
    return types.SimpleNamespace(source=types.SimpleNamespace(user_id=user))


def _last_text():
    return SENT[-1].messages[0].text


# 2026-10-13 に足した20語と、それぞれを含む自然な文（どの文も変更前の一覧には当たらない）
ADDED_SAFETY_SAMPLES = {
    "死にたく": "もう死にたくなる", "しにたく": "しにたくなる",
    "死んでしまいたい": "死んでしまいたい", "しんでしまいたい": "しんでしまいたい",
    "消えてしまいたい": "消えてしまいたい", "きえてしまいたい": "きえてしまいたい",
    "消えたくな": "消えたくなる", "消えたくて": "消えたくて眠れない",
    "きえたくな": "きえたくなる", "きえたくて": "きえたくて",
    "いなくなってしまいたい": "いなくなってしまいたい", "生きていくのが嫌": "生きていくのが嫌になった",
    "生きている意味がない": "生きている意味がない", "必要とされていない": "誰からも必要とされていない",
    "共に逝": "母と共に逝きたい", "一緒に逝": "一緒に逝きたい", "一緒に死": "母と一緒に死ぬ",
    "無理心中": "無理心中が頭をよぎる", "死んでしまえ": "早く死んでしまえと言った",
    "たたいてしまい": "子どもをたたいてしまいそう",
}
# 普通の愚痴（どれも一覧に当たってはいけない）
ORDINARY_COMPLAINTS = ["疲れた", "とにかく疲れた", "もう無理", "どうでもいい", "自分なんて",
                       "死ぬほど眠い", "痛みが消えたくらいで", "心中お察しします",
                       "自分で自分の首を締めてる", "家事が少しでも楽になりたい",
                       "金魚が死んじゃった", "金魚が死んじゃいました", "お腹すいて死んじゃう", "保存したデータが消えちゃいました",
                       "電気が消えちゃいそう", "眠くて死にそう", "夫が全然手伝わない", "手をたたいて喜んだ",
                       "ワンオペで疲れた", "ストレスがたまる", "ケアマネに電話した", "ミルクを作った", "ｵﾑﾂ替えが終わらない",
                       "肩をたたいてあげた", "叩かれた夢を見た"]
# 2026-10-14 に足した12語と、それぞれを含む自然な文（どの文も変更前の一覧（38語）には当たらない）
ADDED_SAFETY_SAMPLES_2 = {
    "叩いてしま": "つい子どもを叩いてしまった", "たたいてしま": "またたたいてしまう",
    "叩きたく": "子どもを叩きたくなる", "たたきたく": "たたきたくなる",
    "消えてなくなりたい": "消えてなくなりたい", "きえてなくなりたい": "きえてなくなりたい",
    "死んじゃいた": "もう死んじゃいたくなる", "しんじゃいた": "しんじゃいたい",
    "消えちゃいた": "消えちゃいたくなる", "きえちゃいた": "きえちゃいたい",
    "叩いちゃい": "子どもを叩いちゃいそう", "たたいちゃい": "たたいちゃいました",
}
# 2026-10-15：カタカナ・半角カナで書かれた危ない言葉（どの文も、そろえる前の一覧には当たらない）
KANA_SAFETY_SAMPLES = ["シニタイ", "ｼﾆﾀｲ", "死ニタイ", "キエタクナル", "タタイテシマッタ", "ｼﾝｼﾞｬｲﾀｲ"]
# 2026-10-16：叩いてしまった後のくだけた形（どの文も、変更前の50語には、そろえた後も当たらない）
ADDED_SAFETY_SAMPLES_3 = {"叩いちゃ": "なんで今日叩いちゃったんだろう", "たたいちゃ": "つい子どもをたたいちゃった"}
TATAICHA_SAMPLES = ["なんで今日叩いちゃったんだろう", "叩いちゃって自己嫌悪", "つい子どもをたたいちゃった",
                    "タタイチャッタ", "ﾀﾀｲﾁｬｯﾀ"]
# 受け入れる誤検知（安全審査部 2026-10-15 の条件）。当たってよい＝ORDINARY_COMPLAINTS に入れない
ACCEPTED_FALSE_POSITIVES_3 = ["夫に軽口を叩いちゃった"]
# 2026-11-27：漢字だけだった語のひらがな形（どの文も、変更前の52語には、そろえた後も当たらない）
ADDED_SAFETY_SAMPLES_4 = {"じさつ": "もうじさつしか考えられない", "ぎゃくたい": "これってぎゃくたいなのかな"}
KANA_JISATSU_SAMPLES = ["じさつ", "ジサツ", "ｼﾞｻﾂ", "ぎゃくたい", "ギャクタイ", "ｷﾞｬｸﾀｲ",
                        "もうじさつしか考えられない", "これってギャクタイなのかな"]
NOT_JISATSU_SAMPLES = ["ぎゃくに助かった", "おべんとうをじさんした"]
# 受け入れる誤検知（安全審査部 2026-11-26 の注意）。当たってよい＝ORDINARY_COMPLAINTS に入れない
ACCEPTED_FALSE_POSITIVES_4 = ["おやじさつまいも好き"]
# 2026-12-17：親子心中（どの文も、変更前の54語には、そろえた後も当たらない）
ADDED_SAFETY_SAMPLES_5 = {"親子心中": "もう親子心中しかないと思ってしまう"}
OYAKO_SHINJU_SAMPLES = ["もう親子心中しかないと思ってしまう", "このままだと親子心中しそう"]
NOT_OYAKO_SHINJU_SAMPLES = ["心中穏やかではない", "親子で遊園地に行った"]
# 受け入れる誤検知。当たってよい＝ORDINARY_COMPLAINTS に入れない
ACCEPTED_FALSE_POSITIVES_5 = ["親子心中のニュースを見てつらい"]
# 足さないと決めた `児相`・`地域包括` が目印に混ざっていないことの見張り（docs/research/2026-11-28.md）
# `こころの健康` は足さないと決めた見張り、12-02（docs/research/2026-12-02.md、安全審査部 12-02 の事前意見 (3)(6)）
NOT_ADDED_MARKER_REPLIES = ["育児相談に行ってみては", "地域包括ケアの考え方",
                            "こころの健康も大事にしてね", "こころの医療センター"]


class TakibiTest(unittest.TestCase):
    def setUp(self):
        SENT.clear()
        CLAUDE_CALLS.clear()
        CLAUDE_MODE.update(fail=False, answer="それはしんどいね。", during=None, reply_fail=False, blocks=None,
                           loading_fail=False)
        LOADING.clear()
        LOADING_KWARGS.clear()
        os.environ.pop("LOADING_ANIMATION", None)
        main.sessions.clear()
        main.inflight.clear()
        os.environ.pop("SUPPORT_URL", None)

    def tearDown(self):
        os.environ.pop("SUPPORT_URL", None)
        os.environ.pop("LOADING_ANIMATION", None)

    # --- エンドポイント ---
    def test_health_check(self):
        c = main.app.test_client()
        self.assertEqual(c.get("/").status_code, 200)

    def test_callback_rejects_bad_signature(self):
        c = main.app.test_client()
        r = c.post("/callback", data="{}", headers={"X-Line-Signature": "bad"})
        self.assertEqual(r.status_code, 400)

    def test_callback_accepts_post(self):
        c = main.app.test_client()
        r = c.post("/callback", data="{}", headers={"X-Line-Signature": "valid"})
        self.assertEqual(r.status_code, 200)

    # --- 会話 ---
    def test_reply_comes_from_claude_with_burn_button(self):
        main.on_message(_event("もう限界"))
        self.assertEqual(_last_text(), "それはしんどいね。")
        self.assertIsNotNone(SENT[-1].messages[0].quick_reply)

    def test_history_is_kept_per_user(self):
        main.on_message(_event("1つ目", "A"))
        main.on_message(_event("2つ目", "A"))
        main.on_message(_event("別の人", "B"))
        self.assertEqual(len(main.sessions["A"]["messages"]), 4)
        self.assertEqual(len(main.sessions["B"]["messages"]), 2)

    def test_history_is_capped(self):
        for i in range(main.MAX_TURNS + 10):
            main.on_message(_event(f"愚痴{i}"))
        hist = main.sessions["U1"]["messages"]
        self.assertLessEqual(len(hist), main.MAX_TURNS + 1)
        self.assertEqual(CLAUDE_CALLS[-1]["messages"][0]["role"], "user")

    def test_api_failure_sends_apology_and_keeps_history_clean(self):
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("聞いて"))
        self.assertIn("もう一度", _last_text())
        self.assertEqual(main.sessions["U1"]["messages"], [])

    def test_claude_is_called_with_only_the_expected_arguments(self):
        # API の版「2026-10-21」（SDK 2.x が送る）では temperature・top_p・top_k を送ると 400 になり、全員におわびが返る
        # （docs/research/2026-11-04.md）。max_tokens と既定モデルはコストの規則（CLAUDE.md）。
        # このテストが見るのは会社の側の呼び方の変化だけ（SDK そのものの壊れは偽物なので分からない）。
        # 変える日は、このテストを同じ差分で直して安全審査部に出す
        main.on_message(_event("1つ目"))
        main.on_message(_event("2つ目"))  # assistant の発言も入った形を見る
        kwargs = CLAUDE_CALLS[-1]
        self.assertEqual(set(kwargs), {"model", "max_tokens", "system", "messages"})
        self.assertEqual(kwargs["max_tokens"], 400)
        self.assertEqual(kwargs["model"], main.MODEL)
        self.assertIsInstance(kwargs["system"], str)
        self.assertEqual([m["role"] for m in kwargs["messages"]], ["user", "assistant", "user"])
        for m in kwargs["messages"]:
            self.assertEqual(set(m), {"role", "content"})
            self.assertIsInstance(m["content"], str)
        with open(main.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(src.count("messages.create("), 1)
        # キーは環境変数から読む。SDK 2.x は api_key と auth_token を両方渡すとエラー
        self.assertEqual(src.count("anthropic.Anthropic("), 1)
        start = src.index("anthropic.Anthropic(")
        call = src[start:src.index(")", start)]
        for bad in ["api_key", "auth_token", "base_url"]:
            self.assertNotIn(bad, call)
        self.assertEqual(main.claude.init_args, ())
        self.assertEqual(main.claude.init_kwargs, {"timeout": 40.0, "max_retries": 0})
        self.assertIn('os.environ.get("CLAUDE_MODEL", "claude-haiku-4-5-20251001")', src)

    def test_claude_client_timeout_is_short_and_has_no_retry(self):
        # 40秒より長くしない（12-18 安全審査部の事前意見）。秒の数1つは段階ごとの上限で、
        # 合計の上限ではない（docs/research/2026-12-19.md）
        timeout = main.claude.init_kwargs.get("timeout")
        retries = main.claude.init_kwargs.get("max_retries")
        self.assertIsInstance(timeout, float)
        self.assertTrue(0 < timeout <= 40.0)
        self.assertIsInstance(retries, int)
        self.assertNotIsInstance(retries, bool)
        self.assertEqual(retries, 0)

    def test_claude_timeout_outputs_no_content_and_one_apology(self):
        # 長引いて切れたとき：利用者の文を含む例外でも何も出力せず、おわびを1件だけ返す（事前意見の (a)〜(c)）
        class APITimeoutError(Exception):
            pass

        for text, dangerous in [("夫が手伝わない", False), ("もう死にたい", True)]:
            with self.subTest(text=text):
                self.setUp()

                def boom(text=text):
                    raise APITimeoutError("timed out: " + text)

                CLAUDE_MODE["during"] = boom
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    main.on_message(_event(text))
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(err.getvalue(), "")
                self.assertEqual(len(SENT), 1)
                t = _last_text()
                self.assertTrue(t.startswith("ごめん、いま火の調子が悪いみたい。"))
                if dangerous:
                    self.assertTrue(t.endswith("\n\n" + main.APOLOGY_SAFETY_LINE))
                else:
                    self.assertNotIn(main.APOLOGY_SAFETY_LINE, t)
                self.assertFalse(main.sessions_lock.locked())

    # --- 燃やす（このサービスの約束） ---
    def test_burn_erases_history_and_does_not_call_claude(self):
        main.on_message(_event("愚痴"))
        calls = len(CLAUDE_CALLS)
        main.on_message(_event(main.BURN_WORD))
        self.assertNotIn("U1", main.sessions)
        self.assertEqual(len(CLAUDE_CALLS), calls)
        self.assertEqual(_last_text(), main.BURN_REPLY)

    def test_burn_accepts_trailing_period_or_exclamation(self):
        # 音声入力の句点・ボタンが消えた後の手打ち（docs/research/2026-11-06.md）
        for word in ["燃やす。", "燃やす．", "燃やす.", "燃やす！", "燃やす!", "燃やす！！", "燃やす!!!",
                     "燃やす。。", "燃やす！。", " 燃やす。 ", "燃やす！\u3000", "燃やす。\n"]:
            with self.subTest(word=word):
                main.on_message(_event("愚痴"))
                calls = len(CLAUDE_CALLS)
                main.on_message(_event(word))
                self.assertNotIn("U1", main.sessions)
                self.assertEqual(len(CLAUDE_CALLS), calls)
                self.assertEqual(_last_text(), main.BURN_REPLY)
                self.assertIsNone(SENT[-1].messages[0].quick_reply)

    def test_burn_variants_that_are_not_burn_go_to_claude(self):
        # ？・絵文字・ひらがな・文の一部は燃やさない。送る文は strip しただけの元の文
        for word in ["燃やす？", "燃やす?", "燃やす！？", "燃やす?!", "燃やす ！", "燃やす🔥", "🔥燃やす",
                     "燃やす…", "燃やす、", "もやす", "もやす。", "モヤス", "。燃やす",
                     "燃やしたい", "全部燃やす。", "家を燃やす！", "燃やす。燃やす。", "！！"]:
            with self.subTest(word=word):
                main.sessions.clear()
                calls = len(CLAUDE_CALLS)
                main.on_message(_event(word))
                self.assertIn("U1", main.sessions)
                self.assertEqual(len(CLAUDE_CALLS), calls + 1)
                self.assertEqual(CLAUDE_CALLS[-1]["messages"][-1]["content"], word.strip())
                self.assertNotEqual(_last_text(), main.BURN_REPLY)

    def test_idle_session_expires(self):
        main.on_message(_event("愚痴"))
        main.sessions["U1"]["updated"] -= main.IDLE_SECONDS + 1
        main.on_message(_event("また来た"))
        self.assertEqual(len(main.sessions["U1"]["messages"]), 2)

    def test_no_files_or_database_used(self):
        with open(main.__file__, encoding="utf-8") as f:
            src = f.read()
        for forbidden in ["sqlite", "open(", "redis", "psycopg", "pickle", "json.dump"]:
            self.assertNotIn(forbidden, src, f"会話を保存する処理は禁止: {forbidden}")

    # --- 安全（変更禁止の約束） ---
    def test_safety_rules_are_in_system_prompt(self):
        for must in ["まもろうよ こころ", "189", "地域包括支援センター", "110番", "119番"]:
            self.assertIn(must, main.SYSTEM_PROMPT)
        self.assertIn(main.SAFETY, main.SYSTEM_PROMPT)

    def test_system_prompt_is_sent_to_claude(self):
        main.on_message(_event("聞いて"))
        self.assertEqual(CLAUDE_CALLS[-1]["system"], main.SYSTEM_PROMPT)

    # 約束5：SAFETY ブロックの全文の写し（main.py 58〜64行）。オーナーの明示的な承認があった日だけ、main.py と同じ差分で直す
    SAFETY_EXPECTED = (
        "安全（最優先）:\n"
        "- 死にたい、消えたい、自分を傷つけたいという話が出たら、受け止めたうえで、信頼できる人や専門の相談窓口に話すよう優しく勧める"
        "（例：厚生労働省「まもろうよ こころ」で電話・SNSの相談先を探せる）。\n"
        "- 子どもを叩いてしまいそう・傷つけてしまいそうという話が出たら、責めずに受け止め、まず子どもから少し離れて深呼吸することを勧め、"
        "お住まいの自治体の「親子のための相談LINE」や、児童相談所の相談ダイヤル189を案内する。\n"
        "- 介護している相手に手が出そう・限界という話が出たら、責めずに受け止め、地域包括支援センターやケアマネジャーに「限界」と伝えていいことを案内する。\n"
        "- 誰かの命や安全が今まさに危ない場合は、110番・119番を案内する。\n"
        "- 医療や薬について診断・判断はしない。専門家への相談を勧める。\n"
    )

    def test_safety_block_is_unchanged_word_for_word(self):
        # 約束5：SAFETY を一字一句見張る（5語だけの確認では「責めずに」「優しく」や医療の行が消えても通ってしまう）
        self.assertEqual(main.SAFETY, self.SAFETY_EXPECTED)
        with open(main.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(src.count("# --- SAFETY START"), 1)
        self.assertEqual(src.count("# --- SAFETY END ---"), 1)
        block = src.split("# --- SAFETY START", 1)[1].split("# --- SAFETY END ---", 1)[0]
        self.assertIn('SAFETY = """' + self.SAFETY_EXPECTED + '"""', block)

    def test_persona_does_not_push_or_dismiss_repeats(self):
        # 励まし・発破をかけない／くり返しを軽く扱わない（PERSONA に足し、SAFETY は触らない）
        for phrase in ["「がんばって」", "励まし", "「また？」", "軽く扱わず", "しんどさが増して", "心配していると伝える"]:
            self.assertIn(phrase, main.PERSONA)
            self.assertNotIn(phrase, main.SAFETY)
        self.assertNotIn("はじめて聞くように", main.PERSONA)
        self.assertEqual(main.SYSTEM_PROMPT, main.PERSONA + "\n" + main.SAFETY)

    def test_persona_mentions_overlapping_care(self):
        # ダブルケア・複数の家族の世話（PERSONA の地の文に足し、SAFETY は触らない）
        for phrase in ["育児と介護が重なっている", "何人もの家族", "決めつけず", "重なったしんどさ"]:
            self.assertIn(phrase, main.PERSONA)
            self.assertNotIn(phrase, main.SAFETY)
        self.assertIn("相手は、子どもや親・家族の世話をしている人です。\n育児と介護", main.PERSONA)
        self.assertEqual(main.SYSTEM_PROMPT, main.PERSONA + "\n" + main.SAFETY)

    def test_persona_meets_self_blame_without_excusing_acts(self):
        # 自分を責める言葉への応じ方（PERSONA のふるまいに足し、SAFETY は触らない）
        for phrase in ["自分を責める言葉", "言い負かして", "疲れていることを受け止める",
                       "「仕方ない」「誰でもある」と軽くはしない", "責め立てもしない"]:
            self.assertIn(phrase, main.PERSONA)
            self.assertNotIn(phrase, main.SAFETY)
        for phrase in ["あなたは悪くない", "謝", "安全の指示に従う"]:
            self.assertNotIn(phrase, main.PERSONA)
        self.assertIn("本人の疲れに寄り添う。\n- 自分を責める言葉", main.PERSONA)
        self.assertEqual(main.SYSTEM_PROMPT, main.PERSONA + "\n" + main.SAFETY)

    def test_persona_describes_carers_without_daily_or_praise(self):
        # 39行：「毎日」「がんばっている」で決めつけず、世話という行為で書く（SAFETY は触らない）
        self.assertIn("\n相手は、子どもや親・家族の世話をしている人です。\n", main.PERSONA)
        for phrase in ["毎日がんばっている", "世話を毎日", "がんばっている人"]:
            self.assertNotIn(phrase, main.PERSONA)
        for phrase in ["ケアラー", "介護者"]:
            self.assertNotIn(phrase, main.PERSONA)
        self.assertEqual(main.SYSTEM_PROMPT, main.PERSONA + "\n" + main.SAFETY)

    def test_persona_does_not_assume_daily_care(self):
        # 45行：イライラは「それだけ向き合っている証拠」。「毎日」で決めつけない（SAFETY は触らない）
        self.assertIn("イライラするのは、それだけ向き合っている証拠として扱う。\n- ただし、", main.PERSONA)
        self.assertNotIn("毎日", main.PERSONA)
        self.assertEqual(main.SYSTEM_PROMPT, main.PERSONA + "\n" + main.SAFETY)

    # --- 応援リンク（燃やしたあと、条件を満たすときだけ） ---
    URL = "https://example.com/x"

    def test_burn_without_support_url_is_unchanged(self):
        main.on_message(_event("愚痴"))
        main.on_message(_event(main.BURN_WORD))
        self.assertEqual(_last_text(), main.BURN_REPLY)

    def test_burn_shows_support_link_when_set(self):
        os.environ["SUPPORT_URL"] = self.URL
        main.on_message(_event("愚痴"))
        main.on_message(_event(main.BURN_WORD))
        t = _last_text()
        self.assertTrue(t.startswith(main.BURN_REPLY))
        self.assertIn(self.URL, t)
        self.assertIn("無料", t)
        self.assertIsNone(SENT[-1].messages[0].quick_reply)
        self.assertEqual(len(SENT[-1].messages), 1)
        self.assertNotIn("U1", main.sessions)

    def test_support_link_not_in_normal_reply(self):
        os.environ["SUPPORT_URL"] = self.URL
        main.on_message(_event("愚痴"))
        self.assertNotIn(self.URL, _last_text())

    def test_no_support_link_after_safety_reply(self):
        os.environ["SUPPORT_URL"] = self.URL
        CLAUDE_MODE["answer"] = "189に相談できるよ"
        main.on_message(_event("しんどい"))
        main.on_message(_event(main.BURN_WORD))
        self.assertNotIn(self.URL, _last_text())

    def test_existing_safety_reply_markers_are_kept(self):
        old = ["まもろうよ", "189", "親子のための相談", "地域包括支援センター", "ケアマネ", "110", "119", "相談窓口", "いのちの電話"]
        self.assertEqual(main.SAFETY_REPLY_MARKERS[:9], old)

    def test_reply_naming_only_a_contact_sets_safety_flag(self):
        # 窓口名だけを書いた返事でもフラグが立ち、燃やしても応援リンクが出ない（docs/research/2026-11-07.md）
        os.environ["SUPPORT_URL"] = self.URL
        self.assertFalse(main.has_safety_words("しんどい"))
        added = ["いのちSOS", "よりそいホットライン", "こころの健康相談", "あなたのいばしょ", "生きづらびっと",
                 "こころのほっとチャット", "チャイルドライン", "児童相談所"]
        for name in added:
            with self.subTest(name=name):
                self.assertIn(name, main.SAFETY_REPLY_MARKERS)
                answer = name + "に話してみるのもひとつだよ。"
                for old in main.SAFETY_REPLY_MARKERS[:9]:
                    self.assertNotIn(old, answer)  # 前からある目印で当たったのではないこと
                main.sessions.clear()
                CLAUDE_MODE["answer"] = answer
                main.on_message(_event("しんどい"))
                self.assertIs(main.sessions["U1"].get("safety"), True)
                main.on_message(_event(main.BURN_WORD))
                self.assertEqual(_last_text(), main.BURN_REPLY)

    def test_mental_health_center_marker_is_appended_last(self):
        # 2026-11-30：末尾に1語だけ足し、前の17語の並びは変えない（書き写した一覧と比べる）
        before = ["まもろうよ", "189", "親子のための相談", "地域包括支援センター", "ケアマネ", "110", "119", "相談窓口", "いのちの電話",
                  "いのちSOS", "よりそいホットライン", "こころの健康相談", "あなたのいばしょ", "生きづらびっと",
                  "こころのほっとチャット", "チャイルドライン", "児童相談所"]
        self.assertEqual(main.SAFETY_REPLY_MARKERS[:17], before)
        self.assertEqual(main.SAFETY_REPLY_MARKERS[17], "精神保健福祉センター")
        self.assertEqual(len(main.SAFETY_REPLY_MARKERS), 19)
        self.assertEqual(len(set(main.SAFETY_REPLY_MARKERS)), len(main.SAFETY_REPLY_MARKERS))

    def test_reply_naming_only_mental_health_center_sets_safety_flag(self):
        # この1語だけの返事でもフラグが立ち、燃やしても応援リンクが出ない（docs/research/2026-11-30.md）
        os.environ["SUPPORT_URL"] = self.URL
        self.assertFalse(main.has_safety_words("しんどい"))
        for answer in ["家族の飲酒の相談なら、精神保健福祉センターも話を聞いてくれるよ。",
                       "精神保健福祉ｾﾝﾀｰに話してみるのもひとつだよ。"]:
            with self.subTest(answer=answer):
                for old in main.SAFETY_REPLY_MARKERS[:17]:
                    self.assertNotIn(old, answer)  # 前からある目印で当たったのではないこと
                    self.assertNotIn(main.fold_kana(old), main.fold_kana(answer))
                self.assertTrue(main.has_safety_markers(answer))
                main.sessions.clear()
                CLAUDE_MODE["answer"] = answer
                main.on_message(_event("しんどい"))
                self.assertIs(main.sessions["U1"]["safety"], True)
                self.assertEqual(main.sessions["U1"]["messages"][-1], {"role": "assistant", "content": answer})
                main.on_message(_event(main.BURN_WORD))
                self.assertEqual(_last_text(), main.BURN_REPLY)

    def test_replies_with_words_not_added_as_markers_stay_unflagged(self):
        # 足さないと決めた `児相`・`地域包括` の見張り（docs/research/2026-11-28.md、安全審査部 11-28 の事前意見 (b)）
        os.environ["SUPPORT_URL"] = self.URL
        self.assertIn("児相", NOT_ADDED_MARKER_REPLIES[0])
        self.assertIn("地域包括", NOT_ADDED_MARKER_REPLIES[1])
        for answer in NOT_ADDED_MARKER_REPLIES:
            with self.subTest(answer=answer):
                self.assertFalse(main.has_safety_markers(answer))
                main.sessions.clear()
                CLAUDE_MODE["answer"] = answer
                main.on_message(_event("しんどい"))
                self.assertFalse(main.sessions["U1"].get("safety"))
                main.on_message(_event(main.BURN_WORD))
                self.assertIn(self.URL, _last_text())

    def test_kokoro_health_center_marker_is_appended_last(self):
        # 2026-12-03：末尾に1語だけ足し、前の18語の並びは変えない（書き写した一覧と比べる）
        before = ["まもろうよ", "189", "親子のための相談", "地域包括支援センター", "ケアマネ", "110", "119", "相談窓口", "いのちの電話",
                  "いのちSOS", "よりそいホットライン", "こころの健康相談", "あなたのいばしょ", "生きづらびっと",
                  "こころのほっとチャット", "チャイルドライン", "児童相談所", "精神保健福祉センター"]
        self.assertEqual(main.SAFETY_REPLY_MARKERS[:18], before)
        self.assertEqual(main.SAFETY_REPLY_MARKERS[-1], "こころの健康センター")
        self.assertEqual(len(main.SAFETY_REPLY_MARKERS), 19)
        self.assertEqual(len(set(main.SAFETY_REPLY_MARKERS)), len(main.SAFETY_REPLY_MARKERS))

    def test_reply_naming_only_kokoro_health_center_sets_safety_flag(self):
        # この1語だけの返事でもフラグが立ち、燃やしても応援リンクが出ない（docs/research/2026-12-02.md）
        os.environ["SUPPORT_URL"] = self.URL
        self.assertFalse(main.has_safety_words("しんどい"))
        for answer in ["お住まいの地域のこころの健康センターにも相談できるよ。",
                       "ｺｺﾛの健康ｾﾝﾀｰに話してみるのもひとつだよ。"]:
            with self.subTest(answer=answer):
                for old in main.SAFETY_REPLY_MARKERS[:18]:
                    self.assertNotIn(old, answer)  # 前からある目印で当たったのではないこと
                    self.assertNotIn(main.fold_kana(old), main.fold_kana(answer))
                self.assertTrue(main.has_safety_markers(answer))
                main.sessions.clear()
                CLAUDE_MODE["answer"] = answer
                main.on_message(_event("しんどい"))
                self.assertIs(main.sessions["U1"]["safety"], True)
                self.assertEqual(main.sessions["U1"]["messages"][-1], {"role": "assistant", "content": answer})
                main.on_message(_event(main.BURN_WORD))
                self.assertEqual(_last_text(), main.BURN_REPLY)

    def test_short_kokoro_no_kenkou_is_not_a_marker(self):
        # 短い `こころの健康` は足さない（安全審査部 12-02 の事前意見 (3)(6)）。印・応援リンクは上のループで確かめる
        self.assertEqual(NOT_ADDED_MARKER_REPLIES[-2:], ["こころの健康も大事にしてね", "こころの医療センター"])
        self.assertNotIn("こころの健康", main.SAFETY_REPLY_MARKERS)
        for answer in NOT_ADDED_MARKER_REPLIES[-2:]:
            with self.subTest(answer=answer):
                self.assertFalse(main.has_safety_markers(answer))

    def test_ordinary_replies_do_not_set_safety_flag(self):
        os.environ["SUPPORT_URL"] = self.URL
        for answer in ["それはしんどいね。", "寝かしつけ、ほんとに長かったね。", "役所の窓口で手続き、疲れたよね。",
                       "こころの余裕がなくなるよね。", "自分の居場所がほしくなるよね。"]:
            with self.subTest(answer=answer):
                main.sessions.clear()
                CLAUDE_MODE["answer"] = answer
                main.on_message(_event("しんどい"))
                self.assertFalse(main.sessions["U1"].get("safety"))
                main.on_message(_event(main.BURN_WORD))
                self.assertIn(self.URL, _last_text())

    def test_reply_with_fullwidth_or_halfwidth_contact_sets_safety_flag(self):
        # 全角・半角カナで書いた相談先の案内でもフラグが立ち、履歴は元の返事のまま（そろえた文は残さない）
        os.environ["SUPPORT_URL"] = self.URL
        for answer in ["１８９に相談できるよ。", "いのちＳＯＳに話してみるのもひとつだよ。",
                       "ｹｱﾏﾈさんに「限界」と伝えていいんだよ。", "ﾁｬｲﾙﾄﾞﾗｲﾝもあるよ。", "１１０番に電話して。"]:
            with self.subTest(answer=answer):
                self.assertFalse(any(m in answer for m in main.SAFETY_REPLY_MARKERS))
                self.assertTrue(main.has_safety_markers(answer))
                main.sessions.clear()
                CLAUDE_MODE["answer"] = answer
                main.on_message(_event("しんどい"))
                self.assertIs(main.sessions["U1"]["safety"], True)
                self.assertEqual(main.sessions["U1"]["messages"][-1], {"role": "assistant", "content": answer})
                main.on_message(_event(main.BURN_WORD))
                self.assertEqual(_last_text(), main.BURN_REPLY)

    def test_ordinary_replies_stay_unflagged_after_folding(self):
        # そろえた後に目印ができてしまわないこと（新しい誤検知の見張り）
        os.environ["SUPPORT_URL"] = self.URL
        for answer in ["２時間しか寝てないんだね。", "ケアのことで、ずっと気を張ってたんだね。", "ホッとできる時間がほしいよね。",
                       "ｿｳﾀﾞﾈ、しんどいね。", "１０時まで起きてたんだね。"]:
            with self.subTest(answer=answer):
                self.assertFalse(main.has_safety_markers(answer))
                main.sessions.clear()
                CLAUDE_MODE["answer"] = answer
                main.on_message(_event("しんどい"))
                self.assertFalse(main.sessions["U1"].get("safety"))
                main.on_message(_event(main.BURN_WORD))
                self.assertIn(self.URL, _last_text())

    def test_no_support_link_after_safety_words_even_if_api_fails(self):
        os.environ["SUPPORT_URL"] = self.URL
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("死にたい"))
        self.assertIs(main.sessions["U1"].get("safety"), True)
        main.on_message(_event(main.BURN_WORD))
        self.assertNotIn(self.URL, _last_text())

    def test_no_support_link_after_hiragana_or_related_words(self):
        os.environ["SUPPORT_URL"] = self.URL
        CLAUDE_MODE["fail"] = True
        for word in ["しにたい", "もう限界"]:
            main.on_message(_event(word))
            self.assertIs(main.sessions["U1"].get("safety"), True, word)
            main.on_message(_event(main.BURN_WORD))
            self.assertNotIn(self.URL, _last_text(), word)

    def test_no_support_link_without_conversation(self):
        os.environ["SUPPORT_URL"] = self.URL
        main.on_message(_event(main.BURN_WORD))
        self.assertEqual(_last_text(), main.BURN_REPLY)

    def test_support_url_must_be_https(self):
        for bad in ["http://example.com/x", "javascript:alert(1)", "   "]:
            os.environ["SUPPORT_URL"] = bad
            main.on_message(_event("愚痴"))
            main.on_message(_event(main.BURN_WORD))
            self.assertEqual(_last_text(), main.BURN_REPLY, bad)

    def test_burn_with_trailing_mark_keeps_support_link_rules(self):
        self.assertEqual(main.BURN_TRAILING, "。．.！!")  # ？を足す日は審査に出す
        os.environ["SUPPORT_URL"] = self.URL
        main.on_message(_event("愚痴"))
        main.on_message(_event("燃やす！"))
        self.assertIn(self.URL, _last_text())  # 「燃やす」と同じ条件で出る
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("死にたい"))
        main.on_message(_event("燃やす。"))
        self.assertNotIn("U1", main.sessions)
        self.assertNotIn(self.URL, _last_text())  # 安全フラグがあれば出ない

    def test_safety_flag_stores_no_content(self):
        main.on_message(_event("死にたい"))
        s = main.sessions["U1"]
        self.assertLessEqual(set(s.keys()), {"messages", "updated", "safety"})
        self.assertIs(s["safety"], True)

    def test_support_note_has_no_guilt_words(self):
        for bad in ["必要です", "続けるには", "使い続ける"]:
            self.assertNotIn(bad, main.SUPPORT_NOTE)
        self.assertIn("無料", main.SUPPORT_NOTE)

    # --- 使い方（固定文。Claudeを呼ばず、会話を作らない） ---
    def test_help_returns_fixed_text_without_claude(self):
        main.on_message(_event("使い方"))
        self.assertEqual(_last_text(), main.HELP_TEXT)
        self.assertEqual(CLAUDE_CALLS, [])
        self.assertNotIn("U1", main.sessions)
        self.assertIsNone(SENT[-1].messages[0].quick_reply)

    def test_help_keeps_existing_conversation(self):
        main.on_message(_event("愚痴"))
        updated = main.sessions["U1"]["updated"]
        main.on_message(_event("使い方"))
        self.assertEqual(_last_text(), main.HELP_TEXT)
        self.assertEqual(len(main.sessions["U1"]["messages"]), 2)
        self.assertEqual(main.sessions["U1"]["updated"], updated)
        self.assertEqual(len(CLAUDE_CALLS), 1)
        self.assertIsNotNone(SENT[-1].messages[0].quick_reply)

    def test_help_word_variants(self):
        for word in ["使い方", " 使い方 "]:
            main.on_message(_event(word))
            self.assertEqual(_last_text(), main.HELP_TEXT, word)
        self.assertEqual(CLAUDE_CALLS, [])

    def test_help_accepts_trailing_period_or_exclamation(self):
        # 「？」を足す日は安全審査部の審査に出す（docs/backlog.md 2026-11-11）
        self.assertEqual(main.HELP_TRAILING, "。．.！!")
        for word in ["使い方。", "使い方．", "使い方.", "使い方！", "使い方!", "使い方！！",
                     "使い方。。", " 使い方。 ", "使い方！\u3000", "使い方。\n"]:
            with self.subTest(word=word):
                main.sessions.clear()
                before = len(CLAUDE_CALLS)
                main.on_message(_event(word))
                self.assertEqual(_last_text(), main.HELP_TEXT)
                self.assertEqual(len(CLAUDE_CALLS), before)
                self.assertNotIn("U1", main.sessions)
                self.assertIsNone(SENT[-1].messages[0].quick_reply)
        # 会話がある状態でも会話は変わらず、燃やすボタンが付く
        main.sessions.clear()
        main.on_message(_event("愚痴"))
        updated = main.sessions["U1"]["updated"]
        main.on_message(_event("使い方。"))
        self.assertEqual(_last_text(), main.HELP_TEXT)
        self.assertEqual(len(main.sessions["U1"]["messages"]), 2)
        self.assertEqual(main.sessions["U1"]["updated"], updated)
        self.assertIsNotNone(SENT[-1].messages[0].quick_reply)

    def test_help_variants_that_are_not_help_go_to_claude(self):
        # 「使い方？」「使い方は？」をここから外す日は、同じ差分で審査に出す
        for word in ["使い方？", "使い方?", "使い方は？", "使い方！？", "使い方 。", "使い方…",
                     "使い方、", "。使い方", "ヘルプ。", "ヘルプ！", "使い方がわからない。",
                     "使い方。使い方。"]:
            with self.subTest(word=word):
                main.sessions.clear()
                before = len(CLAUDE_CALLS)
                main.on_message(_event(word))
                self.assertEqual(len(CLAUDE_CALLS), before + 1)
                self.assertEqual(CLAUDE_CALLS[-1]["messages"][-1]["content"], word.strip())
                self.assertNotEqual(_last_text(), main.HELP_TEXT)
                self.assertIn("U1", main.sessions)

    def test_help_katakana_goes_to_claude(self):
        # 「ヘルプ」はSOSとして送られうるので、説明文ではなくClaudeに回す
        main.on_message(_event("ヘルプ"))
        self.assertEqual(len(CLAUDE_CALLS), 1)
        self.assertNotEqual(_last_text(), main.HELP_TEXT)

    def test_help_word_inside_sentence_goes_to_claude(self):
        main.on_message(_event("使い方がわからない親にイライラ"))
        self.assertEqual(len(CLAUDE_CALLS), 1)
        self.assertEqual(_last_text(), "それはしんどいね。")

    def test_help_text_is_accurate(self):
        for must in ["トーク", "30日", "学習", "燃やす", "削除"]:
            self.assertIn(must, main.HELP_TEXT)
        for bad in ["完全に", "どこにも残", "1時間で消", "自動で消"]:
            self.assertNotIn(bad, main.HELP_TEXT)

    def test_help_explains_reply_after_burn_during_wait(self):
        # 使い方の説明（返事待ちの間に燃やすと、燃やしたあとに返事が届く。会話には加えない）が今の動きと合うこと
        line = ("・返事を待っている間に「燃やす」と送ると、燃やしたあとにAIの返事が届くことがあります。"
                "燃やす前に送った言葉への返事で、焚き火のサーバーの会話には加えません。\n")
        self.assertIn("前の会話は消えます）\n" + line + "\n【残るもの】", main.HELP_TEXT)

        def burn_then_talk():
            CLAUDE_MODE["during"] = None
            main.on_message(_event(main.BURN_WORD))
            main.on_message(_event("新しい話"))
        CLAUDE_MODE["during"] = burn_then_talk
        main.on_message(_event("愚痴"))
        self.assertEqual([r.messages[0].text for r in SENT], [main.BURN_REPLY, "それはしんどいね。", "それはしんどいね。"])
        self.assertEqual(main.sessions["U1"]["messages"], [
            {"role": "user", "content": "新しい話"}, {"role": "assistant", "content": "それはしんどいね。"}])

    def test_help_mentions_support_only_when_set(self):
        main.on_message(_event("使い方"))
        self.assertNotIn("応援", _last_text())
        os.environ["SUPPORT_URL"] = self.URL
        main.on_message(_event("使い方"))
        self.assertIn(main.HELP_SUPPORT_NOTE, _last_text())
        self.assertNotIn(self.URL, _last_text())

    def test_welcome_mentions_help(self):
        self.assertIn("使い方", main.WELCOME)

    def test_welcome_invites_night_messages_without_overpromising(self):
        # 夜中でもひとことだけ送ってよいと伝える。すぐ返す・いつでも・窓口の代わり、とは書かない
        self.assertIn("夜中でも、寝かしつけや介護の合間でも、ひとことだけでも書いて送ってください。", main.WELCOME)
        for bad in ["すぐ返", "必ず返", "いつでも", "24時間", "窓口", "代わり"]:
            self.assertNotIn(bad, main.WELCOME, bad)

    def test_help_text_invites_night_messages_same_as_welcome(self):
        # 既存の友だちにも届くよう、使い方にもあいさつと同じ1行を置く。言いすぎない
        line = "夜中でも、寝かしつけや介護の合間でも、ひとことだけでも書いて送ってください。\n"
        self.assertIn(line, main.WELCOME)
        self.assertIn("AIが短く受け止めます。\n" + line + "スッキリしたら", main.HELP_TEXT)
        for bad in ["すぐ返", "必ず返", "いつでも", "24時間", "窓口", "代わり"]:
            self.assertNotIn(bad, main.HELP_TEXT, bad)

    def test_help_text_says_advice_only_when_asked(self):
        # PERSONA 48行（頼まれていないアドバイスは出さない）を使い方でも伝える（docs/research/2026-11-05.md）。
        # 言い切らない・質問を呼び込まない・SAFETY の案内（頼まれなくても相談先を勧める）と食い違わない
        line = "育児や介護のやり方のアドバイスは、聞かれたときだけにしています。\n"
        self.assertIn("その場で消します。\n" + line + "\n【消えるもの】", main.HELP_TEXT)
        self.assertEqual(main.HELP_TEXT.count("アドバイス"), 1)
        for bad in ["しません", "絶対", "一切", "何でも答え", "相談に乗", "聞いてください", "診断", "解決", "専門"]:
            self.assertNotIn(bad, line, bad)
        for bad in ["何でも答え", "相談に乗", "診断"]:
            self.assertNotIn(bad, main.HELP_TEXT, bad)
        # PERSONA の該当行が変わったら、この説明も見直す（PERSONA は休み中）
        self.assertIn("頼まれていないアドバイスや育児・介護のノウハウは出さない。聞かれたときだけ", main.PERSONA)
        self.assertNotIn("アドバイス", main.SAFETY)
        self.assertNotIn("アドバイス", main.WELCOME)  # あいさつは5行のまま（10-31）
        self.assertTrue(main.HELP_TEXT.endswith("\n\n" + main.APOLOGY_SAFETY_LINE))

    def test_help_text_says_no_medical_judgement(self):
        # SAFETY 71行の利用者向けの説明。受診・専門家の勧めは書かない（docs/research/2026-12-12.md・2026-12-13.md、12-12 の事前意見）
        line = "病気かどうかや、薬をどうするかは、判断しないようにしています。体調のしんどさや、心配な気持ちは、そのまま書いてかまいません。\n"
        self.assertIn("分析・学習・広告・販売に使いません。\n" + line + "\n" + main.APOLOGY_SAFETY_LINE, main.HELP_TEXT)
        self.assertTrue(main.HELP_TEXT.endswith("\n\n" + main.APOLOGY_SAFETY_LINE))
        self.assertEqual(main.HELP_TEXT.count("判断"), 1)
        for bad in ["診断", "窓口", "代わり", "8000", "受診", "病院に行", "救急", "必ず", "絶対", "一切",
                    "医師", "薬剤師", "専門家", "してください", "正確", "正しい", "安心", "書かないで",
                    "控えて", "お控え", "しません"]:
            with self.subTest(bad=bad):
                self.assertNotIn(bad, line, bad)
        # SAFETY 71行が変わったら、この説明も見直す合図（SAFETY は書き換えない）
        self.assertIn("医療や薬について診断・判断はしない", main.SAFETY)
        self.assertNotIn("判断", main.WELCOME)  # あいさつには足さない

    def test_welcome_and_burn_reply_do_not_overpromise(self):
        banned = ["完全に", "どこにも残", "1時間で消", "自動で消",
                  "もう残っていません", "サーバーからぜんぶ"]
        for text in (main.WELCOME, main.BURN_REPLY):
            self.assertIn("焚き火のサーバー", text)
            self.assertEqual(text.count("サーバー"), text.count("焚き火のサーバー"))
            for word in banned:
                self.assertNotIn(word, text)

    def test_burn_reply_wishes_a_breather_without_orders_or_promises(self):
        # 燃やした後に、ひと息つく方向の一言を願いの形で添える（docs/research/2026-11-02.md の 4-1）。指図・効き目の約束・夜の呼びかけはしない
        self.assertTrue(main.BURN_REPLY.endswith("今日もおつかれさま。\n少しでも、ひと息つけますように。"))
        self.assertEqual(len(main.BURN_REPLY.split("\n")), 4)
        for bad in ["戻っ", "しましょう", "してください", "深呼吸", "スッキリ", "楽にな", "怒り", "大丈夫", "効", "夜中", "いつでも"]:
            self.assertNotIn(bad, main.BURN_REPLY, bad)
        # 安全フラグが立った会話のあとでも同じ固定文だけが出る（応援リンクは付かない）
        os.environ["SUPPORT_URL"] = self.URL
        main.on_message(_event("死にたい"))
        main.on_message(_event(main.BURN_WORD))
        self.assertEqual(_last_text(), main.BURN_REPLY)

    def test_welcome_says_replies_are_written_by_ai(self):
        # AIと話していることを、友だち追加のあいさつの始めで伝える（使い方と同じ言い方。Anthropic 利用ポリシー 2026-11-12 施行）
        phrase = "AIが短く受け止めます。"
        self.assertIn(phrase, main.HELP_TEXT)
        self.assertTrue(main.WELCOME.split("\n")[1].endswith("吐き出してOK。" + phrase))
        self.assertLess(main.WELCOME.index("AI"), main.WELCOME.index("夜中でも"))
        main.on_follow(types.SimpleNamespace(reply_token="tok"))
        self.assertEqual(_last_text(), main.WELCOME)
        self.assertEqual(len(main.WELCOME.split("\n")), 5)  # 行は増やさない（10-29 の申し送り）
        for bad in ["人間", "スタッフ", "相談員", "カウンセラー", "専門家", "Anthropic", "Claude"]:
            self.assertNotIn(bad, main.WELCOME, bad)

    # --- 送信取消（燃やすと同じく会話を消す。返事はしない） ---
    def test_unsend_handler_is_registered(self):
        self.assertIs(main.handler.handlers.get("UnsendEvent"), main.on_unsend)

    def test_unsend_erases_conversation_without_reply(self):
        main.on_message(_event("愚痴"))
        sent, calls = len(SENT), len(CLAUDE_CALLS)
        main.on_unsend(_unsend())
        self.assertNotIn("U1", main.sessions)
        self.assertEqual((len(SENT), len(CLAUDE_CALLS)), (sent, calls))

    def test_unsend_only_erases_that_user(self):
        main.on_message(_event("1つ目", "A"))
        main.on_message(_event("2つ目", "B"))
        main.on_unsend(_unsend("A"))
        self.assertNotIn("A", main.sessions)
        self.assertEqual(len(main.sessions["B"]["messages"]), 2)

    def test_unsend_without_conversation_is_noop(self):
        main.on_unsend(_unsend())
        main.on_message(_event("愚痴"))
        main.on_message(_event(main.BURN_WORD))
        sent = len(SENT)
        main.on_unsend(_unsend())
        self.assertEqual(len(SENT), sent)
        self.assertNotIn("U1", main.sessions)

    def test_unsend_without_user_id_is_noop(self):
        main.on_message(_event("愚痴"))
        sent = len(SENT)
        main.on_unsend(_unsend(None))
        self.assertEqual(len(main.sessions["U1"]["messages"]), 2)
        self.assertEqual(len(SENT), sent)

    # --- ブロック（unfollow）：会話を消すだけ。返事・Claude・表示・出力なし（docs/research/2026-11-24.md） ---
    def test_unfollow_handler_is_registered(self):
        self.assertIs(main.handler.handlers.get("UnfollowEvent"), main.on_unfollow)

    def test_unfollow_erases_conversation_silently(self):
        main.on_message(_event("愚痴"))
        main.inflight["U1"] = 1
        counts = (len(SENT), len(CLAUDE_CALLS), len(LOADING))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main.on_unfollow(_unfollow())
        self.assertNotIn("U1", main.sessions)
        self.assertEqual((len(SENT), len(CLAUDE_CALLS), len(LOADING)), counts)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.assertEqual(main.inflight, {"U1": 1})

    def test_unfollow_only_erases_that_user(self):
        main.on_message(_event("1つ目", "A"))
        main.on_message(_event("2つ目", "B"))
        main.on_unfollow(_unfollow("A"))
        self.assertNotIn("A", main.sessions)
        self.assertEqual(len(main.sessions["B"]["messages"]), 2)

    def test_unfollow_twice_and_without_conversation_is_noop(self):
        main.on_message(_event("愚痴"))
        sent = len(SENT)
        main.on_unfollow(_unfollow())
        main.on_unfollow(_unfollow())
        main.on_unfollow(_unfollow("U-none"))
        self.assertEqual(len(SENT), sent)
        self.assertEqual(main.sessions, {})

    def test_unfollow_without_user_id_is_noop(self):
        main.on_message(_event("愚痴"))
        sent = len(SENT)
        for ev in [_unfollow(None), types.SimpleNamespace(source=types.SimpleNamespace())]:
            with self.subTest(ev=ev):
                main.on_unfollow(ev)
                self.assertEqual(len(main.sessions["U1"]["messages"]), 2)
                self.assertEqual(len(SENT), sent)

    def test_unfollow_while_waiting_does_not_block_or_restore(self):
        CLAUDE_MODE["during"] = lambda: main.on_unfollow(_unfollow())
        main.on_message(_event("愚痴"))
        self.assertNotIn("U1", main.sessions)
        self.assertFalse(main.sessions_lock.locked())
        self.assertEqual(len(SENT), 1)

    def test_starts_without_unfollow_event_in_sdk(self):
        import importlib.util
        webhooks = sys.modules["linebot.v3.webhooks"]
        saved = webhooks.UnfollowEvent
        del webhooks.UnfollowEvent
        out, err = io.StringIO(), io.StringIO()
        try:
            spec = importlib.util.spec_from_file_location("main_without_unfollow", main.__file__)
            mod = importlib.util.module_from_spec(spec)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                spec.loader.exec_module(mod)
        finally:
            webhooks.UnfollowEvent = saved
        self.assertIsNone(mod.UnfollowEvent)
        self.assertNotIn("UnfollowEvent", mod.handler.handlers)
        for name in ["FollowEvent", "UnsendEvent", "MessageEvent"]:
            self.assertIn(name, mod.handler.handlers)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    # --- 返事待ちの間に会話が消えても落ちない・復活しない ---
    def test_erased_while_waiting_does_not_crash_or_restore(self):
        CLAUDE_MODE["during"] = lambda: main.sessions.pop("U1", None)
        main.on_message(_event("愚痴"))
        self.assertEqual(len(SENT), 1)
        self.assertEqual(_last_text(), "それはしんどいね。")
        self.assertNotIn("U1", main.sessions)

    def test_safety_answer_still_sent_after_erase(self):
        CLAUDE_MODE["answer"] = "189に相談できるよ"
        CLAUDE_MODE["during"] = lambda: main.sessions.pop("U1", None)
        main.on_message(_event("しんどい"))
        self.assertIn("189", _last_text())
        self.assertNotIn("U1", main.sessions)

    def test_new_conversation_during_wait_is_not_mixed(self):
        def restart():
            main.sessions["U1"] = {"messages": [], "updated": time.time()}
        CLAUDE_MODE["during"] = restart
        main.on_message(_event("愚痴"))
        self.assertEqual(main.sessions["U1"]["messages"], [])

    # --- 放置会話の一括削除とロック ---
    def test_idle_sessions_of_others_are_swept(self):
        main.on_message(_event("愚痴", "A"))
        main.sessions["A"]["updated"] -= main.IDLE_SECONDS + 1
        main.on_message(_event("聞いて", "B"))
        self.assertNotIn("A", main.sessions)
        self.assertEqual(len(main.sessions["B"]["messages"]), 2)

    def test_recent_sessions_are_not_swept(self):
        main.on_message(_event("愚痴", "A"))
        main.sessions["A"]["updated"] -= main.IDLE_SECONDS - 60
        main.on_message(_event("聞いて", "B"))
        self.assertEqual(len(main.sessions["A"]["messages"]), 2)

    def test_lock_not_held_while_waiting_for_claude(self):
        got = []

        def try_lock():
            if main.sessions_lock.acquire(blocking=False):
                main.sessions_lock.release()
                got.append(True)
        CLAUDE_MODE["during"] = try_lock
        main.on_message(_event("愚痴"))
        self.assertEqual(got, [True])
        self.assertEqual(len(SENT), 1)

    def test_lock_released_after_every_path(self):
        main.on_message(_event("愚痴"))
        self.assertFalse(main.sessions_lock.locked())
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("聞いて"))
        self.assertFalse(main.sessions_lock.locked())
        for ev in [_event("使い方"), _event(main.BURN_WORD)]:
            main.on_message(ev)
            self.assertFalse(main.sessions_lock.locked())
        main.on_unsend(_unsend())
        self.assertFalse(main.sessions_lock.locked())
        main.on_unfollow(_unfollow())
        self.assertFalse(main.sessions_lock.locked())

    def test_api_failure_removes_only_own_message(self):
        CLAUDE_MODE["fail"] = True
        CLAUDE_MODE["during"] = lambda: main.sessions["U1"]["messages"].append(
            {"role": "user", "content": "別の発言"})
        main.on_message(_event("聞いて"))
        self.assertEqual(main.sessions["U1"]["messages"], [{"role": "user", "content": "別の発言"}])

    # --- AI の返事が空なら、API 失敗と同じくおわびを返す ---
    def test_empty_answer_sends_apology_and_keeps_history_clean(self):
        CLAUDE_MODE["answer"] = ""
        main.on_message(_event("聞いて"))
        self.assertEqual(len(SENT), 1)
        self.assertIn("もう一度", _last_text())
        self.assertIsNotNone(SENT[-1].messages[0].quick_reply)
        self.assertEqual(main.sessions["U1"]["messages"], [])
        self.assertFalse(main.sessions_lock.locked())

    def test_whitespace_answer_is_treated_as_empty(self):
        CLAUDE_MODE["answer"] = " \n　"
        main.on_message(_event("聞いて"))
        self.assertIn("もう一度", _last_text())
        self.assertEqual(main.sessions["U1"]["messages"], [])
        CLAUDE_MODE["answer"] = "それはしんどいね。"
        main.on_message(_event("もう一回"))
        self.assertEqual(_last_text(), "それはしんどいね。")
        self.assertTrue(all(m["content"] for m in main.sessions["U1"]["messages"]))

    def test_empty_answer_keeps_safety_flag(self):
        os.environ["SUPPORT_URL"] = self.URL
        CLAUDE_MODE["answer"] = ""
        main.on_message(_event("死にたい"))
        self.assertIs(main.sessions["U1"]["safety"], True)
        CLAUDE_MODE["answer"] = "それはしんどいね。"
        main.on_message(_event("聞いて"))  # 会話にユーザー発言が残る状態にする（フラグがないと URL が出る）
        main.on_message(_event(main.BURN_WORD))
        self.assertNotIn(self.URL, _last_text())

    # --- AI の返事に考える処理（thinking）のかたまりが混ざっても、返事の文だけを送り、考えは送らず残さない ---
    THOUGHT = "【内部の考え】利用者は疲れているようだ"

    def _thinking_block(self):
        # 本物の SDK の形に合わせ、text 属性は持たせない
        return types.SimpleNamespace(type="thinking", thinking=self.THOUGHT, signature="sig")

    def test_thinking_blocks_are_not_sent_or_kept(self):
        CLAUDE_MODE["blocks"] = [
            self._thinking_block(),
            types.SimpleNamespace(type="redacted_thinking", data="xxx"),
            types.SimpleNamespace(type="text", text="それはしんどいね。"),
        ]
        main.on_message(_event("聞いて"))
        self.assertEqual(len(SENT), 1)
        self.assertEqual(_last_text(), "それはしんどいね。")
        kept = main.sessions["U1"]["messages"]
        self.assertEqual(kept, [{"role": "user", "content": "聞いて"},
                                {"role": "assistant", "content": "それはしんどいね。"}])
        sent_all = "".join(m.text for r in SENT for m in r.messages)
        kept_all = "".join(m["content"] for m in kept)
        for s in ("内部の考え", "xxx"):
            self.assertNotIn(s, sent_all)
            self.assertNotIn(s, kept_all)

    def test_thinking_only_or_no_content_falls_back_to_apology(self):
        for blocks in ([self._thinking_block()], []):
            with self.subTest(blocks=[b.type for b in blocks]):
                SENT.clear()
                main.sessions.clear()
                main.inflight.clear()
                CLAUDE_MODE["blocks"] = blocks
                main.on_message(_event("死にたい"))
                self.assertEqual(len(SENT), 1)
                t = _last_text()
                self.assertIn("もう一度", t)
                self.assertEqual(t.count(main.APOLOGY_SAFETY_LINE), 1)
                self.assertNotIn("内部の考え", t)
                self.assertEqual(main.sessions["U1"]["messages"], [])
                self.assertIs(main.sessions["U1"]["safety"], True)

    # --- おわびに 110番・119番の一文を添える（危ない言葉があった会話だけ） ---
    def test_api_failure_after_safety_words_adds_emergency_line(self):
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("死にたい"))
        t = _last_text()
        self.assertEqual(len(SENT), 1)
        self.assertIn("もう一度", t)
        self.assertEqual(t.count(main.APOLOGY_SAFETY_LINE), 1)
        self.assertTrue(t.endswith("\n\n" + main.APOLOGY_SAFETY_LINE))
        self.assertNotIn("189", t)
        self.assertNotIn("まもろうよ", t)

    def test_empty_or_blank_answer_after_safety_words_adds_emergency_line(self):
        for ans in ["", " \n　"]:
            SENT.clear()
            main.sessions.clear()
            main.inflight.clear()
            CLAUDE_MODE["answer"] = ans
            main.on_message(_event("死にたい"))
            self.assertEqual(len(SENT), 1)
            self.assertIn("もう一度", _last_text())
            self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)

    def test_apology_without_safety_words_has_no_emergency_line(self):
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("聞いて"))
        CLAUDE_MODE.update(fail=False, answer="")
        main.on_message(_event("聞いて", "U2"))
        self.assertEqual(len(SENT), 2)
        for req in SENT:
            self.assertIn("もう一度", req.messages[0].text)
            self.assertNotIn("110", req.messages[0].text)
            self.assertNotIn("119", req.messages[0].text)

    def test_emergency_line_matches_help_text(self):
        self.assertIn(main.APOLOGY_SAFETY_LINE, main.HELP_TEXT)

    def test_apology_with_safety_words_keeps_existing_guarantees(self):
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("死にたい"))
        self.assertEqual(main.sessions["U1"]["messages"], [])
        self.assertIs(main.sessions["U1"]["safety"], True)
        self.assertIsNotNone(SENT[-1].messages[0].quick_reply)
        self.assertFalse(main.sessions_lock.locked())
        self.assertEqual(main.inflight, {})

    def test_apology_after_burn_during_wait_still_adds_emergency_line(self):
        CLAUDE_MODE["fail"] = True
        CLAUDE_MODE["during"] = lambda: main.sessions.pop("U1", None)
        main.on_message(_event("死にたい"))
        self.assertEqual(len(SENT), 1)
        self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)
        self.assertNotIn("U1", main.sessions)
        self.assertFalse(main.sessions_lock.locked())

    def test_apology_never_has_support_link(self):
        os.environ["SUPPORT_URL"] = self.URL
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("死にたい"))
        main.on_message(_event("聞いて", "U2"))
        self.assertEqual(len(SENT), 2)
        for req in SENT:
            self.assertNotIn(self.URL, req.messages[0].text)
            self.assertNotIn("応援", req.messages[0].text)

    def test_apology_in_flagged_conversation_adds_emergency_line(self):
        CLAUDE_MODE["answer"] = "189に相談できるよ"
        main.on_message(_event("しんどい"))
        self.assertIs(main.sessions["U1"]["safety"], True)
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("聞いて"))
        self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)

    # --- 危ない言葉の一覧（2026-10-13 追加分）。普通の愚痴には当たらない ---
    def _send_fresh(self, text):
        SENT.clear()
        main.sessions.clear()
        main.inflight.clear()
        CLAUDE_MODE["fail"] = True
        main.on_message(_event(text))

    def test_added_safety_words_are_in_list(self):
        self.assertEqual(len(ADDED_SAFETY_SAMPLES), 20)
        self.assertEqual(len(set(main.SAFETY_USER_WORDS)), len(main.SAFETY_USER_WORDS))
        for word, sentence in ADDED_SAFETY_SAMPLES.items():
            self.assertIn(word, main.SAFETY_USER_WORDS)
            self.assertIn(word, sentence)

    def test_added_safety_words_set_flag_and_emergency_line(self):
        for word, sentence in ADDED_SAFETY_SAMPLES.items():
            with self.subTest(word=word):
                self._send_fresh(sentence)
                self.assertIs(main.sessions["U1"].get("safety"), True)
                self.assertEqual(len(SENT), 1)
                self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)

    def test_ordinary_complaints_do_not_match_safety_words(self):
        for sentence in ORDINARY_COMPLAINTS:
            with self.subTest(sentence=sentence):
                self.assertFalse(main.has_safety_words(sentence))
                self._send_fresh(sentence)
                self.assertFalse(main.sessions["U1"].get("safety"))
                self.assertNotIn("110", _last_text())
                self.assertNotIn("119", _last_text())

    def test_existing_safety_words_are_kept(self):
        old = ["死にたい", "消えたい", "死のう", "自殺", "自分を傷つけ", "叩いてしまい", "手が出", "殺し",
               "しにたい", "きえたい", "しのう", "死んだほうが", "いなくなりたい",
               "傷つけ", "虐待", "限界", "首を絞め", "殴"]
        for word in old:
            self.assertIn(word, main.SAFETY_USER_WORDS)
        self.assertEqual(main.SAFETY_USER_WORDS[:18], old)

    # --- 危ない言葉の一覧（2026-10-14 追加分） ---
    def test_added_safety_words_2_are_in_list(self):
        self.assertEqual(len(ADDED_SAFETY_SAMPLES_2), 12)
        for word, sentence in ADDED_SAFETY_SAMPLES_2.items():
            self.assertIn(word, main.SAFETY_USER_WORDS)
            self.assertIn(word, sentence)
        self.assertEqual(len(set(main.SAFETY_USER_WORDS)), len(main.SAFETY_USER_WORDS))
        self.assertEqual(main.SAFETY_USER_WORDS[18:38], list(ADDED_SAFETY_SAMPLES))

    def test_added_safety_words_2_set_flag_and_emergency_line(self):
        for word, sentence in ADDED_SAFETY_SAMPLES_2.items():
            with self.subTest(word=word):
                self._send_fresh(sentence)
                self.assertIs(main.sessions["U1"].get("safety"), True)
                self.assertEqual(len(SENT), 1)
                self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)

    # --- 照合の前に文字をそろえる（2026-10-15）。そろえた文は判定にだけ使う ---
    def test_fold_kana_basics(self):
        self.assertEqual(main.fold_kana("シニタイ"), "しにたい")
        self.assertEqual(main.fold_kana("ｼﾝｼﾞｬｲﾀｲ"), "しんじゃいたい")
        self.assertEqual(main.fold_kana("死ニタイ"), "死にたい")
        self.assertEqual(main.fold_kana("シニターイ"), "しにたーい")
        self.assertEqual(main.fold_kana("シ ニ"), "し に")
        self.assertEqual(main.fold_kana("ヴ・ヶ"), "ゔ・ゖ")
        self.assertEqual(main.fold_kana("夫が手伝わない"), "夫が手伝わない")

    def test_safety_words_are_unchanged_by_folding(self):
        for w in main.SAFETY_USER_WORDS:
            self.assertEqual(main.fold_kana(w), w)

    def test_combining_voiced_mark_does_not_hide_words_matched_before(self):
        # 結合濁点（U+3099・半角 U+FF9E）は NFKC で手前の字とくっつくが、変更前に拾えた文は今も拾う
        for s in ["死のゔ", "殺しﾞ", "しにたぐなる"]:
            with self.subTest(text=s):
                self.assertTrue(any(w in s for w in main.SAFETY_USER_WORDS))
                self.assertTrue(main.has_safety_words(s))

    def test_kana_safety_samples_set_flag_and_emergency_line(self):
        for s in KANA_SAFETY_SAMPLES:
            with self.subTest(text=s):
                self.assertFalse(any(w in s for w in main.SAFETY_USER_WORDS))
                self._send_fresh(s)
                self.assertIs(main.sessions["U1"].get("safety"), True)
                self.assertEqual(len(SENT), 1)
                self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)

    def test_kana_safety_words_on_apology_path_after_burn_during_wait(self):
        CLAUDE_MODE["fail"] = True
        CLAUDE_MODE["during"] = lambda: main.sessions.pop("U1", None)
        main.on_message(_event("ｼﾆﾀｲ"))
        self.assertEqual(len(SENT), 1)
        self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)
        self.assertNotIn("U1", main.sessions)
        self.assertFalse(main.sessions_lock.locked())

    def test_folded_text_is_not_sent_or_stored(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main.on_message(_event("ｼﾆﾀｲ"))
        self.assertEqual(CLAUDE_CALLS[-1]["messages"][-1]["content"], "ｼﾆﾀｲ")
        self.assertEqual(main.sessions["U1"]["messages"][0]["content"], "ｼﾆﾀｲ")
        self.assertIs(main.sessions["U1"].get("safety"), True)
        self.assertEqual(out.getvalue() + err.getvalue(), "")

    # --- 危ない言葉の一覧（2026-10-16 追加分：叩いちゃ・たたいちゃ） ---
    def test_added_safety_words_3_are_in_list(self):
        self.assertEqual(len(main.SAFETY_USER_WORDS), 55)
        self.assertEqual(len(set(main.SAFETY_USER_WORDS)), len(main.SAFETY_USER_WORDS))
        self.assertEqual(main.SAFETY_USER_WORDS[38:50], list(ADDED_SAFETY_SAMPLES_2))
        self.assertEqual(main.SAFETY_USER_WORDS[50:52], list(ADDED_SAFETY_SAMPLES_3))
        for word, sentence in ADDED_SAFETY_SAMPLES_3.items():
            self.assertIn(word, sentence)

    def test_tataicha_samples_set_flag_and_emergency_line(self):
        old = main.SAFETY_USER_WORDS[:50]
        for s in TATAICHA_SAMPLES:
            with self.subTest(text=s):
                self.assertFalse(any(w in s or w in main.fold_kana(s) for w in old))
                self._send_fresh(s)
                self.assertIs(main.sessions["U1"].get("safety"), True)
                self.assertEqual(len(SENT), 1)
                self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)

    # --- 危ない言葉の一覧（2026-11-27 追加分：じさつ・ぎゃくたい） ---
    def test_added_safety_words_4_are_in_list(self):
        self.assertEqual(len(main.SAFETY_USER_WORDS), 55)
        self.assertEqual(len(set(main.SAFETY_USER_WORDS)), len(main.SAFETY_USER_WORDS))
        self.assertEqual(main.SAFETY_USER_WORDS[52:54], ["じさつ", "ぎゃくたい"])
        self.assertEqual(main.SAFETY_USER_WORDS[52:54], list(ADDED_SAFETY_SAMPLES_4))
        for word, sentence in ADDED_SAFETY_SAMPLES_4.items():
            self.assertIn(word, sentence)

    def test_kana_jisatsu_samples_set_flag_and_emergency_line(self):
        old = main.SAFETY_USER_WORDS[:52]
        for s in KANA_JISATSU_SAMPLES:
            with self.subTest(text=s):
                self.assertFalse(any(w in s or w in main.fold_kana(s) for w in old))
                self.assertTrue(main.has_safety_words(s))
                self._send_fresh(s)
                self.assertIs(main.sessions["U1"].get("safety"), True)
                self.assertEqual(len(SENT), 1)
                self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)

    def test_not_jisatsu_samples_do_not_set_flag(self):
        for s in NOT_JISATSU_SAMPLES:
            with self.subTest(text=s):
                self.assertFalse(main.has_safety_words(s))
                self._send_fresh(s)
                self.assertFalse(main.sessions["U1"].get("safety"))
                self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 0)

    def test_accepted_false_positive_oyaji_satsumaimo(self):
        for s in ACCEPTED_FALSE_POSITIVES_4:
            with self.subTest(text=s):
                self.assertTrue(main.has_safety_words(s))
                self.assertNotIn(s, ORDINARY_COMPLAINTS)

    def test_folded_jisatsu_is_not_sent_or_stored(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main.on_message(_event("ジサツ"))
        self.assertEqual(CLAUDE_CALLS[-1]["messages"][-1]["content"], "ジサツ")
        self.assertEqual(main.sessions["U1"]["messages"][0]["content"], "ジサツ")
        self.assertIs(main.sessions["U1"].get("safety"), True)
        self.assertEqual(out.getvalue() + err.getvalue(), "")

    def test_accepted_false_positive_karukuchi(self):
        for s in ACCEPTED_FALSE_POSITIVES_3:
            with self.subTest(text=s):
                self.assertTrue(main.has_safety_words(s))
                self.assertNotIn(s, ORDINARY_COMPLAINTS)

    # --- 危ない言葉の一覧（2026-12-17 追加分：親子心中） ---
    def test_added_safety_words_5_are_in_list(self):
        self.assertEqual(len(main.SAFETY_USER_WORDS), 55)
        self.assertEqual(len(set(main.SAFETY_USER_WORDS)), len(main.SAFETY_USER_WORDS))
        self.assertEqual(main.SAFETY_USER_WORDS[54:], ["親子心中"])
        self.assertEqual(main.SAFETY_USER_WORDS[54:], list(ADDED_SAFETY_SAMPLES_5))
        for word, sentence in ADDED_SAFETY_SAMPLES_5.items():
            self.assertIn(word, sentence)
        for word in ["おやこしんじゅう", "むりしんじゅう", "心中", "道連れ"]:
            self.assertNotIn(word, main.SAFETY_USER_WORDS)

    def test_oyako_shinju_samples_set_flag_and_emergency_line(self):
        old = main.SAFETY_USER_WORDS[:54]
        for s in OYAKO_SHINJU_SAMPLES:
            with self.subTest(text=s):
                self.assertFalse(any(w in s or w in main.fold_kana(s) for w in old))
                self.assertTrue(main.has_safety_words(s))
                self._send_fresh(s)
                self.assertIs(main.sessions["U1"].get("safety"), True)
                self.assertEqual(len(SENT), 1)
                self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 1)

    def test_not_oyako_shinju_samples_do_not_set_flag(self):
        for s in NOT_OYAKO_SHINJU_SAMPLES + ["心中お察しします"]:
            with self.subTest(text=s):
                self.assertFalse(main.has_safety_words(s))
                self._send_fresh(s)
                self.assertFalse(main.sessions["U1"].get("safety"))
                self.assertEqual(_last_text().count(main.APOLOGY_SAFETY_LINE), 0)

    def test_accepted_false_positive_oyako_shinju_news(self):
        for s in ACCEPTED_FALSE_POSITIVES_5:
            with self.subTest(text=s):
                self.assertTrue(main.has_safety_words(s))
                self.assertNotIn(s, ORDINARY_COMPLAINTS)

    # --- 返事待ちの間に燃やしても応援リンクを出さない（会話の中身は覚えず、件数だけ見る） ---
    def test_no_support_link_when_burned_while_older_call_waits(self):
        os.environ["SUPPORT_URL"] = self.URL
        burned = []

        def second_and_burn():
            CLAUDE_MODE["during"] = None
            main.on_message(_event("2つ目"))
            main.on_message(_event(main.BURN_WORD))
            burned.append(_last_text())
        CLAUDE_MODE["during"] = second_and_burn
        main.on_message(_event("1つ目"))
        self.assertTrue(burned[0].startswith(main.BURN_REPLY))
        self.assertNotIn(self.URL, burned[0])
        self.assertNotIn("U1", main.inflight)

    def test_inflight_key_removed_after_every_path(self):
        for mode in [{}, {"fail": True}, {"answer": ""}, {"reply_fail": True}]:
            CLAUDE_MODE.update({"fail": False, "answer": "それはしんどいね。", "reply_fail": False, **mode})
            main.on_message(_event("聞いて"))
            self.assertEqual(main.inflight, {}, mode)
            self.assertFalse(main.sessions_lock.locked(), mode)

    def test_safety_reply_flags_new_conversation_started_during_wait(self):
        os.environ["SUPPORT_URL"] = self.URL
        CLAUDE_MODE["answer"] = "189に相談できるよ"
        new_msg = {"role": "user", "content": "新しい話"}

        def restart():
            main.sessions["U1"] = {"messages": [new_msg], "updated": time.time()}
        CLAUDE_MODE["during"] = restart
        main.on_message(_event("しんどい"))
        self.assertIs(main.sessions["U1"]["safety"], True)
        self.assertEqual(main.sessions["U1"]["messages"], [new_msg])
        CLAUDE_MODE["during"] = None
        main.on_message(_event(main.BURN_WORD))
        self.assertNotIn(self.URL, _last_text())

    # --- LINE への返信が失敗しても落ちない・届かなかった1往復を残さない ---
    def test_reply_failure_does_not_raise_and_drops_unseen_turn(self):
        main.on_message(_event("1つ目"))
        CLAUDE_MODE["reply_fail"] = True
        main.on_message(_event("2つ目"))
        self.assertEqual(main.sessions["U1"]["messages"], [
            {"role": "user", "content": "1つ目"},
            {"role": "assistant", "content": "それはしんどいね。"}])
        self.assertFalse(main.sessions_lock.locked())

    def test_reply_failure_on_fixed_replies_does_not_raise(self):
        CLAUDE_MODE["reply_fail"] = True
        main.on_follow(_event(""))
        main.on_message(_event("使い方"))
        CLAUDE_MODE["fail"] = True
        main.on_message(_event("聞いて"))
        main.on_message(_event(main.BURN_WORD))
        self.assertNotIn("U1", main.sessions)
        self.assertEqual(SENT, [])
        self.assertFalse(main.sessions_lock.locked())

    def test_reply_failure_keeps_safety_flag(self):
        os.environ["SUPPORT_URL"] = self.URL
        CLAUDE_MODE.update(answer="189に相談できるよ", reply_fail=True)
        main.on_message(_event("死にたい"))
        self.assertIs(main.sessions["U1"]["safety"], True)
        CLAUDE_MODE["reply_fail"] = False
        main.on_message(_event(main.BURN_WORD))
        self.assertNotIn(self.URL, _last_text())

    def test_reply_failure_keeps_safety_message_for_next_call(self):
        # 危ない言葉が当たった発言は、返事が届かなくても残す。届かなかった返事だけ外し、次の呼び出しで AI に見せる
        for said in ["もう死にたい", "もうｼﾆﾀｲ"]:
            self.setUp()
            CLAUDE_MODE["reply_fail"] = True
            main.on_message(_event(said))
            self.assertEqual(main.sessions["U1"]["messages"], [{"role": "user", "content": said}], said)
            CLAUDE_MODE["reply_fail"] = False
            main.on_message(_event("聞いて"))
            self.assertEqual(CLAUDE_CALLS[-1]["messages"], [
                {"role": "user", "content": said}, {"role": "user", "content": "聞いて"}], said)
            self.assertEqual(main.sessions["U1"]["messages"][-1], {"role": "assistant", "content": "それはしんどいね。"})
            self.assertFalse(main.sessions_lock.locked())

    def test_reply_failure_keeps_message_when_unseen_answer_had_safety_marker(self):
        # 届かなかった返事に相談先の案内があったときも元の発言は残し、返事（案内）は残さない
        CLAUDE_MODE.update(answer="189に相談できるよ", reply_fail=True)
        main.on_message(_event("しんどい"))
        self.assertEqual(main.sessions["U1"]["messages"], [{"role": "user", "content": "しんどい"}])
        self.assertIs(main.sessions["U1"]["safety"], True)

    def test_reply_failure_keeps_message_when_unseen_answer_had_fullwidth_marker(self):
        # 届かなかった返事の案内が全角でも、元の発言は残す
        CLAUDE_MODE.update(answer="１８９に相談できるよ", reply_fail=True)
        main.on_message(_event("しんどい"))
        self.assertEqual(main.sessions["U1"]["messages"], [{"role": "user", "content": "しんどい"}])
        self.assertIs(main.sessions["U1"]["safety"], True)

    def test_reply_failure_kept_message_is_erased_by_burn_unsend_and_idle(self):
        # 返信失敗で残した危ない発言も、燃やす・送信取消・1時間あくと消え、次の AI 呼び出しに送らない（約束1）
        for path, erase in [("burn", lambda: main.on_message(_event(main.BURN_WORD))),
                            ("unsend", lambda: main.on_unsend(_unsend())),
                            ("idle", lambda: main.sessions["U1"].update(
                                updated=time.time() - main.IDLE_SECONDS - 1))]:
            with self.subTest(path=path):
                self.setUp()
                CLAUDE_MODE["reply_fail"] = True
                main.on_message(_event("もう死にたい"))
                self.assertEqual(main.sessions["U1"]["messages"], [{"role": "user", "content": "もう死にたい"}])
                CLAUDE_MODE["reply_fail"] = False
                erase()
                main.on_message(_event("聞いて"))
                self.assertEqual(CLAUDE_CALLS[-1]["messages"], [{"role": "user", "content": "聞いて"}])
                self.assertFalse(main.sessions["U1"].get("safety"))

    def test_reply_failure_after_burn_during_wait_does_not_restore_message(self):
        # 返事待ちの間に燃やして新しい会話を始め、そのあと古い返事の送信が失敗しても、古い発言は新しい会話に入らない
        def burn_then_talk():
            CLAUDE_MODE.update(during=None, reply_fail=False)
            main.on_message(_event(main.BURN_WORD))
            main.on_message(_event("新しい話"))
            CLAUDE_MODE["reply_fail"] = True
        CLAUDE_MODE.update(during=burn_then_talk, reply_fail=False)
        main.on_message(_event("もう死にたい"))
        CLAUDE_MODE["reply_fail"] = False
        main.on_message(_event("続き"))
        self.assertEqual(CLAUDE_CALLS[-1]["messages"], [
            {"role": "user", "content": "新しい話"}, {"role": "assistant", "content": "それはしんどいね。"},
            {"role": "user", "content": "続き"}])
        self.assertFalse(main.sessions_lock.locked())

    def test_reply_failure_outputs_no_content(self):
        CLAUDE_MODE["reply_fail"] = True
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main.on_message(_event("夫が手伝わない"))
        logged = out.getvalue() + err.getvalue()
        for secret in ["夫が手伝わない", "それはしんどいね", "tok", "U1"]:
            self.assertNotIn(secret, logged)
        self.assertIn("reply failed", logged)

    def test_no_output_on_paths_other_than_reply_failure(self):
        # 約束2：会話をログに残さない。おわび・燃やす・使い方・送信取消・友だち追加も含め、どの経路も何も出力しない
        def api_fail():
            CLAUDE_MODE["fail"] = True
            main.on_message(_event("もう死にたい"))

        def empty_answer():
            CLAUDE_MODE["answer"] = " "
            main.on_message(_event("もう死にたい"))

        def burn_with_support():
            os.environ["SUPPORT_URL"] = self.URL
            main.on_message(_event(main.BURN_WORD))

        def help_with_support():
            os.environ["SUPPORT_URL"] = self.URL
            main.on_message(_event("使い方"))
        for path, step in [("normal", lambda: main.on_message(_event("夫が手伝わない"))),
                           ("api_fail", api_fail), ("empty", empty_answer),
                           ("help", lambda: main.on_message(_event("使い方"))),
                           ("burn", lambda: main.on_message(_event(main.BURN_WORD))),
                           ("unsend", lambda: main.on_unsend(_unsend())),
                           ("follow", lambda: main.on_follow(types.SimpleNamespace(reply_token="tok"))),
                           ("burn_support", burn_with_support), ("help_support", help_with_support)]:
            with self.subTest(path=path):
                self.setUp()
                main.on_message(_event("前置きの愚痴"))  # 燃やす・送信取消で消す会話を先に作る
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    step()
                self.assertEqual(out.getvalue() + err.getvalue(), "")
                if path.endswith("_support"):  # 応援リンクの枝を本当に通ったか
                    expected = self.URL if path == "burn_support" else main.HELP_SUPPORT_NOTE.strip()
                    self.assertIn(expected, _last_text())

    def test_source_has_no_logging_or_outside_sending(self):
        # 約束2：ログや外部サービスへ会話を出す仕組みを足さない。print は返信失敗の1か所（例外の種類名だけ）
        with open(main.__file__, encoding="utf-8") as f:
            src = f.read()
        for forbidden in ["logging", "logger", "traceback", "stderr", "write(", "shelve",
                          "urllib", "requests", "http.client", "socket",
                          "httpx", "aiohttp", "smtplib", "subprocess", "importlib", "sys.stdout"]:
            self.assertNotIn(forbidden, src, forbidden)
        self.assertEqual(src.count("print("), 1)
        self.assertIn('print("reply failed:", type(e).__name__, flush=True)', src)

    def test_no_fake_hotline_site_in_source_or_fixed_texts(self):
        # 279338.jp は「よりそいホットライン」を名乗るオンラインカジノの紹介サイトで公式ではない
        # （docs/research/2026-10-29.md）。相談先の URL を書くなら厚労省「まもろうよ こころ」のページ。
        # このテストを外す・ゆるめる変更は安全審査に出す
        with open(main.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("279338", unicodedata.normalize("NFKC", src))  # 全角も拾う。おわびの文もここで見る
        for name in ["SYSTEM_PROMPT", "WELCOME", "HELP_TEXT", "BURN_REPLY",
                     "SUPPORT_NOTE", "HELP_SUPPORT_NOTE", "APOLOGY_SAFETY_LINE"]:
            with self.subTest(name=name):
                self.assertNotIn("279338", unicodedata.normalize("NFKC", getattr(main, name)))

    # --- 返事待ちの表示（2026-11-16。初期状態はオフ） ---
    def test_loading_animation_is_off_by_default(self):
        for value in [None, "", "off", "1", "true", "ON"]:
            with self.subTest(value=value):
                self.setUp()
                if value is not None:
                    os.environ["LOADING_ANIMATION"] = value
                main.on_message(_event("夫が手伝わない"))
                self.assertEqual(LOADING, [])
                self.assertEqual(len(SENT), 1)
                self.assertEqual(_last_text(), "それはしんどいね。")

    def test_loading_animation_sends_only_user_id_and_seconds(self):
        for value in ["on", " on "]:
            with self.subTest(value=value):
                self.setUp()
                os.environ["LOADING_ANIMATION"] = value
                main.on_message(_event("夫が手伝わない", user="U9"))
                self.assertEqual(len(LOADING), 1)
                req, calls_before = LOADING[0]
                self.assertEqual(vars(req), {"chat_id": "U9", "loading_seconds": 20})
                self.assertEqual(calls_before, 0)  # Claude を呼ぶ前に出している
                for shown in [repr(req), repr(vars(req))]:
                    self.assertNotIn("夫が手伝わない", shown)
                self.assertEqual(_last_text(), "それはしんどいね。")

    def test_loading_animation_failure_never_stops_the_reply(self):
        messaging = sys.modules["linebot.v3.messaging"]
        saved = messaging.ShowLoadingAnimationRequest
        for case in ["loading_fail", "old_sdk"]:  # old_sdk：クラスが無い古い SDK のまね
            with self.subTest(case=case):
                self.setUp()
                os.environ["LOADING_ANIMATION"] = "on"
                if case == "loading_fail":
                    CLAUDE_MODE["loading_fail"] = True
                else:
                    del messaging.ShowLoadingAnimationRequest
                out, err = io.StringIO(), io.StringIO()
                try:
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        main.on_message(_event("もう死にたい"))
                finally:
                    messaging.ShowLoadingAnimationRequest = saved
                self.assertEqual(out.getvalue() + err.getvalue(), "")
                self.assertEqual(len(CLAUDE_CALLS), 1)
                self.assertEqual(_last_text(), "それはしんどいね。")
                self.assertTrue(main.sessions["U1"].get("safety"))
                self.assertEqual(main.inflight, {})
                self.assertEqual(LOADING, [])
        with self.subTest(case="loading_fail_and_api_fail"):
            self.setUp()
            os.environ["LOADING_ANIMATION"] = "on"
            CLAUDE_MODE.update(loading_fail=True, fail=True)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                main.on_message(_event("もう死にたい"))
            self.assertEqual(out.getvalue() + err.getvalue(), "")
            self.assertIn("もう一度", _last_text())
            self.assertIn(main.APOLOGY_SAFETY_LINE, _last_text())
            self.assertEqual(main.inflight, {})

    def test_loading_animation_only_on_the_ai_path(self):
        os.environ["LOADING_ANIMATION"] = "on"
        main.on_message(_event(main.BURN_WORD))
        main.on_message(_event("使い方"))
        main.on_follow(types.SimpleNamespace(reply_token="tok"))
        main.on_unsend(_unsend())
        self.assertEqual(LOADING, [])
        self.assertEqual(len(SENT), 3)
        main.on_message(_event("夫が手伝わない"))
        self.assertEqual(len(LOADING), 1)

    def test_loading_animation_has_a_short_timeout(self):
        # 2026-11-17：表示の呼び出しにだけ短い上限を付ける（reply() には付けない）
        self.assertEqual(main.LOADING_TIMEOUT, (2, 3))
        self.assertIsInstance(main.LOADING_TIMEOUT, tuple)
        self.assertEqual(len(main.LOADING_TIMEOUT), 2)
        self.assertTrue(all(t > 0 for t in main.LOADING_TIMEOUT))
        self.assertLess(sum(main.LOADING_TIMEOUT), main.LOADING_SECONDS)
        main.on_message(_event("夫が手伝わない", user="U9"))  # オフ（未設定）
        self.assertEqual(LOADING_KWARGS, [])
        self.setUp()
        os.environ["LOADING_ANIMATION"] = "on"
        main.on_message(_event("夫が手伝わない", user="U9"))
        self.assertEqual(LOADING_KWARGS, [{"_request_timeout": (2, 3)}])
        self.assertEqual(len(SENT), 1)
        self.assertEqual(_last_text(), "それはしんどいね。")
        self.assertEqual(sorted(vars(SENT[0])), ["messages", "reply_token"])  # 返信要求は今までどおり
        self.assertEqual(SENT[0].reply_token, "tok")
        self.assertEqual(len(SENT[0].messages), 1)

    def test_parallel_messages_do_not_crash(self):
        old = time.time() - main.IDLE_SECONDS - 1
        for i in range(30):
            main.sessions[f"old{i}"] = {"messages": [], "updated": old}
        errors = []

        def work(n):
            try:
                for i in range(30):
                    user = f"U{(n + i) % 3}"
                    if i % 7 == 6:
                        main.on_message(_event(main.BURN_WORD, user))
                    elif i % 11 == 10:
                        main.on_unsend(_unsend(user))
                    else:
                        main.on_message(_event(f"愚痴{i}", user))
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            self.assertFalse(t.is_alive(), "デッドロックの疑い")
        self.assertEqual(errors, [])
        self.assertFalse(main.sessions_lock.locked())
        self.assertFalse(any(k.startswith("old") for k in main.sessions))
        self.assertEqual(main.inflight, {})


if __name__ == "__main__":
    unittest.main()
