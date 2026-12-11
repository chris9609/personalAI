"""
英語学習アシスタント: #英語 チャンネルの見張り番

やること:
  1. #英語 への新規投稿に、解説をスレッドで自動返信する（Ollamaローカル処理）
     - 単語・熟語なら: 意味・語源（単語のでき方）・品詞ファミリー・発音記号＋母音の発音ガイド
       - 語源は Wiktionary の記載だけを根拠にまとめる（小さいモデルは語源をでっち上げやすいため）
       - 母音ガイドはLLMを使わず、発音記号からコードで機械的に作る
     - 文章なら: 日本語訳＋重要表現の解説
     - 単語1語なら「4000 Essential English Words に収録済みか」の判定も付ける
  2. 📌 リアクションが付いた単語を、4000 EEW と同一ノートタイプで
     「Wild Words」デッキにカード化する（英英定義・例文・IPA・音声3種を自動生成）
     - 音声は edge-tts（無料ニューラルTTS）。イラスト(Image)だけは自動で埋められないので空欄

設計:
  - cronで数分おきに起動するポーリング方式。多重起動はロックファイルで防ぐ
  - 返信済み位置は last_ts、カード化済みは carded として data/english_assistant_state.json に記録
  - Ankiが起動していない間は📌処理をスキップするだけ（次回起動時に自然に追いつく）
  - 失敗時は #エラー に通知するが、5分おきに走るので同じ通知は6時間に1回まで

使い方:
  .venv/bin/python -m batch.english_assistant
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import unicodedata
from pathlib import Path

import httpx
import requests

BASE_DIR = Path(__file__).resolve().parent.parent
STATE_FILE = BASE_DIR / "data" / "english_assistant_state.json"
LOCK_FILE = BASE_DIR / "data" / "english_assistant.lock"
MCP_ENV_FILE = Path.home() / "claude" / "application" / "MCP" / ".env"

ENGLISH_CHANNEL_ID = "C0BF0RV759Q"  # #英語
ERROR_CHANNEL_ID = "C0BEQ1A52HX"  # #エラー
ERROR_NOTIFY_INTERVAL_SEC = 6 * 3600

OLLAMA_URL = "http://localhost:11434"
OLLAMA_MODEL = "gemma4:e4b"

ANKI_CONNECT_URL = "http://127.0.0.1:8765"
ANKI_MODEL_NAME = "4000 EEW"  # 4000 Essential の実物と同じノートタイプ
TARGET_DECK = "外国語::英語::単語::Wild Words"
ESSENTIAL_DECK = "外国語::英語::単語::4000 Essential English Words"
SVL_DECK = "SVL12000"  # 配下に Lv02〜Lv12::xx のレベル別デッキ（ノートタイプ「SVL EEW」、Word欄あり）

EDGE_TTS_BIN = str(BASE_DIR / ".venv" / "bin" / "edge-tts")
TTS_VOICE = "en-US-AriaNeural"

PIN_REACTION = "pushpin"  # 📌

WIKTIONARY_API = "https://en.wiktionary.org/w/api.php"
WIKTIONARY_HEADERS = {"User-Agent": "english-learning-assistant/1.0"}
WIKTIONARY_MAX_CHARS = 4000  # run / set のような巨大ページをそのままLLMに渡さない

SENTENCE_PROMPT_TEMPLATE = (
    "あなたは英語学習アシスタントです。以下の英語の投稿に対して日本語で解説してください。\n"
    "自然な日本語訳、その後に重要表現があれば1〜2個だけ簡潔に解説。\n"
    "前置きや挨拶は不要。Slackに投稿するので、強調は *アスタリスク1つ* で囲む記法を使ってください。\n\n"
    "投稿: {text}"
)

WORD_PROMPT_TEMPLATE = (
    "あなたは英語学習アシスタントです。英単語・熟語「{word}」を日本人学習者向けに解説します。\n"
    "下の【辞書の記載】は英語版Wiktionaryの内容です。\n"
    "Return ONLY a JSON object with these keys (値は日本語で):\n"
    '  "meaning": よく使う主な意味を品詞つきで1行、意味は2〜3個まで（例: "名詞: たくさん、十分な量 / 副詞: とても"）\n'
    '  "etymology": 単語のでき方を「部品＝意味 ＋ 部品＝意味」の形で1行に（例: '
    '"de-（離れて）＋ cide＝切る（ラテン語 caedere）"）。語根の意味と由来は【辞書の記載】のEtymologyに'
    "書かれていることだけを根拠にする（re-, -ful, -ty のような一般的な接頭辞・接尾辞は一般知識で分解してよい）。"
    "Etymologyが複数あるときは、meaningで示した意味に対応するもの（なければ最初のもの）を使う。"
    "ギリシャ文字・キリル文字などラテン文字以外の語形は使わず、辞書のかっこ内のローマ字表記を書く"
    "（例: σύνδικος → súndikos）。"
    "辞書に語源の記載がなければ空文字 \"\" にする。推測で書かない\n"
    '  "cognates": 同じ語根を持つ別の現代英単語のリスト（最大4つ）。辞書の記載に出てくるものを優先。'
    "言語名や英語以外の語形は入れない。なければ空リスト\n"
    '  "family": 「{word}」そのものから品詞を変えて作られた派生語だけのリスト（例: decide → decision, decisive, decisively）。'
    '各要素は {{"word": 英単語, "pos": "名詞"/"動詞"/"形容詞"/"副詞"}}。語源が同じだけの別単語はここではなく cognates へ。'
    "「{word}」自身は含めない。実在する一般的な語だけ（最大5つ）\n"
    '  "ipa": アメリカ英語の発音記号（スラッシュなし）\n\n'
    "【辞書の記載】\n{reference}"
)

# 母音の発音ガイド（LLMに書かせると毎回ぶれるので固定の表にする）。長い記号から順に照合する
VOWEL_GUIDE = [
    # 二重母音
    ("eɪ", "エイ。「エ」を強く、「イ」は軽く添える（day）"),
    ("aɪ", "アイ。「ア」を強く、「イ」は軽く添える（time）"),
    ("ɔɪ", "オイ。「オ」を強く、「イ」は軽く添える（boy）"),
    ("aʊ", "アウ。「ア」を強く、「ウ」は軽く添える（now）"),
    ("oʊ", "オウ。「オ」から唇を丸めて「ウ」へ。「オー」と伸ばさない（go・米）"),
    ("əʊ", "弱い「ア」から「ウ」へ（go・英）"),
    ("ɪə", "イア。「イ」から力の抜けた「ア」へ（near・英）"),
    ("eə", "エア。「エ」から力の抜けた「ア」へ（hair・英）"),
    ("ʊə", "ウア。「ウ」から力の抜けた「ア」へ（tour・英）"),
    # 長母音
    ("iː", "口を横に強く引いて「イー」。はっきり長く（sheep）"),
    ("uː", "唇を丸めて前に突き出し「ウー」（food）"),
    ("ɑː", "口を縦に大きく開け、喉の奥から「アー」（father）"),
    ("ɔː", "唇を丸めて縦に開け「オー」（thought）"),
    ("ɜː", "口を半開きにして、こもった「アー」（bird・英）"),
    # 単母音
    ("ɪ", "力を抜いた短い「イ」。少し「エ」寄り（ship）"),
    ("i", "口を横に引いた「イ」（happy の y）"),
    ("ɛ", "日本語の「エ」より口を少し大きく開ける（bed）"),
    ("e", "日本語の「エ」に近い（bed）"),
    ("æ", "「エ」の口の形で「ア」と言う。口を横に大きく開ける（cat）"),
    ("ʌ", "口をあまり開けず、短く強い「ア」（cup）"),
    ("ə", "口の力を完全に抜いた弱い「ア」。アクセントのない所に出る（about の a）"),
    ("ɑ", "口を縦に大きく開け、喉の奥から「ア」（hot・米）"),
    ("ɒ", "口を縦に開けて短く「オ」（hot・英）"),
    ("ɔ", "唇を丸めて縦に開けた「オ」（thought）"),
    ("ʊ", "唇を軽く丸め、力を抜いた短い「ウ」（book）"),
    ("u", "唇を丸めて前に突き出した「ウ」（food）"),
    ("ɝ", "舌先を奥に引いて巻き、こもった「アー」（bird・米）"),
    ("ɚ", "弱い「ア」に舌を巻いた r の響きを付ける（teacher の er）"),
]

# Ollamaの structured outputs 用スキーマ。format="json" だけだと gemma が中身のない {} を
# 高頻度で返す（contagion で 8回中6回）ため、必須キーを指定して空の返事を出せなくする
WORD_SCHEMA = {
    "type": "object",
    "properties": {
        "meaning": {"type": "string"},
        "etymology": {"type": "string"},
        "cognates": {"type": "array", "items": {"type": "string"}},
        "family": {"type": "array", "items": {
            "type": "object",
            "properties": {"word": {"type": "string"}, "pos": {"type": "string"}},
            "required": ["word", "pos"],
        }},
        "ipa": {"type": "string"},
    },
    "required": ["meaning", "etymology", "cognates", "family", "ipa"],
}

# 語源に紛れ込んだギリシャ文字・キリル文字等（日本語・ラテン文字の発音記号類は除く）
NON_LATIN_SCRIPT = re.compile(r"[\u0370-\u03FF\u1F00-\u1FFF\u0400-\u04FF\u0590-\u06FF]")

CARD_PROMPT_TEMPLATE = (
    "You are creating an Anki card for the English word \"{word}\" "
    "in the exact style of the textbook \"4000 Essential English Words\".\n"
    "Return ONLY a JSON object with these keys:\n"
    '  "meaning": an English definition in the style '
    '"To <i>{word}</i> is to ..." or "A <i>{word}</i> is ..." (one sentence, simple words),\n'
    '  "example": one simple example sentence using the word, with the word wrapped in <b></b>,\n'
    '  "ipa": the IPA pronunciation of the word without slashes (e.g. əˈɡriː)\n'
)


# ---------- 共通ヘルパー ----------

def load_slack_token() -> str:
    # Slackトークンは personal-mcp の .env を共有（朝ブリーフィングと同じ方式）
    for line in MCP_ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("SLACK_BOT_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError(f"SLACK_BOT_TOKEN が {MCP_ENV_FILE} にありません")


def slack_api(token: str, method: str, **params) -> dict:
    res = requests.post(
        f"https://slack.com/api/{method}",
        headers={"Authorization": f"Bearer {token}"},
        json=params,
        timeout=15,
    ).json()
    if not res.get("ok"):
        raise RuntimeError(f"Slack API {method} 失敗: {res.get('error')}")
    return res


def ollama_generate(prompt: str, json_format: bool | dict = False, temperature: float | None = None) -> str:
    """json_format: True なら任意のJSON、dict ならそのJSONスキーマに沿った出力を強制する"""
    payload = {"model": OLLAMA_MODEL, "prompt": prompt, "stream": False}
    if json_format:
        payload["format"] = json_format if isinstance(json_format, dict) else "json"
    if temperature is not None:
        payload["options"] = {"temperature": temperature}
    resp = httpx.post(f"{OLLAMA_URL}/api/generate", json=payload, timeout=300)
    resp.raise_for_status()
    return resp.json()["response"]


def anki_request(action: str, **params):
    res = requests.post(
        ANKI_CONNECT_URL,
        json={"action": action, "version": 6, "params": params},
        timeout=30,
    ).json()
    if res.get("error"):
        raise RuntimeError(f"AnkiConnect {action} 失敗: {res['error']}")
    return res["result"]


def anki_is_up() -> bool:
    try:
        requests.get(ANKI_CONNECT_URL, timeout=3)
        return True
    except requests.RequestException:
        return False


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    # 初回はチャンネルの過去ログを遡らない（今この瞬間から見張り開始）
    state = {"last_ts": str(time.time()), "carded": {}, "pin_skipped": [], "last_error_notify": 0}
    save_state(state)  # すぐ保存しないと毎回「今から」にリセットされてしまう
    return state


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- 投稿の分類 ----------

def extract_word(text: str) -> str | None:
    """投稿が「カード化できる単語・熟語（3語以内）」ならその正規化形を返す"""
    cleaned = re.sub(r"[^A-Za-z' \-]", " ", text).strip()
    words = cleaned.split()
    # 英字以外が混ざる投稿（日本語混じり等）や長い文はカード化対象外
    if not words or len(words) > 3 or re.search(r"[^\x00-\x7F]", text):
        return None
    # 元テキストがほぼ単語そのものであること（文の断片を誤爆させない）
    if len(text.strip()) > len(" ".join(words)) + 4:
        return None
    return " ".join(words).lower()


def vowels_in_ipa(ipa: str) -> list[str]:
    """発音記号から母音記号を出現順・重複なしで取り出す（知らない記号は黙って飛ばす）"""
    # 補助記号（ɪ̯ の ̯、ɾ̃ の ̃ など）を落とし、強勢・音節区切り・括弧も除く
    base = "".join(c for c in unicodedata.normalize("NFD", ipa) if not unicodedata.combining(c))
    base = re.sub(r"[ˈˌ.()/\[\]]", "", base).replace(":", "ː")
    found, i = [], 0
    while i < len(base):
        for symbol, _ in VOWEL_GUIDE:  # 長い記号が先に並んでいるので最長一致になる
            if base.startswith(symbol, i):
                if symbol not in found:
                    found.append(symbol)
                i += len(symbol)
                break
        else:
            i += 1
    return found


def wiktionary_english_section(word: str) -> str | None:
    """Wiktionaryのプレーンテキストから「English」の節だけを返す。ページがない・取得失敗なら None"""
    try:
        res = requests.get(WIKTIONARY_API, headers=WIKTIONARY_HEADERS, timeout=10, params={
            "action": "query", "prop": "extracts", "explaintext": 1,
            "titles": word, "format": "json", "formatversion": 2,
        }).json()
        page = res["query"]["pages"][0]
    except (requests.RequestException, ValueError, KeyError, IndexError):
        return None
    if page.get("missing"):
        return None
    m = re.search(r"^== English ==\n(.*?)(?=^== [^=]|\Z)", page.get("extract", ""), re.S | re.M)
    return m.group(1).strip() if m else None


def ipa_from_wiktionary(section: str) -> str | None:
    """米音の /…/ を優先し、なければ最初の /…/ を返す（[…] の精密表記は使わない）"""
    lines = [l for l in section.splitlines() if "IPA" in l]
    for line in sorted(lines, key=lambda l: "General American" not in l):
        m = re.search(r"/([^/]+)/", line)
        if m:
            return m.group(1).strip()
    return None


def wiktionary_english_words(words: list[str]) -> set[str]:
    """Wiktionaryに英単語として載っている語だけを返す（品詞ファミリー・仲間のでっち上げ対策）。
    小文字の英字だけの語に絞るのは、言語名（Ossetian 等）や外国語形を落とすため。取得失敗時は全部通す"""
    words = [w for w in dict.fromkeys(words) if re.fullmatch(r"[a-z][a-z \-]*", w)][:40]
    if not words:
        return set()
    try:
        res = requests.get(WIKTIONARY_API, headers=WIKTIONARY_HEADERS, timeout=10, params={
            "action": "query", "prop": "categories", "titles": "|".join(words), "cllimit": "max",
            "clcategories": "Category:English lemmas|Category:English non-lemma forms",
            "format": "json", "formatversion": 2,
        }).json()
        return {p["title"] for p in res["query"]["pages"] if p.get("categories")}
    except (requests.RequestException, ValueError, KeyError):
        return set(words)


def svl_level_of(word: str) -> str | None:
    """SVL12000 に収録されていればそのレベル（例: "Lv07"）を返す。なければ None"""
    card_ids = anki_request("findCards", query=f'deck:"{SVL_DECK}" "Word:{word}"')
    if not card_ids:
        return None
    deck = anki_request("cardsInfo", cards=card_ids[:1])[0]["deckName"]  # SVL12000::Lv07::03
    m = re.search(r"::(Lv\d+)", deck)
    return m.group(1) if m else SVL_DECK


def is_in_deck(deck: str, word: str) -> bool:
    note_ids = anki_request("findNotes", query=f'deck:"{deck}" "Word:{word}"')
    return len(note_ids) > 0


# ---------- 1. 解説のスレッド返信 ----------

def build_word_explanation(word: str) -> str:
    """単語・熟語の解説: 意味 / 語源 / 品詞ファミリー / 発音（母音ガイド）"""
    section = wiktionary_english_section(word)
    reference = section[:WIKTIONARY_MAX_CHARS] if section else "（辞書にこの見出しはありません）"
    data = {}
    last_error = "応答に意味(meaning)が入っていない"
    for _ in range(3):  # 意味が空・語源に非ラテン文字が残ったときはやり直す
        try:
            data = json.loads(ollama_generate(WORD_PROMPT_TEMPLATE.format(word=word, reference=reference),
                                          json_format=WORD_SCHEMA, temperature=0.2))  # 低めにして出力のぶれを抑える
        except (json.JSONDecodeError, httpx.HTTPError) as e:
            data = {}
            last_error = str(e)
        if isinstance(data, dict) and data.get("meaning") \
                and not NON_LATIN_SCRIPT.search(str(data.get("etymology") or "")):
            break
    if not isinstance(data, dict):
        data = {}
    if not data.get("meaning"):
        # 意味のない解説を投稿して黙るより、失敗として #エラー に知らせる（12/11: Ollama更新でモデルが
        # 読めなくなり、発音だけの返信が出続けた）。返信済み位置は進めないので、復旧後に自動で返信し直す
        raise RuntimeError(f"「{word}」の解説をAIで作れませんでした（Ollama/{OLLAMA_MODEL}）: {last_error[:200]}")
    if NON_LATIN_SCRIPT.search(str(data.get("etymology") or "")):
        data["etymology"] = ""  # やり直しても読めない文字が残るなら出さない（「見つからなかった」扱い）

    ipa = (ipa_from_wiktionary(section) if section else None) or str(data.get("ipa") or "").strip("/ ")
    lines = [f"*{word}*" + (f"  /{ipa}/" if ipa else "")]
    if data.get("meaning"):
        lines.append(str(data["meaning"]))

    # 語源: 辞書に Etymology がない場合はモデルに推測させず、その旨だけ伝える
    has_etymology = bool(section and "Etymology" in section and data.get("etymology"))
    cognates = [c.strip() for c in data.get("cognates") or [] if isinstance(c, str) and c.strip().lower() != word]
    family = [f for f in data.get("family") or []
              if isinstance(f, dict) and f.get("word") and str(f["word"]).strip().lower() != word]
    english = wiktionary_english_words(cognates + [str(f["word"]).strip() for f in family])
    cognates = [c for c in cognates if c in english]
    family = [f for f in family if str(f["word"]).strip() in english]

    lines.append("")
    if has_etymology:
        lines.append(f"🧩 *語源*: {data['etymology']}")
        if cognates:
            lines.append(f"　仲間: {', '.join(cognates[:4])}")
    else:
        lines.append("🧩 *語源*: 辞書に語源が見つからなかったよ")
    if family:
        lines.append("")
        lines.append("🔀 *品詞ファミリー*: " + " / ".join(f"{f['word']}（{f.get('pos', '?')}）" for f in family))

    vowels = vowels_in_ipa(ipa) if ipa else []
    if vowels:
        guide = dict(VOWEL_GUIDE)
        lines.append("")
        lines.append("👄 *母音の発音*")
        lines.extend(f"　/{v}/ … {guide[v]}" for v in vowels)

    return "\n".join(lines).strip()


def build_reply(text: str, anki_up: bool) -> str:
    word = extract_word(text)
    if word:
        reply = build_word_explanation(word)
    else:
        reply = ollama_generate(SENTENCE_PROMPT_TEMPLATE.format(text=text)).strip()
        if not reply:
            raise RuntimeError(f"文章の解説が空でした（Ollama/{OLLAMA_MODEL}）: {text[:40]!r}")
    # モデルはMarkdownの **太字** で返しがちだが、Slackの太字は *一重* なので変換する
    reply = re.sub(r"\*\*(.+?)\*\*", r"*\1*", reply)
    if word and anki_up:
        try:
            svl_level = svl_level_of(word)
            if is_in_deck(ESSENTIAL_DECK, word):
                reply += "\n\n✅ この単語は *4000 Essential English Words* に収録済みだよ"
            elif svl_level:
                reply += f"\n\n✅ この単語は *SVL12000* の *{svl_level}* に収録済みだよ"
            elif is_in_deck(TARGET_DECK, word):
                reply += "\n\n🃏 この単語は *Wild Words* にカード化済みだよ"
            else:
                reply += "\n\n🆕 *4000 Essential・SVL どちらにも未収録* — 単語の投稿（スレッドの大元のメッセージ）に 📌 を付けると *Wild Words* デッキにカード化するよ"
        except RuntimeError:
            pass  # 判定はおまけなので、失敗しても返信自体は届ける
    return reply


def process_new_messages(token: str, state: dict, messages: list[dict], bot_user_id: str, anki_up: bool) -> int:
    replied = 0
    last_ts = float(state["last_ts"])
    for m in sorted(messages, key=lambda m: float(m["ts"])):
        if float(m["ts"]) <= last_ts:
            continue
        if m.get("type") != "message" or m.get("subtype") or m.get("bot_id"):
            continue
        if m.get("user") == bot_user_id:
            continue
        if m.get("thread_ts") and m["thread_ts"] != m["ts"]:
            continue  # スレッド内の返信には反応しない
        text = (m.get("text") or "").strip()
        if not text:
            continue

        reply = build_reply(text, anki_up)
        slack_api(token, "chat.postMessage", channel=ENGLISH_CHANNEL_ID, text=reply, thread_ts=m["ts"])
        print(f"返信: {text[:40]!r} への解説を投稿")
        replied += 1
        state["last_ts"] = m["ts"]
        save_state(state)  # 1件ごとに保存（途中で死んでも二重返信しない）
    return replied


# ---------- 2. 📌 → Wild Words カード化 ----------

def tts_to_media(text: str, filename: str) -> str:
    """edge-ttsでmp3を作り、Ankiのメディアフォルダに登録してファイル名を返す"""
    with tempfile.TemporaryDirectory() as tmp:
        mp3_path = Path(tmp) / filename
        subprocess.run(
            [EDGE_TTS_BIN, "--voice", TTS_VOICE, "--text", text, "--write-media", str(mp3_path)],
            check=True, capture_output=True, timeout=60,
        )
        anki_request("storeMediaFile", filename=filename, path=str(mp3_path))
    return filename


def generate_card_fields(word: str) -> dict:
    raw = ollama_generate(CARD_PROMPT_TEMPLATE.format(word=word), json_format=True)
    data = json.loads(raw)
    if not all(data.get(k) for k in ("meaning", "example", "ipa")):
        raise RuntimeError(f"カード生成の応答が不完全: {raw}")
    return data


def create_wild_words_card(word: str) -> dict:
    fields = generate_card_fields(word)
    plain_meaning = re.sub(r"<[^>]+>", "", fields["meaning"])
    plain_example = re.sub(r"<[^>]+>", "", fields["example"])

    slug = re.sub(r"[^a-z0-9]+", "_", word.lower()).strip("_")
    sound = tts_to_media(word, f"wildwords_{slug}.mp3")
    sound_meaning = tts_to_media(plain_meaning, f"wildwords_{slug}_meaning.mp3")
    sound_example = tts_to_media(plain_example, f"wildwords_{slug}_example.mp3")

    anki_request("createDeck", deck=TARGET_DECK)  # 既存なら何もしない
    anki_request("addNote", note={
        "deckName": TARGET_DECK,
        "modelName": ANKI_MODEL_NAME,
        "fields": {
            "Word": word,
            "Image": "",  # イラストだけは自動で埋められない（空欄 or あとで手貼り）
            "Sound": f"[sound:{sound}]",
            "Sound_Meaning": f"[sound:{sound_meaning}]",
            "Sound_Example": f"[sound:{sound_example}]",
            "Meaning": fields["meaning"],
            "Example": fields["example"],
            "IPA": fields["ipa"],
        },
        "tags": ["wild-words"],
    })
    return fields


def process_pins(token: str, state: dict, messages: list[dict], anki_up: bool) -> int:
    carded = 0
    for m in sorted(messages, key=lambda m: float(m["ts"])):
        if not any(r["name"] == PIN_REACTION for r in m.get("reactions", [])):
            continue
        if m["ts"] in state["carded"] or m["ts"] in state["pin_skipped"]:
            continue

        text = (m.get("text") or "").strip()
        word = extract_word(text)
        if word is None:
            # 文章への📌はどの単語か特定できないので、一度だけ案内して以後は無視
            slack_api(token, "chat.postMessage", channel=ENGLISH_CHANNEL_ID,
                      text="📌はカード化の合図だけど、この投稿からは単語を特定できなかったよ。"
                           "カード化したい単語だけを単独で投稿して📌を付けてね",
                      thread_ts=m["ts"])
            state["pin_skipped"].append(m["ts"])
            save_state(state)
            continue

        if not anki_up:
            print(f"📌検出（{word}）: Anki未起動のため次回に持ち越し")
            continue  # 記録しない＝次回リトライ

        if is_in_deck(TARGET_DECK, word):
            slack_api(token, "chat.postMessage", channel=ENGLISH_CHANNEL_ID,
                      text=f"🃏 *{word}* はすでに *Wild Words* にあるよ", thread_ts=m["ts"])
            state["carded"][m["ts"]] = word
            save_state(state)
            continue

        fields = create_wild_words_card(word)
        slack_api(token, "chat.postMessage", channel=ENGLISH_CHANNEL_ID,
                  text=(f"🃏 *Wild Words* に追加したよ！\n"
                        f"*{word}* /{fields['ipa']}/\n"
                        f"Meaning: {re.sub(r'<[^>]+>', '', fields['meaning'])}\n"
                        f"Example: {re.sub(r'<[^>]+>', '', fields['example'])}"),
                  thread_ts=m["ts"])
        print(f"カード化: {word}")
        state["carded"][m["ts"]] = word
        save_state(state)
        carded += 1
    return carded


# ---------- エラー通知（6時間に1回まで） ----------

def notify_error_rate_limited(state: dict, message: str):
    now = time.time()
    if now - state.get("last_error_notify", 0) < ERROR_NOTIFY_INTERVAL_SEC:
        return
    try:
        token = load_slack_token()
        slack_api(token, "chat.postMessage", channel=ERROR_CHANNEL_ID,
                  text=f":rotating_light: 英語アシスタント失敗: {message[:300]}\n（同種の通知は6時間に1回だけ送るよ）")
        state["last_error_notify"] = now
        save_state(state)
    except Exception:
        print("!!! エラー通知の送信にも失敗しました")


# ---------- main ----------

def acquire_lock() -> bool:
    if LOCK_FILE.exists():
        try:
            os.kill(int(LOCK_FILE.read_text().strip()), 0)
            return False  # 前回の実行がまだ生きている
        except (ProcessLookupError, ValueError, PermissionError):
            pass  # 死んだプロセスのロックなので奪う
    LOCK_FILE.write_text(str(os.getpid()))
    return True


def main() -> int:
    if not acquire_lock():
        print("前回の実行が動作中のためスキップ")
        return 0
    state = load_state()
    try:
        token = load_slack_token()
        bot_user_id = slack_api(token, "auth.test")["user_id"]
        history = slack_api(token, "conversations.history", channel=ENGLISH_CHANNEL_ID, limit=100)
        messages = history.get("messages", [])
        anki_up = anki_is_up()

        replied = process_new_messages(token, state, messages, bot_user_id, anki_up)
        carded = process_pins(token, state, messages, anki_up)
        # 毎分実行なので、何もなかった回はログを汚さない（動きがあった回だけ記録する）
        if replied or carded:
            print(f"完了: 返信 {replied} 件 / カード化 {carded} 件（Anki {'起動中' if anki_up else '未起動'}）")
        return 0
    except Exception as e:
        traceback.print_exc()
        notify_error_rate_limited(state, str(e))
        return 1
    finally:
        LOCK_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
