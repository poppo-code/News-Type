import os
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
MAX_KEEP_ITEMS = 30  # JSONに保持する最大問題数（古いものから自動削除）


def fetch_latest_headlines(per_category=2):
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


def generate_typing_questions(articles):
    """Gemini APIを使って、取得したニュースをタイピング3モード用のJSONに変換する"""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("環境変数 GEMINI_API_KEY が設定されていません。")

    client = genai.Client(api_key=api_key)
    today_str = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=9))
    ).strftime("%Y.%m.%d")

    prompt = f"""
あなたは時事ニュース学習タイピングアプリの作問AIです。
以下の最新ニュース一覧から、タイピング練習と時事勉強に最適な5問を作成し、指定のJSON配列フォーマットのみで出力してください。

【厳守ルール】
1. jpNormal.hiragana と jpQuiz.fullSentenceHiragana と jpQuiz.answerHiragana は、必ず「ひらがな・カタカナ（長音ー）・句読点（、。）・半角英数字」のみで構成し、漢字・スペース・カギ括弧「」は絶対に含めないこと。
2. jpQuiz.maskedSentence は重要キーワード1箇所だけを `[ ？ ]` に置き換えた文にすること（カギ括弧「」は使わない）。
3. jpQuiz.fullSentenceKanji は `[ ？ ]` に answerKanji を当てはめた完全な文にすること。
4. jpQuiz.fullSentenceHiragana の中に、必ず jpQuiz.answerHiragana がそのままの文字列で含まれていること。
5. enNormal.text は自然な英語ニュース要約1文（60〜110文字程度）、enNormal.jaTranslation はその自然な日本語訳にすること。
6. category は必ず「経済・ビジネス」「テクノロジー・AI」「国際・政治」「社会・環境」のいずれかにすること。
7. date は "{today_str}" にすること。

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

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.4,
        ),
    )

    new_questions = json.loads(response.text)
    if not isinstance(new_questions, list):
        raise ValueError("Geminiの応答がJSON配列ではありませんでした。")
    return new_questions


def main():
    print("1. 最新ニュースRSSを取得中...")
    articles = fetch_latest_headlines(per_category=2)
    if not articles:
        print("記事が取得できなかったため終了します。")
        return

    print(f"2. {len(articles)}件の記事からGeminiで問題生成中...")
    new_items = generate_typing_questions(articles)

    # 既存の news_data.json があれば読み込んで先頭に新しい問題を追加
    existing_items = []
    if os.path.exists(OUTPUT_FILE):
        try:
            with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
                existing_items = json.load(f)
        except Exception:
            existing_items = []

    merged = (new_items + existing_items)[:MAX_KEEP_ITEMS]

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)

    print(f"3. 完了！ {len(new_items)}問を追加し、計{len(merged)}問を {OUTPUT_FILE} に保存しました。")


if __name__ == "__main__":
    main()
