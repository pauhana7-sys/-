"""
LINE Webhook: 二段階（機種名テキスト → 打ち始め写真 → 打ち終わり写真）で X 投稿原案のたたきを返す。
- 署名検証（LINE_CHANNEL_SECRET）
- replyMessage（LINE_CHANNEL_ACCESS_TOKEN）
- OpenAI gpt-4o 画像入力（OPENAI_API_KEY があれば）
- 仕様メモ: knowledge/okidoki_spec.md + okidoki_black_spec.md + okidoki_gold_spec.md（連結・機種混同禁止）
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import sys
import threading
from pathlib import Path

import requests
from dotenv import load_dotenv
from flask import Flask, abort, request

_APP_ROOT = Path(__file__).resolve().parent
_ENV_PATH = _APP_ROOT / ".env"
# カレントディレクトリが別フォルダでも必ずこのプロジェクトの .env を読む（トークン空で無言200になりがちな原因の除去）
# 既存の環境変数（空文字など）より .env を優先する（手元で入れ替えたキーが反映されない事故を防ぐ）
load_dotenv(_ENV_PATH, override=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("okidoki-webhook")

app = Flask(__name__)

LINE_BOT_INFO_URL = "https://api.line.me/v2/bot/info"


def clean_env_token(raw: str | None) -> str:
    """BOM・前後空白・囲み引用符を除く（.env コピペで返信だけ全部失敗するのを防ぐ）。"""
    if raw is None:
        return ""
    s = str(raw).strip()
    if s.startswith("\ufeff"):
        s = s.lstrip("\ufeff").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    return s


def line_channel_secret() -> str:
    return clean_env_token(os.environ.get("LINE_CHANNEL_SECRET"))


def line_channel_access_token() -> str:
    return clean_env_token(os.environ.get("LINE_CHANNEL_ACCESS_TOKEN"))


def line_probe_channel_access_token(access_token: str) -> None:
    """長期トークンがこのボット用として API に通るか（返信 401 の切り分け）。"""
    if not access_token:
        return
    try:
        r = requests.get(
            LINE_BOT_INFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
    except requests.RequestException:
        log.exception("LINE bot/info: ネットワークエラー")
        print(
            "  【警告】bot/info に接続できませんでした（プロキシ・オフライン等）。\n",
            file=sys.stderr,
            flush=True,
        )
        return
    if r.ok:
        log.info("LINE bot/info OK（Channel access token は API で受理されています）")
        print("  → bot/info OK（このトークンで Messaging API を呼べます）\n", file=sys.stderr, flush=True)
        return
    snippet = (r.text or "").replace("\n", " ")[:240]
    log.error(
        "LINE bot/info 失敗 HTTP %s — トークンが無効か別チャネルのものです。Developers で再発行してください。%s",
        r.status_code,
        snippet,
    )
    print(
        f"  【要対応】bot/info が HTTP {r.status_code} で失敗しました。"
        " 長期の Channel access token を再発行し、この Messaging API チャネルのものを .env に貼り直してください。\n",
        file=sys.stderr,
        flush=True,
    )


def announce_env_status() -> None:
    """python app.py でも flask run でも、import 時に必ずターミナルへ出す（ログ設定より後で OK）。"""
    sec_ok = bool(line_channel_secret())
    tok_ok = bool(line_channel_access_token())
    ai_ok = bool(os.environ.get("OPENAI_API_KEY", "").strip())
    sec = "OK" if sec_ok else "MISSING"
    tok = "OK" if tok_ok else "MISSING"
    ai = "OK" if ai_ok else "(未設定でも可)"
    env_file = "あり" if _ENV_PATH.is_file() else "なし"
    log.info(
        "env check path=%s file=%s LINE_CHANNEL_SECRET=%s LINE_CHANNEL_ACCESS_TOKEN=%s OPENAI_API_KEY=%s",
        _ENV_PATH,
        env_file,
        sec,
        tok,
        "OK" if ai_ok else "empty",
    )
    banner = (
        "\n"
        "========== okidoki-post-tool / LINE 設定チェック ==========\n"
        f"  読み込み .env: {_ENV_PATH}\n"
        f"  そのパスにファイルがあるか: {env_file}\n"
        f"  LINE_CHANNEL_SECRET .......... {sec}\n"
        f"  LINE_CHANNEL_ACCESS_TOKEN .... {tok}\n"
        f"  OPENAI_API_KEY .............. {ai}\n"
        "  （秘密情報は表示しません）\n"
        "==========================================================\n"
    )
    print(banner, file=sys.stderr, flush=True)
    if not tok_ok:
        log.error("LINE_CHANNEL_ACCESS_TOKEN が空です。Messaging API で返信できません。")
        print(
            "【要対応】ACCESS_TOKEN が MISSING です。"
            " okidoki-post-tool フォルダの .env に長期トークンを書いてください。\n",
            file=sys.stderr,
            flush=True,
        )
    else:
        line_probe_channel_access_token(line_channel_access_token())


announce_env_status()

_KNOWLEDGE = _APP_ROOT / "knowledge"
SPEC_PATH_GORGEOUS = _KNOWLEDGE / "okidoki_spec.md"
SPEC_PATH_BLACK = _KNOWLEDGE / "okidoki_black_spec.md"
SPEC_PATH_GOLD = _KNOWLEDGE / "okidoki_gold_spec.md"

# userId -> {
#   "phase": None | "await_end",
#   "start_draft": str | None,
#   "machine": "gorgeous"|"black"|"gold" | None,  # 打ち始め確定後（終了まで固定）
#   "pending_machine": same | None,  # 打ち始め写真の直前にテキストで指定
# }
SESSIONS: dict[str, dict] = {}
SESSION_LOCK = threading.Lock()

MACHINE_GORGEOUS = "gorgeous"
MACHINE_BLACK = "black"
MACHINE_GOLD = "gold"

MACHINE_LABEL_JA = {
    MACHINE_GORGEOUS: "沖ドキ！ゴージャス",
    MACHINE_BLACK: "沖ドキ！ブラック",
    MACHINE_GOLD: "沖ドキ！GOLD（ゴールド）",
}

# 画像→OpenAI のあいだ replyToken が失効しやすいので、先に短い reply で受領を返し、本文は push で送る。
ACK_IMAGE_ANALYZING = (
    "写真を受け取りました。解析・投稿案の生成中です。\n"
    "30秒〜1分ほどかかることがあります（混雑時はさらに長引く場合があります）。"
)

LINE_REPLY_URL = "https://api.line.me/v2/bot/message/reply"
LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
LINE_DATA_HOST = "https://api-data.line.me/v2/bot/message"


def line_peer_id(source: dict) -> str | None:
    """Messaging API の Push 先・セッションキー。1:1=userId / グループ=groupId / ルーム=roomId。"""
    if not source:
        return None
    st = source.get("type")
    if st == "user":
        v = (source.get("userId") or "").strip()
        return v or None
    if st == "group":
        v = (source.get("groupId") or "").strip()
        return v or None
    if st == "room":
        v = (source.get("roomId") or "").strip()
        return v or None
    return None


def verify_line_signature(body: bytes, channel_secret: str, signature: str) -> bool:
    if not signature or not channel_secret:
        return False
    mac = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256)
    expected = base64.b64encode(mac.digest()).decode("utf-8")
    return hmac.compare_digest(expected, signature)


def load_spec_text() -> str:
    parts: list[str] = []
    for path in (SPEC_PATH_GORGEOUS, SPEC_PATH_BLACK, SPEC_PATH_GOLD):
        if not path.is_file():
            continue
        try:
            t = path.read_text(encoding="utf-8").strip()
            if t:
                parts.append(t)
        except OSError:
            log.exception("failed to read spec file %s", path)
    return "\n\n\n---\n\n\n".join(parts)


def parse_machine_hint(text: str) -> str | None:
    """ユーザー一言から機種キーを返す。該当なしは None。"""
    s = (text or "").strip()
    if not s:
        return None
    sl = s.lower()
    if "ゴージャス" in s or "ゴージャ" in s:
        return MACHINE_GORGEOUS
    if "ブラック" in s or sl == "black":
        return MACHINE_BLACK
    if "ゴールド" in s or "gold" in sl:
        return MACHINE_GOLD
    return None


def load_spec_for_machine(machine: str) -> str:
    path_map = {
        MACHINE_GORGEOUS: SPEC_PATH_GORGEOUS,
        MACHINE_BLACK: SPEC_PATH_BLACK,
        MACHINE_GOLD: SPEC_PATH_GOLD,
    }
    path = path_map.get(machine)
    if not path or not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        log.exception("failed to read spec file %s", path)
        return ""


def chunk_text(text: str, limit: int = 4500) -> list[str]:
    if not text:
        return []
    parts: list[str] = []
    s = text
    while s:
        parts.append(s[:limit])
        s = s[limit:]
    return parts[:5]


def line_reply(reply_token: str, access_token: str, text: str) -> bool:
    chunks = chunk_text(text)
    if not chunks:
        return True
    messages = [{"type": "text", "text": c} for c in chunks]
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    body = {"replyToken": reply_token, "messages": messages}
    r = requests.post(
        LINE_REPLY_URL,
        headers=headers,
        data=json.dumps(body, ensure_ascii=False),
        timeout=30,
    )
    if not r.ok:
        log.error("LINE reply failed: %s %s", r.status_code, r.text[:800])
        if r.status_code == 401:
            log.error(
                "401 のときは Channel access token の打ち間違い（0とOなど）・"
                "改行混入・古いトークンのままが多いです。Developers で再発行し .env を更新してください。"
            )
        return False
    return True


def line_push(user_id: str, access_token: str, text: str) -> bool:
    """reply が失効・失敗したときの予備（Push）。同一内容をユーザーに届ける。"""
    chunks = chunk_text(text)
    if not chunks:
        return True
    messages = [{"type": "text", "text": c} for c in chunks]
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    # Push は最大5メッセージ／リクエストのため、チャンクごとに分割送信
    ok = True
    for i in range(0, len(messages), 5):
        batch = messages[i : i + 5]
        body = {"to": user_id, "messages": batch}
        r = requests.post(
            LINE_PUSH_URL,
            headers=headers,
            data=json.dumps(body, ensure_ascii=False),
            timeout=30,
        )
        if not r.ok:
            log.warning("LINE push failed: %s %s", r.status_code, r.text[:800])
            ok = False
    return ok


def line_push_or_log(peer_id: str, access_token: str, text: str, *, what: str) -> None:
    if line_push(peer_id, access_token, text):
        log.info("LINE push OK (%s, chars=%d)", what, len(text))
    else:
        log.error("LINE push failed (%s) peer=%s...", what, peer_id[:12])


def line_reply_or_push(
    reply_token: str,
    user_id: str,
    access_token: str,
    text: str,
    *,
    push_reason: str = "",
) -> None:
    if line_reply(reply_token, access_token, text):
        log.info("LINE reply OK (chars=%d)", len(text))
        return
    log.info("reply failed; attempting push (%s)", push_reason or "fallback")
    if line_push(user_id, access_token, text):
        log.info("LINE push OK user=%s... (chars=%d)", user_id[:8], len(text))
    else:
        log.error("both reply and push failed user=%s...", user_id[:8])


def line_get_message_content(message_id: str, access_token: str) -> tuple[bytes, str]:
    url = f"{LINE_DATA_HOST}/{message_id}/content"
    r = requests.get(url, headers={"Authorization": f"Bearer {access_token}"}, timeout=60)
    r.raise_for_status()
    ctype = r.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
    return r.content, ctype


def openai_vision_text(prompt: str, image_bytes: bytes, mime: str) -> str:
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        return ""

    from openai import OpenAI

    b64 = base64.standard_b64encode(image_bytes).decode("ascii")
    data_url = f"data:{mime};base64,{b64}"

    client = OpenAI(api_key=api_key, timeout=120.0)
    resp = client.chat.completions.create(
        model="gpt-4o",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        max_tokens=1200,
        temperature=0.4,
    )
    choice = resp.choices[0].message.content
    return (choice or "").strip()


def build_start_prompt(spec: str, machine_label: str) -> str:
    return (
        "あなたはパチスロ沖ドキの攻略アカウントの投稿用ライターです。\n"
        f"【対象機種】{machine_label} のみ。この機種の【仕様メモ】だけを「仕様」として使い、"
        "他機種（ゴージャス・ブラック・ゴールド）の数値や条件を混ぜないこと。\n"
        "写真はホールの台の履歴画面です。読み取れる範囲で G数・BIG/REG回数・差枚・連荘や局面の言及などを整理する。\n"
        "【出力】X（旧Twitter）向けの日本語1投稿。見出し記号は使わず改行で読みやすく。"
        "内容: 状況説明→この台を打つ理由（仕様メモに沿う）→短い締めの一文。"
        "末尾にハッシュタグ例: #沖ドキ #パチスロ攻略\n"
        "そのあとに必ず次の運用メモを短く追記:\n"
        "「この文をXに投稿（開始の履歴写真を添付）したあと、終了時の履歴写真をこのLINEに送ってください。"
        "2通目は必ず1通目のポストへの返信（スレッド）で投稿してください。」\n\n"
        f"【仕様メモ】\n{spec or '（仕様メモは空です。写真から読み取れる範囲のみ述べてください。）'}\n"
    )


def build_end_prompt(spec: str, start_draft: str, machine_label: str) -> str:
    return (
        "あなたはパチスロ沖ドキの攻略アカウントの投稿用ライターです。\n"
        f"【対象機種】{machine_label} のみ。この機種の【仕様メモ】の事実だけを仕様として使い、"
        "他機種の数値や条件を混ぜないこと。幻覚の仕様断定をしないこと。\n"
        "【開始時の投稿原案】はユーザーがすでに打ち始めで使う予定の文章です（参考に要約し直しすぎない）。\n"
        "【出力】X向けの日本語1投稿（スレッドの続き）。見出し記号は使わず改行で。"
        "内容: 結果の結論一言→開始から終了への差分（写真から読み取れる数値）→履歴の読み（推測は推測と明記）→任意で別シナリオ1文。"
        "末尾にハッシュタグ例: #沖ドキ #パチスロ攻略\n"
        "最後に運用メモ: 「Xで1通目のポストを開き、返信としてこの文を投稿し、終了の履歴写真を添付してください。」\n\n"
        f"【仕様メモ】\n{spec or '（仕様メモは空）'}\n\n"
        f"【開始時の投稿原案】\n{start_draft}\n"
    )


def handle_message_event(ev: dict, access_token: str) -> None:
    reply_token = ev.get("replyToken")
    if not reply_token:
        log.warning("skip message: no replyToken in event")
        return

    source = ev.get("source") or {}
    peer_id = line_peer_id(source)
    if not peer_id:
        log.warning(
            "skip message: no peer id (source.type=%s). グループ/ルームは groupId/roomId が必要です。",
            source.get("type"),
        )
        return

    message = ev.get("message") or {}
    msg_type = message.get("type")
    log.info(
        "handle_message message.type=%s peer_prefix=%s replyToken=yes",
        msg_type,
        peer_id[:12] if len(peer_id) >= 12 else peer_id,
    )

    if msg_type == "text":
        text = (message.get("text") or "").strip()
        if text == "リセット":
            with SESSION_LOCK:
                SESSIONS.pop(peer_id, None)
            line_reply_or_push(
                reply_token,
                peer_id,
                access_token,
                "セッションをリセットしました。\n"
                "次は「ゴージャス」「ブラック」「ゴールド」のいずれかを1行で送り、そのあと打ち始めの履歴写真を送ってください。",
            )
            return

        machine = parse_machine_hint(text)
        if machine:
            with SESSION_LOCK:
                st = SESSIONS.get(peer_id) or {}
                if st.get("phase") == "await_end":
                    line_reply_or_push(
                        reply_token,
                        peer_id,
                        access_token,
                        "すでに打ち始めの原案まで進んでいます。\n"
                        "終了の履歴写真を送るか、「リセット」して最初からやり直してください。",
                    )
                    return
                st["pending_machine"] = machine
                SESSIONS[peer_id] = st
            label = MACHINE_LABEL_JA[machine]
            line_reply_or_push(
                reply_token,
                peer_id,
                access_token,
                f"「{label}」で進めます。\n打ち始めの履歴写真を送ってください。\n"
                "（終了の写真も同じ機種として読みます）",
            )
            return

        line_reply_or_push(
            reply_token,
            peer_id,
            access_token,
            "まず「ゴージャス」「ブラック」「ゴールド」のいずれかを1行で送り、そのあと履歴「写真」を送ってください。\n"
            "やり直すときは「リセット」。",
        )
        return

    if msg_type != "image":
        line_reply_or_push(
            reply_token,
            peer_id,
            access_token,
            "いまは「機種名（テキスト）」「写真（履歴）」「リセット」に対応しています。",
        )
        return

    message_id = message.get("id")
    if not message_id:
        log.warning("skip image: no message id")
        line_reply_or_push(
            reply_token,
            peer_id,
            access_token,
            "画像メタデータを読み取れませんでした。もう一度写真を送ってください。",
        )
        return

    caption = (message.get("caption") or "").strip()
    caption_machine = parse_machine_hint(caption) if caption else None

    with SESSION_LOCK:
        state = SESSIONS.get(peer_id) or {}
        pending = state.get("pending_machine")
        phase = state.get("phase")

    machine: str | None = None
    if phase == "await_end":
        machine = state.get("machine")
    else:
        # 同じ送信内のキャプションを、直前テキストより優先
        machine = caption_machine or pending

    if not machine:
        line_reply_or_push(
            reply_token,
            peer_id,
            access_token,
            "先に「ゴージャス」「ブラック」「ゴールド」のいずれかを1行で送ってから、"
            "もう一度この履歴写真を送ってください。\n"
            "（写真にキャプションを付けられる場合は、同じ文言をキャプションに付けても構いません。）",
        )
        return

    spec = load_spec_for_machine(machine)
    if not spec:
        log.warning("spec file missing or empty for machine=%s", machine)

    try:
        image_bytes, mime = line_get_message_content(message_id, access_token)
    except requests.RequestException:
        log.exception("failed to download LINE image")
        line_reply_or_push(
            reply_token,
            peer_id,
            access_token,
            "画像の取得に失敗しました。もう一度送ってください。",
        )
        return

    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        line_reply_or_push(
            reply_token,
            peer_id,
            access_token,
            "画像は受け取りました。\n"
            "`.env` に `OPENAI_API_KEY` を設定すると、読み取りとX原案を生成します。\n"
            "（Channel secret も必ず設定してください）",
        )
        return

    machine_label = MACHINE_LABEL_JA.get(machine, machine)

    if phase != "await_end":
        prompt = build_start_prompt(spec, machine_label)
        if line_reply(reply_token, access_token, ACK_IMAGE_ANALYZING):
            log.info("LINE immediate ack OK (start image)")
        else:
            log.warning("LINE immediate ack failed; user may wait with no ping until push")
        try:
            draft = openai_vision_text(prompt, image_bytes, mime)
        except Exception:
            log.exception("OpenAI start failed")
            line_push_or_log(
                peer_id,
                access_token,
                "生成に失敗しました。時間をおいて再度送ってください。",
                what="start error after OpenAI",
            )
            return

        with SESSION_LOCK:
            SESSIONS[peer_id] = {
                "phase": "await_end",
                "start_draft": draft,
                "machine": machine,
            }
        line_push_or_log(
            peer_id,
            access_token,
            draft or "（空の応答でした。写真を明るく送り直してください）",
            what="start draft after OpenAI",
        )
        return

    start_draft = state.get("start_draft") or ""
    prompt = build_end_prompt(spec, start_draft, machine_label)
    if line_reply(reply_token, access_token, ACK_IMAGE_ANALYZING):
        log.info("LINE immediate ack OK (end image)")
    else:
        log.warning("LINE immediate ack failed; user may wait with no ping until push")
    try:
        draft = openai_vision_text(prompt, image_bytes, mime)
    except Exception:
        log.exception("OpenAI end failed")
        line_push_or_log(
            peer_id,
            access_token,
            "生成に失敗しました。時間をおいて再度送ってください。",
            what="end error after OpenAI",
        )
        return

    with SESSION_LOCK:
        SESSIONS.pop(peer_id, None)

    line_push_or_log(
        peer_id,
        access_token,
        draft or "（空の応答でした。写真を明るく送り直してください）",
        what="end draft after OpenAI",
    )


@app.before_request
def _log_incoming_http():
    """届いているかの切り分け用。LINE を送っても何も出ないときはここも動かない＝Flask に到達していない。"""
    p = request.path or ""
    if p == "/favicon.ico":
        return
    log.info("incoming HTTP %s %s remote=%s", request.method, p, request.remote_addr)


@app.get("/health")
def health():
    return {"status": "ok"}, 200


@app.get("/")
def root():
    return {"status": "ok", "hint": "use /callback for LINE webhook"}, 200


# LINE の「検証」は環境により GET/POST や末尾スラッシュが混ざることがあるため両方受ける。
# ここで 404 になると切り分けが困難なので、/callback と /callback/ を同一ハンドラに集約する。
@app.route("/callback", methods=["POST", "GET", "HEAD"])
@app.route("/callback/", methods=["POST", "GET", "HEAD"])
def callback():
    # GET/HEAD は「到達確認」用に 200 を返す（LINE 検証の切り分け用）。
    if request.method != "POST":
        return "", 200

    body = request.get_data(cache=False, as_text=False)
    signature = request.headers.get("X-Line-Signature", "")
    secret = line_channel_secret()

    log.info(
        "POST /callback received bytes=%d has_signature=%s",
        len(body),
        bool(signature),
    )

    if secret:
        if not verify_line_signature(body, secret, signature):
            log.error(
                "Invalid X-Line-Signature（401）。このチャネルの Channel secret と "
                "`.env` の LINE_CHANNEL_SECRET が一致しているか、コピペの余分な空白・改行が無いか確認してください。"
            )
            abort(401)
    else:
        log.warning(
            "LINE_CHANNEL_SECRET is not set; accepting webhook without signature check "
            "(set it before exposing this URL publicly)"
        )

    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        log.exception("Invalid JSON body")
        abort(400)

    access_token = line_channel_access_token()
    events = payload.get("events") or []
    log.info("Webhook events: %d", len(events))
    if not events:
        log.warning(
            "events が空です。LINE 側の再送か、別 URL の Webhook を見ていませんか。"
            " destination=%s",
            payload.get("destination"),
        )

    for ev in events:
        ev_type = ev.get("type")
        src_type = (ev.get("source") or {}).get("type")
        msg_t = (ev.get("message") or {}).get("type")
        log.info(
            "event type=%s source.type=%s message.type=%s has_replyToken=%s",
            ev_type,
            src_type,
            msg_t,
            bool(ev.get("replyToken")),
        )

        if ev_type != "message":
            continue
        if not access_token:
            log.error(
                "LINE_CHANNEL_ACCESS_TOKEN が未設定のため返信できません。.env を確認し、"
                "LINE Developers の「Messaging API」→ Channel access token（長期）を設定してください。"
            )
            continue
        try:
            handle_message_event(ev, access_token)
        except Exception:
            log.exception("handle_message_event failed")

    return "", 200


def main():
    # Render / Cloud では PORT が渡される（それを優先）。
    port = int(os.environ.get("PORT") or os.environ.get("FLASK_PORT") or "5000")
    app.run(host="0.0.0.0", port=port, debug=False)


if __name__ == "__main__":
    main()
