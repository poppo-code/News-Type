import os
import re
import json
import time
import datetime
import feedparser
from pydantic import BaseModel
from google import genai
from google.genai import types

# ==============================================================================
# 1. 設定（取得するRSSフィードと保存先）
# ==============================================================================
RSS_FEEDS = [
    ("経済・ビジネス", "https://www3.nhk.or.jp/rss/news/cat5.xml"),
    ("テクノロジー・AI", "https://www3.nhk.or.jp/rss/news/cat3.xml"),
    ("国際・政治", "https://www3.nhk.or.jp/rss/news/cat6.xml"),
    ("社会・環境", "https://www3.nhk.or.jp/rss/news/cat1.xml"),
]

OUTPUT_FILE = "news_data.json"
PRIMARY_MODEL = "gemini-4-hydrogen"
BACKUP_MODEL = "gemini-3.5-flash-lite"


# ==============================================================================
# 2. JSON崩れを100%防ぐための厳密なスキーマ定義（Structured Outputs）
# ==============================================================================
class JpNormalItem(BaseModel):
    kanji: str
    hiragana: str
    explanation: str


class JpQuizItem(BaseModel):
    maskedSentence: str
    fullSentenceKanji: str
    fullSentenceHiragana: str
    clue: str
    answerKanji: str
    answerHiragana: str
    explanation: str


class EnNormalItem(BaseModel):
    text: str
    jaTranslation: str
    vocabNote: str


class TypingQuestionItem(BaseModel):
    id: str
    category: str
    date: str
    jpNormal: JpNormalItem
    jpQuiz: JpQuizItem
    enNormal: EnNormalItem


def fetch_headlines_for_category(category: str, url: str, limit: int = 8):
    """指定ジャンルのNHK RSSフィードから最新ニュースを取得する"""
    articles = []
    try:
        feed = feedparser.parse(url)
        for entry in feed.entries[:limit]:
            articles.append({
                "title": entry.get("title", ""),
                "summary": entry.get("summary", ""),
            })
    except Exception as e:
        print(f"[WARN] RSS取得失敗 ({category}): {e}")
    return articles


def katakana_to_hiragana(text: str) -> str:
    """カタカナをひらがなに正規化し、不要な空白やカギ括弧を除去する"""
    if not text:
        return ""
    zen_to_han = str.maketrans(
        "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
        "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    )
    text = text.translate(zen_to_han)
    result = []
    for ch in text:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:
            result.append(chr(code - 0x60))
        else:
            result.append(ch)
    cleaned = "".join(result)
    cleaned = re.sub(r"[「」『』\s　]", "", cleaned)
    return cleaned


def is_valid_hiragana_reading(text: str) -> bool:
    """読み仮名に漢字や未変換の英数字が残っていないか厳格チェックする"""
    if not text:
        return False
    return bool(re.fullmatch(r"[ぁ-んー、。・！？]+", text))


def call_gemini_with_retry(client: genai.Client, prompt: str):
    """503混雑エラー時に自動リトライ＆バックアップモデルへ切り替える堅牢な呼び出し"""
    attempts = [
        (PRIMARY_MODEL, 10),
        (PRIMARY_MODEL, 20),
        (BACKUP_MODEL, 0),
    ]
    last_err = None
    for idx, (model_name, wait_sec) in enumerate(attempts):
        try:
            print(f"  -> APIリクエスト ({idx+1}/{len(attempts)}): {model_name}")
            return client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=list[TypingQuestionItem],
                    temperature=0.2,
                    max_output_tokens=8192,
                ),
            )
        except Exception as e:
            last_err = e
            print(f"  [WARN] {model_name} 失敗: {e}")
            if wait_sec > 0:
                print(f"  -> {wait_sec}秒待機して再試行します...")
                time.sleep(wait_sec)
    raise last_err


def generate_category_questions(client: genai.Client, category: str, articles: list, today_str: str):
    """1ジャンル分（5問）を安全・確実に生成する"""
    prompt = f"""
あなたはプロの日本語校正者兼・時事ニュースタイピングアプリの作問AIです。
以下の「{category}」ジャンルの最新ニュース一覧から、タイピング練習と時事勉強に最適な**5問**を作成してください。

【絶対厳守ルール（ふりがな・ローマ字ズレ防止）】
1. 必ず **5問** 作成し、`category` はすべて "{category}"、`date` は "{today_str}" にすること。
2. `jpNormal.hiragana` と `jpQuiz.fullSentenceHiragana` と `jpQuiz.answerHiragana` は、**100%純粋なひらがな（と長音「ー」、句読点「、。」）のみ**で書くこと。
   - **数字は必ず読み方のひらがなに展開すること**（例：`10%` → `じゅっぱーせんと`、`2026年` → `にせんにじゅうろくねん`、`3社` → `さんしゃ`）。
   - **アルファベット・略語も必ず発音通りのひらがなに展開すること**（例：`AI` → `えーあい`、`GDP` → `じーでぃーぴー`、`IT` → `あいてぃー`、`EV` → `いーぶい`）。
   - **漢字・半角英数字・全角英数字・スペース・カギ括弧「」は1文字も残さないこと。**
   - 文脈に即した正しい読み仮名にすること（例：「行う」→「おこなう」、「日本」→「にほん」）。
3. `jpQuiz.maskedSentence` は重要キーワード1箇所だけを `[ ？ ]` に置き換えた文にすること。
4. `jpQuiz.fullSentenceHiragana` の中に、必ず `jpQuiz.answerHiragana` が完全一致の文字列として含まれていること。
5. `enNormal.text` は自然な英語ニュース要約1文（60〜110文字程度）、`enNormal.jaTranslation` はその日本語訳にすること。

【元ニュース一覧（{category}）】
{json.dumps(articles, ensure_ascii=False, indent=2)}
"""

    response = call_gemini_with_retry(client, prompt)
    raw_questions = json.loads(response.text)
    validated = []

    for idx, item in enumerate(raw_questions):
        try:
            jp_norm_hira = katakana_to_hiragana(item["jpNormal"]["hiragana"])
            jp_quiz_full_hira = katakana_to_hiragana(item["jpQuiz"]["fullSentenceHiragana"])
            jp_quiz_ans_hira = katakana_to_hiragana(item["jpQuiz"]["answerHiragana"])

            if not (is_valid_hiragana_reading(jp_norm_hira)
                    and is_valid_hiragana_reading(jp_quiz_full_hira)
                    and is_valid_hiragana_reading(jp_quiz_ans_hira)):
                print(f"[SKIP] ({category} #{idx+1}) 読み仮名に不正文字あり: {jp_norm_hira}")
                continue

            if jp_quiz_ans_hira not in jp_quiz_full_hira:
                print(f"[SKIP] ({category} #{idx+1}) クイズの答えひらがな不一致")
                continue

            item["id"] = f"auto-{today_str}-{category}-{idx+1}"
            item["category"] = category
            item["date"] = today_str
            item["jpNormal"]["hiragana"] = jp_norm_hira
            item["jpQuiz"]["fullSentenceHiragana"] = jp_quiz_full_hira
            item["jpQuiz"]["answerHiragana"] = jp_quiz_ans_hira
            validated.append(item)
        except Exception as e:
            print(f"[SKIP] ({category} #{idx+1}) 検証エラー: {e}")

    return validated


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("環境変数 GEMINI_API_KEY が設定されていません。")

    client = genai.Client(api_key=api_key)
    today_str = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=9))
    ).strftime("%Y.%m.%d")

    all_validated_questions = []

    for category, url in RSS_FEEDS:
        print(f"--- [{category}] のニュースを取得＆作問中 ---")
        articles = fetch_headlines_for_category(category, url, limit=8)
        if not articles:
            print(f"[WARN] [{category}] の記事が0件のためスキップ")
            continue

        items = generate_category_questions(client, category, articles, today_str)
        print(f" -> [{category}] 検証済み {len(items)}問 作成完了！")
        all_validated_questions.extend(items)
        time.sleep(3)

    if not all_validated_questions:
        raise RuntimeError("有効な問題が1件も生成できなかったため保存を中止しました。")

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(all_validated_questions, f, ensure_ascii=False, indent=2)

    print(f"=== 全完了！ 合計 {len(all_validated_questions)}問 で {OUTPUT_FILE} を更新しました ===")


if __name__ == "__main__":
    main()
