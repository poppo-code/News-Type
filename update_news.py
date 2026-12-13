import os
import re
import json
import datetime
import feedparser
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

# あなたのプランで最高性能の最新モデル（gemini-4-hydrogen）を使用
MODEL_NAME = "gemini-4-hydrogen"


def fetch_latest_headlines(per_category=7):
    """NHKのRSSフィードから最新ニュースの見出しと概要を取得する"""
    articles = []
    for category, url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:per_category]:
                articles.append({
                    "category": category,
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


def generate_typing_questions(articles):
    """Gemini 4 Hydrogen で20問（4ジャンル×5問）を高精度に生成する"""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("環境変数 GEMINI_API_KEY が設定されていません。")

    client = genai.Client(api_key=api_key)
    today_str = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=9))
    ).strftime("%Y.%m.%d")

    prompt = f"""
あなたはプロの日本語校正者兼・時事ニュースタイピングアプリの作問AIです。
以下の最新ニュース一覧から、タイピング練習と時事勉強に最適な**20問（4ジャンル×各5問）**を作成し、指定のJSON配列フォーマットのみで出力してください。

【最優先・絶対厳守ルール（ふりがな・ローマ字ズレ防止）】
1. 4ジャンル（「経済・ビジネス」「テクノロジー・AI」「国際・政治」「社会・環境」）からそれぞれ5問ずつ、合計20問作成すること。
2. `jpNormal.hiragana` と `jpQuiz.fullSentenceHiragana` と `jpQuiz.answerHiragana` は、**100%純粋なひらがな（と長音「ー」、句読点「、。」）のみ**で書くこと。
   - **数字は必ず読み方のひらがなに展開すること**（例：`10%` → `じゅっぱーせんと`、`2026年` → `にせんにじゅうろくねん`、`3社` → `さんしゃ`）。
   - **アルファベット・略語も必ず発音通りのひらがなに展開すること**（例：`AI` → `えーあい`、`GDP` → `じーでぃーぴー`、`IT` → `あいてぃー`、`EV` → `いーぶい`）。
   - **漢字・半角英数字・全角英数字・スペース・カギ括弧「」は1文字も残さないこと。**
   - 文脈に即した正しい読み仮名にすること（例：「行う」→「おこなう」、「市場」→「しじょう」または「いちば」、「日本」→「にほん」）。
3. `jpQuiz.maskedSentence` は重要キーワード1箇所だけを `[ ？ ]` に置き換えた文にすること（カギ括弧「」は使わない）。
4. `jpQuiz.fullSentenceHiragana` の中に、必ず `jpQuiz.answerHiragana` が完全一致の文字列として含まれていること。
5. `enNormal.text` は自然な英語ニュース要約1文（60〜110文字程度）、`enNormal.jaTranslation` はその自然な日本語訳にすること。
6. `date` は "{today_str}" にすること。

【元ニュース一覧】
{json.dumps(articles, ensure_ascii=False, indent=2)}

【出力JSONフォーマット例】
[
  {{
    "id": "auto-{today_str}-1",
    "category": "経済・ビジネス",
    "date": "{today_str}",
    "jpNormal": {{
      "kanji": "日銀が政策金利の引き上げを議論し、企業の賃上げ持続性が焦点となっている。",
      "hiragana": "にちぎんがせいさくきんりのひきあげをぎろんし、きぎょうのちんあげじぞくせいがしょうてんとなっている。",
      "explanation": "金融正常化に向け、春闘での継続的な賃上げと物価目標の安定達成が注目されています。"
    }},
    "jpQuiz": {{
      "maskedSentence": "中央銀行が景気や物価を安定させるために誘導する短期金利の目標を[ ？ ]と呼ぶ。",
      "fullSentenceKanji": "中央銀行が景気や物価を安定させるために誘導する短期金利の目標を政策金利と呼ぶ。",
      "fullSentenceHiragana": "ちゅうおうぎんこうがけいきやぶっかをあんていさせるためにゆうどうするたんききんりのもくひょうをせいさくきんりとよぶ。",
      "clue": "ヒント：日銀の金融政策決定会合で引き上げや維持が議論される最重要指標（漢字4文字）。",
      "answerKanji": "政策金利",
      "answerHiragana": "せいさくきんり",
      "explanation": "政策金利が上がると住宅ローンや企業の借入金利が上昇し、インフレ抑制に働きます。"
    }},
    "enNormal": {{
      "text": "Central banks are closely watching wage growth before adjusting benchmark interest rates.",
      "jaTranslation": "中央銀行は政策金利を調整する前に、賃金の伸びを注意深く見守っている。",
      "vocabNote": "central bank = 中央銀行 / benchmark interest rate = 政策金利"
    }}
  }}
]
"""

    print(f"モデル [{MODEL_NAME}] で作問を実行中...")
    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.2,
            max_output_tokens=16384,
        ),
    )

    raw_questions = json.loads(response.text)
    if not isinstance(raw_questions, list) or len(raw_questions) == 0:
        raise RuntimeError("JSON配列が空でした。")

    print(f"モデル [{MODEL_NAME}] で {len(raw_questions)}問 の生成に成功！")

    validated_questions = []
    for idx, item in enumerate(raw_questions):
        try:
            jp_norm_hira = katakana_to_hiragana(item["jpNormal"]["hiragana"])
            jp_quiz_full_hira = katakana_to_hiragana(item["jpQuiz"]["fullSentenceHiragana"])
            jp_quiz_ans_hira = katakana_to_hiragana(item["jpQuiz"]["answerHiragana"])

            if not (is_valid_hiragana_reading(jp_norm_hira)
                    and is_valid_hiragana_reading(jp_quiz_full_hira)
                    and is_valid_hiragana_reading(jp_quiz_ans_hira)):
                print(f"[SKIP] #{idx+1} 読み仮名に不正文字が残っていたため除外: {jp_norm_hira}")
                continue

            if jp_quiz_ans_hira not in jp_quiz_full_hira:
                print(f"[SKIP] #{idx+1} クイズの答えひらがなが全文と一致しないため除外")
                continue

            item["jpNormal"]["hiragana"] = jp_norm_hira
            item["jpQuiz"]["fullSentenceHiragana"] = jp_quiz_full_hira
            item["jpQuiz"]["answerHiragana"] = jp_quiz_ans_hira
            validated_questions.append(item)
        except Exception as e:
            print(f"[SKIP] #{idx+1} フォーマット検証エラー: {e}")

    return validated_questions


def main():
    print("1. 最新ニュースRSSを取得中...")
    articles = fetch_latest_headlines(per_category=7)
    if not articles:
        print("記事が取得できなかったため終了します。")
        return

    print(f"2. {len(articles)}件の記事から {MODEL_NAME} で20問を生成中...")
    new_items = generate_typing_questions(articles)

    if not new_items:
        raise RuntimeError("有効な問題が0件だったため保存を中止しました。")

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(new_items, f, ensure_ascii=False, indent=2)

    print(f"3. 完了！ 検証済みの最新 {len(new_items)}問 で {OUTPUT_FILE} を更新しました。")


if __name__ == "__main__":
    main()
