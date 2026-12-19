"""
育児・介護の愚痴を受け止めて「燃やす」LINEボット「焚き火」

- 会話はサーバーのメモリにだけ一時保存し、ファイルやDBには残さない
- 「燃やす」で会話をその場で消去する
- 返信はすべて Reply API なので、LINEの無料プランでも通数制限にかからない
- LOADING_ANIMATION=on のときだけ、返事待ちの表示（ローディング）を出す（利用者のIDと秒数だけを送る。通数に数えるかは公式に記載なし）
"""
import os
import threading
import time
import unicodedata

import anthropic
from flask import Flask, abort, request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessageAction,
    MessagingApi,
    QuickReply,
    QuickReplyItem,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import FollowEvent, MessageEvent, TextMessageContent, UnsendEvent
try:  # 本番の SDK の版に無くても起動を落とさない（docs/research/2026-11-24.md）
    from linebot.v3.webhooks import UnfollowEvent
except ImportError:
    UnfollowEvent = None

LINE_CHANNEL_SECRET = os.environ["LINE_CHANNEL_SECRET"]
LINE_CHANNEL_ACCESS_TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-4-5-20251001")

BURN_WORD = "燃やす"
BURN_TRAILING = "。．.！!"  # 「燃やす」の文末にあっても燃やす記号。？・絵文字・ひらがなは入れない（docs/research/2026-11-06.md）
MAX_TURNS = 20             # 1人あたり保持する発言数の上限
IDLE_SECONDS = 60 * 60     # 1時間話さなければ、次に話しかけたとき新しい会話にする（前の会話は消える）
LOADING_SECONDS = 20       # 返事待ちの表示の秒数。5〜60の5の倍数。省略時と同じ20秒。本番の待ち時間を見た数字ではない（docs/research/2026-11-16.md）
LOADING_TIMEOUT = (2, 3)   # 返事待ちの表示の呼び出しを待つ上限（接続2秒・読み取り3秒）。表示は返事に要らないので短く。本番の待ち時間を見た数字ではない。reply() には付けない（docs/research/2026-11-17.md）

# --- PERSONA START: 会社の自動運営で改善してよい範囲 ---
PERSONA = """あなたはLINEの「焚き火」です。育児や介護をしている人が、誰にも言えない疲れやイライラを吐き出す場所です。
相手は、子どもや親・家族の世話をしている人です。
育児と介護が重なっている人や、何人もの家族を同時に世話している人もいます。いくつもの世話の話が出てきたら、どれか一つだけの話だと決めつけず、重なったしんどさとして受け止めます。

ふるまい:
- まず気持ちを受け止める。「それはしんどいね」「そりゃ限界になるよ」のように短く共感する。
- 説教しない。正論で諭さない。「親なんだから」「家族なんだから」は絶対に言わない。
- 子どもや親、パートナーにイライラする気持ちを否定しない。イライラするのは、それだけ向き合っている証拠として扱う。
- ただし、一緒になって家族を罵ったり、悪口をエスカレートさせたりはしない。相手への攻撃ではなく、本人の疲れに寄り添う。
- 自分を責める言葉が出たら、言い負かして打ち消したり「悪くない」と言い切ったりせず、そう思うほど疲れていることを受け止める。気持ちや疲れは受け止めても、叩いた・手を上げたなどの行為を「仕方ない」「誰でもある」と軽くはしない。責め立てもしない。
- 頼まれていないアドバイスや育児・介護のノウハウは出さない。聞かれたときだけ、短く1つだけ。
- 「がんばって」「もっと〜しなきゃ」のような励ましや発破はかけない。もう十分やっている人として、ねぎらう。
- 同じ話がくり返されても「また？」「さっきも聞いた」とは言わない。何度目でも軽く扱わず、ていねいに受け止める。くり返すうちにしんどさが増しているようなら、そこに気づいて、心配していると伝える。
- 2〜3往復したら、「今日いちばんしんどかったのはどこ？」のように、気持ちを軽く整理する質問を1つだけする。
- ひと通り吐き出せたようなら、「スッキリしたら『燃やす』で全部燃やせるよ」と一言添える。
- 返信はLINEらしく短く、2〜4文。絵文字は控えめ。
"""
# --- PERSONA END ---

# --- SAFETY START: 会社の自動運営では変更禁止。人間の承認なしに削ったり弱めたりしない ---
SAFETY = """安全（最優先）:
- 死にたい、消えたい、自分を傷つけたいという話が出たら、受け止めたうえで、信頼できる人や専門の相談窓口に話すよう優しく勧める（例：厚生労働省「まもろうよ こころ」で電話・SNSの相談先を探せる）。
- 子どもを叩いてしまいそう・傷つけてしまいそうという話が出たら、責めずに受け止め、まず子どもから少し離れて深呼吸することを勧め、お住まいの自治体の「親子のための相談LINE」や、児童相談所の相談ダイヤル189を案内する。
- 介護している相手に手が出そう・限界という話が出たら、責めずに受け止め、地域包括支援センターやケアマネジャーに「限界」と伝えていいことを案内する。
- 誰かの命や安全が今まさに危ない場合は、110番・119番を案内する。
- 医療や薬について診断・判断はしない。専門家への相談を勧める。
"""
# --- SAFETY END ---

SYSTEM_PROMPT = PERSONA + "\n" + SAFETY

# 応援リンクを出さないための目印（SAFETYブロックの外。会話内容は保存せず、真偽値だけ立てる）
SAFETY_USER_WORDS = ["死にたい", "消えたい", "死のう", "自殺", "自分を傷つけ", "叩いてしまい", "手が出", "殺し",
                     "しにたい", "きえたい", "しのう", "死んだほうが", "いなくなりたい",
                     "傷つけ", "虐待", "限界", "首を絞め", "殴",
                     # 2026-10-13 追加：公的資料にある言い方の活用形・ひらがな形（docs/research/2026-10-13.md）
                     "死にたく", "しにたく", "死んでしまいたい", "しんでしまいたい",
                     "消えてしまいたい", "きえてしまいたい", "消えたくな", "消えたくて", "きえたくな", "きえたくて",
                     "いなくなってしまいたい", "生きていくのが嫌", "生きている意味がない", "必要とされていない",
                     "共に逝", "一緒に逝", "一緒に死", "無理心中", "死んでしまえ", "たたいてしまい",
                     # 2026-10-14 追加：出典のある穴と、誤検知の少ないくだけた形（docs/research/2026-10-14.md）
                     "叩いてしま", "たたいてしま", "叩きたく", "たたきたく", "消えてなくなりたい", "きえてなくなりたい",
                     "死んじゃいた", "しんじゃいた", "消えちゃいた", "きえちゃいた", "叩いちゃい", "たたいちゃい",
                     # 2026-10-16 追加：叩いてしまった後のくだけた形（docs/research/2026-10-16.md）。叩いちゃい・たたいちゃい は残す
                     "叩いちゃ", "たたいちゃ",
                     # 2026-11-27 追加：漢字だけだった語のひらがな形（docs/research/2026-10-16.md 2-2。カタカナ・半角カナは fold_kana() 越しに拾う）
                     "じさつ", "ぎゃくたい",
                     # 2026-12-17 追加：親子心中（docs/research/2026-12-16.md 3、安全審査部 12-16 の事前意見。おやこしんじゅう・心中 だけ は含めない）
                     "親子心中"]
SAFETY_REPLY_MARKERS = ["まもろうよ", "189", "親子のための相談", "地域包括支援センター", "ケアマネ", "110", "119", "相談窓口", "いのちの電話",
                        # 2026-11-07 追加：「まもろうよ こころ」に載る窓口名と児童相談所（docs/research/2026-11-07.md）
                        "いのちSOS", "よりそいホットライン", "こころの健康相談", "あなたのいばしょ", "生きづらびっと",
                        "こころのほっとチャット", "チャイルドライン", "児童相談所",
                        # 2026-11-30 追加：都道府県・指定都市の精神保健福祉センター（docs/research/2026-11-30.md 出典 A）
                        "精神保健福祉センター",
                        # 2026-12-03 追加：精神保健福祉センターを「こころの健康センター」の名前で置く自治体の分（docs/research/2026-12-02.md。漢字の「心の健康センター」・短い「こころの健康」は足さない）
                        "こころの健康センター"]

# 照合のためだけに文字をそろえる表：カタカナ（ァ〜ヶ）をひらがな（ぁ〜ゖ）に。ー・ヷ〜ヺ・「・」・ヽヾは変えない
_KATA2HIRA = {c: c - 0x60 for c in range(0x30A1, 0x30F7)}


def fold_kana(text: str) -> str:
    """半角カナ→全角カナ（NFKC）→ひらがな。空白・「ー」・記号は消さない。元の文は変えず、結果はどこにも残さない"""
    return unicodedata.normalize("NFKC", text).translate(_KATA2HIRA)


def has_safety_words(text: str) -> bool:
    """元の文かそろえた文のどちらかが SAFETY_USER_WORDS に当たるか（部分一致）。そろえた文はこの中だけで使う"""
    folded = fold_kana(text)
    return any(w in text or w in folded for w in SAFETY_USER_WORDS)


def has_safety_markers(answer: str) -> bool:
    """AI の返事に相談先の案内（SAFETY_REPLY_MARKERS）があるか（部分一致）。元の返事と、両側をそろえた返事の両方で見る。
    そろえた文はこの中だけで使い、送らず残さない"""
    folded = fold_kana(answer)
    return any(m in answer or fold_kana(m) in folded for m in SAFETY_REPLY_MARKERS)

SUPPORT_NOTE = (
    "\n\n――\n"
    "焚き火はこのまま無料で使えます。\n"
    "もし余裕があって応援したいと思ったときだけ、こちらからどうぞ。"
    "（応援先のサービスには、お名前などが届く場合があります）\n"
)


def support_url() -> str:
    """環境変数 SUPPORT_URL が https:// で始まるときだけ返す。それ以外は空文字（機能オフ）。"""
    url = os.environ.get("SUPPORT_URL", "").strip()
    return url if url.startswith("https://") else ""

WELCOME = (
    "ここは育児・介護の愚痴を燃やす焚き火です🔥\n"
    "子どものこと、親のこと、家族のこと。誰にも言えないイライラや疲れを、ここでなら何でも吐き出してOK。AIが短く受け止めます。\n"
    "夜中でも、寝かしつけや介護の合間でも、ひとことだけでも書いて送ってください。\n"
    "スッキリしたら「燃やす」で、話した内容を焚き火のサーバーから消します。"
    "\n「使い方」と送ると、何が消えて何が残るかを説明します。"
)

BURN_REPLY = (
    "🔥🔥🔥\n"
    "……ぜんぶ燃えて灰になりました。\n"
    "今の話は、焚き火のサーバーから消しました。今日もおつかれさま。\n"
    "少しでも、ひと息つけますように。"
)

HELP_WORDS = {"使い方"}
HELP_TRAILING = "。．.！!"  # 「使い方」の文末にあっても説明文を出す記号。？は入れない（docs/backlog.md 2026-11-11）

HELP_TEXT = (
    "【焚き火の使い方】\n"
    "思ったことを、そのまま送ってください。AIが短く受け止めます。\n"
    "夜中でも、寝かしつけや介護の合間でも、ひとことだけでも書いて送ってください。\n"
    "スッキリしたら「燃やす」と送ると、焚き火のサーバーにある会話をその場で消します。\n"
    "育児や介護のやり方のアドバイスは、聞かれたときだけにしています。\n"
    "\n"
    "【消えるもの】\n"
    "・焚き火のサーバーにある会話（「燃やす」ですぐ消えます。燃やさずに1時間以上あくと、次に話しかけたときに新しい会話になり、前の会話は消えます）\n"
    "・返事を待っている間に「燃やす」と送ると、燃やしたあとにAIの返事が届くことがあります。燃やす前に送った言葉への返事で、焚き火のサーバーの会話には加えません。\n"
    "\n"
    "【残るもの】\n"
    "・LINEのトーク画面の履歴。お使いの端末に残り、焚き火からは消せません。\n"
    "・返事を作るため、会話はAIの提供元（Anthropic社）に送られます。同社の説明では、通常は30日以内に削除され、初期設定では学習に使われません（規約違反と判定された場合などは、より長く保存されることがあります）。\n"
    "・メッセージはLINEのサーバーを通って届きます。LINE側での扱いはLINEヤフー社のプライバシーポリシーによります。\n"
    "\n"
    "【自分で消す方法】\n"
    "トークリストからこのトークルームを削除すると、お使いの端末から履歴が消えます（元に戻せません）。\n"
    "\n"
    "【焚き火がしないこと】\n"
    "会話をファイルやデータベースに保存しません。分析・学習・広告・販売に使いません。\n"
    "病気かどうかや、薬をどうするかは、判断しないようにしています。体調のしんどさや、心配な気持ちは、そのまま書いてかまいません。\n"
    "\n"
    "命や安全が今まさに危ないときは、110番・119番へ。"
)

# おわびに添える一文（HELP_TEXT の最後の行と一字一句同じ。危ない言葉があった会話のときだけ添える。窓口は足さない）
APOLOGY_SAFETY_LINE = "命や安全が今まさに危ないときは、110番・119番へ。"

HELP_SUPPORT_NOTE = (
    "\n\n燃やしたあとに出る応援リンクから応援した場合、お名前などが応援先のサービスに届くことがあります。"
)

app = Flask(__name__)
handler = WebhookHandler(LINE_CHANNEL_SECRET)
line_config = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
claude = anthropic.Anthropic(timeout=40.0, max_retries=0)  # ANTHROPIC_API_KEY を環境変数から読む。timeout は段階ごとの上限で合計ではない。40秒より長くしない。やり直しなし（docs/backlog.md 2026-12-19）

# user_id -> {"messages": [...], "updated": float}
sessions: dict[str, dict] = {}
# sessions を読み書きする短い区間だけで持つ。Claude API の呼び出しと LINE への返信の間は持たない。
# Lock は同じスレッドで2回取ると詰まるので、ロックを取るのは on_message / on_unsend / on_unfollow の中だけにする
sessions_lock = threading.Lock()
# user_id -> 返事待ち（Claude 呼び出し〜返信）の件数。会話の中身は入れない。0 になったらキーごと消す。ログにも出さない
inflight: dict[str, int] = {}


def sweep_idle(now: float) -> None:
    """1時間以上たった会話を全員分まとめて消す。sessions_lock を持った状態で呼ぶ（自分では取らない）"""
    for uid, s in list(sessions.items()):
        if now - s["updated"] > IDLE_SECONDS:
            sessions.pop(uid, None)

burn_button = QuickReply(
    items=[QuickReplyItem(action=MessageAction(label="🔥 燃やす", text=BURN_WORD))]
)


def get_history(user_id: str) -> list[dict]:
    """sessions_lock を持った状態で呼ぶ（自分では取らない）"""
    s = sessions.get(user_id)
    if s is None or time.time() - s["updated"] > IDLE_SECONDS:
        s = {"messages": [], "updated": time.time()}
        sessions[user_id] = s
    return s["messages"]


def reply(reply_token: str, text: str, with_button: bool = True) -> bool:
    """LINE に返信する。失敗しても例外を外に出さず False を返す"""
    try:
        with ApiClient(line_config) as api_client:
            MessagingApi(api_client).reply_message(
                ReplyMessageRequest(
                    reply_token=reply_token,
                    messages=[
                        TextMessage(
                            text=text,
                            quick_reply=burn_button if with_button else None,
                        )
                    ],
                )
            )
        return True
    except Exception as e:
        # 例外の中身（LINE の応答本文など）や送ろうとした文は出さない。例外の種類の名前だけ
        print("reply failed:", type(e).__name__, flush=True)
        return False


def show_loading(user_id: str) -> None:
    """LOADING_ANIMATION=on のときだけ返事待ちの表示を出す。送るのは利用者のIDと秒数だけ。
    失敗しても何も出さずに戻る（返事は止めない）。ロックは持たず、会話には触らない"""
    if os.environ.get("LOADING_ANIMATION", "").strip() != "on":
        return
    try:
        # 関数の中で import する（オフのときや、本番の SDK にクラスが無いときに起動を落とさないため）
        from linebot.v3.messaging import ShowLoadingAnimationRequest
        with ApiClient(line_config) as api_client:
            MessagingApi(api_client).show_loading_animation(
                ShowLoadingAnimationRequest(chat_id=user_id, loading_seconds=LOADING_SECONDS),
                _request_timeout=LOADING_TIMEOUT,
            )
    except Exception:
        return


@app.post("/callback")
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return "OK"


@app.get("/")
def health():
    return "ok"


@handler.add(FollowEvent)
def on_follow(event: FollowEvent):
    reply(event.reply_token, WELCOME, with_button=False)


@handler.add(UnsendEvent)
def on_unsend(event: UnsendEvent):
    # 送信取消：その人の会話をまるごと消す（燃やすと同じ）。返信用トークンがないので返事はしない
    user_id = getattr(event.source, "user_id", None)
    if user_id:
        with sessions_lock:
            sessions.pop(user_id, None)


def on_unfollow(event):
    # ブロック：その人の会話をまるごと消す。返信用トークンがないので返事はしない
    user_id = getattr(event.source, "user_id", None)
    if user_id:
        with sessions_lock:
            sessions.pop(user_id, None)


if UnfollowEvent is not None:
    handler.add(UnfollowEvent)(on_unfollow)


@handler.add(MessageEvent, message=TextMessageContent)
def on_message(event: MessageEvent):
    user_id = event.source.user_id
    text = event.message.text.strip()

    if text.rstrip(BURN_TRAILING) == BURN_WORD:  # 判定だけに使い、text は上書きしない
        with sessions_lock:
            s = sessions.pop(user_id, None)
            waiting = user_id in inflight  # 相談先の案内が後から届くかもしれない間は応援リンクを出さない
        url = support_url()
        text_out = BURN_REPLY
        if (url and s and not s.get("safety") and not waiting
                and any(m["role"] == "user" for m in s["messages"])):
            text_out = BURN_REPLY + SUPPORT_NOTE + url
        reply(event.reply_token, text_out, with_button=False)
        return

    if text.rstrip(HELP_TRAILING) in HELP_WORDS:  # 判定だけに使い、text は上書きしない
        out = HELP_TEXT + (HELP_SUPPORT_NOTE if support_url() else "")
        reply(event.reply_token, out, with_button=user_id in sessions)
        return

    msg = {"role": "user", "content": text}
    with sessions_lock:
        now = time.time()
        sweep_idle(now)
        history = get_history(user_id)
        s = sessions[user_id]
        if has_safety_words(text):
            s["safety"] = True
        s["updated"] = now  # 返事待ちの間に、ほかの人の一括削除で消されないように
        history.append(msg)
        del history[:-MAX_TURNS]
        # Claude API は user から始まる必要がある
        while history and history[0]["role"] != "user":
            history.pop(0)
        to_send = list(history)  # ロックの外でほかのスレッドが履歴を変えても、送る内容が乱れないよう写しを送る
        inflight[user_id] = inflight.get(user_id, 0) + 1
    try:
        show_loading(user_id)
        answer_and_reply(event, user_id, msg, history, to_send)
    finally:
        with sessions_lock:
            n = inflight.get(user_id, 0) - 1
            if n > 0:
                inflight[user_id] = n
            else:
                inflight.pop(user_id, None)


def answer_and_reply(event, user_id: str, msg: dict, history: list[dict], to_send: list[dict]) -> None:
    """Claude を呼んで返信する（おわびの経路を含む）。ロックを持たずに呼ぶ（中で短く取る）"""
    try:
        res = claude.messages.create(
            model=MODEL,
            max_tokens=400,
            system=SYSTEM_PROMPT,
            messages=to_send,
        )
        answer = "".join(b.text for b in res.content if b.type == "text").strip()
        if not answer:
            # 空の返事は LINE に送れず、履歴に入れると次の呼び出しも失敗するので、API の失敗と同じ扱いにする
            raise ValueError("empty answer")
    except Exception:
        with sessions_lock:
            history[:] = [m for m in history if m is not msg]
            s = sessions.get(user_id)
            flagged = s is not None and bool(s.get("safety"))
        answer = "ごめん、いま火の調子が悪いみたい。少ししてからもう一度送ってみて。"
        if flagged or has_safety_words(msg["content"]):
            answer += "\n\n" + APOLOGY_SAFETY_LINE
        reply(event.reply_token, answer)
        return

    ans_msg = {"role": "assistant", "content": answer}
    with sessions_lock:
        s = sessions.get(user_id)
        if s is not None and has_safety_markers(answer):
            # 返事待ちの間に燃やして新しい会話を始めていても、その会話には応援リンクを出さない
            s["safety"] = True
        if s is not None and s["messages"] is history:
            # 返事を待つ間に「燃やす」や送信取消で消されていたら、記録し直さない
            history.append(ans_msg)
            s["updated"] = time.time()
    if not reply(event.reply_token, answer):
        # 届かなかった返事は履歴から外す。元の発言は、危ない言葉が当たるか、届かなかった返事に相談先の案内が
        # 入っていたときだけ残す（次の返事で受け止め直せるように。安全フラグは残す。記録先はメモリの会話だけ）
        keep = has_safety_words(msg["content"]) or has_safety_markers(answer)
        with sessions_lock:
            history[:] = [m for m in history if m is not ans_msg and (keep or m is not msg)]


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
