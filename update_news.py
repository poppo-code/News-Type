"""ニュースタイピング問題の毎日生成（一次情報ソース版）。

ソースは省庁の報道発表と Global Voices 日本語のみを使う。
民間ニュースRSSは利用条件（個人利用のみ・再配布不可）のため使わない。

- 省庁：公共データ利用規約 PDL1.0（出典＋「加工してAIで作成」の表示必須、
写真・ロゴは使わない）
- Global Voices 日本語：CC BY 3.0（元記事リンク＋著者名＋翻訳者名＋変更表示）
- 農水省・総務省のRSS自体の利用条件は未確認。
問題があれば SOURCES の enabled を
False にするだけで外せる。

1日4問（各ジャンル1問）を生成し、news_data.json には直近7日分を残す
（ジャンル絞り込みでも複数問出るようにするため）。
直近10日の未使用記事プールから選び、使ったURLは used_urls.json に記録。
記事ごとに常に2問作り、余りは stock.json へ。検証で全滅したら
次の候補記事を試す（ジャンルごとに最大3記事）。
ジャンルが足りない日は stock.json から出し、それもなければ欠番にする。

問題の date は記事の発表日、delivered は生成（出題）日。
年末年始などに備える一括生成は --stock-up（国際枠優先）。
"""

import argparse
import datetime
import hashlib
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

import feedparser
from pydantic import BaseModel
from google import genai
from google.genai import types

# ==============================================================================
# 1. 設定
# ==============================================================================
OUTPUT_FILE = "news_data.json"
USED_URLS_FILE = "used_urls.json"
STOCK_FILE = "stock.json"
PRIMARY_MODEL = "gemini-4-hydrogen"
BACKUP_MODEL = "gemini-3.5-flash-lite"

USER_AGENT = (
"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
)
POOL_DAYS = 10 # 直近何日分の未使用記事をプールにするか
KEEP_DAYS = 7 # news_data.json に残す日数（delivered基準）
USED_KEEP_DAYS = 60 # used_urls.json の保持期間
MIN_BODY_CHARS = 200 # 材料本文の最低文字数（これ未満はスキップ）
MAX_BODY_CHARS = 3000 # プロンプトに入れる本文の上限
QUESTIONS_PER_ARTICLE = 2 # 常に2問作り、余りはストックへ
MAX_ARTICLES_PER_CATEGORY = 3 # 検証全滅時に試す候補記事の上限
BODY_FETCH_LIMIT = 60 # 本文を取得するプール記事の上限（新しい順＋国際系）
STOCK_UP_ARTICLES_PER_CATEGORY = 4 # --stock-up で1ジャンルあたり試す記事数

CATEGORIES = ["経済・ビジネス", "テクノロジー・AI", "国際・政治", "社会・環境"]
# ストック一括生成の優先順（国際枠が一番薄いため先に確保する）
STOCK_UP_ORDER = ["国際・政治", "経済・ビジネス", "テクノロジー・AI", "社会・環境"]

# ソース設定一覧。1つ外しても・失敗しても全体は止まらない。
# kind: "rss"（新着検知→リンク先本文取得）/ "html_list"（一覧HTMLから抽出）
# / "rss_fulltext"（RSS内に本文全文入り）
# hint: 内容分類で迷ったときの既定ジャンル（Noneなら分類のみ）
SOURCES = [
{
"name": "経済産業省",
"kind": "html_list",
"url": "https://www.meti.go.jp/press/index.html",
"enabled": True,
"hint": "経済・ビジネス",
"license": "PDL1.0",
},
{
"name": "金融庁",
"kind": "rss",
"url": "https://www.fsa.go.jp/fsaNewsListAll_rss2.xml",
"enabled": True,
"hint": "経済・ビジネス",
"license": "PDL1.0",
},
{
"name": "デジタル庁",
"kind": "rss",
"url": "https://www.digital.go.jp/rss/news.xml",
"enabled": True,
"hint": "テクノロジー・AI",
"license": "PDL1.0",
},
{
# 総務省RSS自体の利用条件は未確認。
# 本文がPDFの記事は抽出できないためスキップする。
"name": "総務省",
"kind": "rss",
"url": "https://www.soumu.go.jp/news.rdf",
"enabled": True,
"hint": "テクノロジー・AI",
"license": "PDL1.0",
},
{
"name": "国土交通省",
"kind": "rss",
"url": "https://www.mlit.go.jp/pressrelease.rdf",
"enabled": True,
"hint": "社会・環境",
"license": "PDL1.0",
},
{
# 農水省RSS自体の利用条件は未確認。
"name": "農林水産省",
"kind": "rss",
"url": "https://www.maff.go.jp/rss.xml",
"enabled": True,
"hint": "社会・環境",
"license": "PDL1.0",
},
{
# CC BY 3.0。更新は週1本前後で鮮度は低いため補助枠。
# 定期利用は編集部への連絡が推奨されている（必須かは未確認）。
"name": "Global Voices 日本語",
"kind": "rss_fulltext",
"url": "https://jp.globalvoices.org/feed/",
"enabled": True,
"hint": "国際・政治",
"license": "CC BY 3.0",
},
]

# タイトル除外フィルタ（問題に向かない定型発表）
EXCLUDE_TITLE_KEYWORDS = [
"会議の開催", "開催について", "開催案内", "委員会の開催", "審議会",
"公募", "募集について", "入札", "調達", "表敬", "表彰", "受賞",
"リコール", "回収について", "人事異動", "職員の懲戒", "省人事", "庁人事",
"鳥インフルエンザ", "豚熱", "アフリカ豚熱", # 防疫定型
"を更新しました", "ホームページの更新",
]

# ジャンル分類キーワード（タイトル×3＋本文でスコアリング）
CATEGORY_KEYWORDS = {
"経済・ビジネス": [
"経済", "企業", "産業", "投資", "金融", "銀行", "証券", "保険",
"価格", "物価", "賃金", "雇用", "中小企業", "スタートアップ",
"貿易", "輸出", "輸入", "市場", "株価", "税制", "予算",
],
"テクノロジー・AI": [
"AI", "人工知能", "デジタル", "データ", "サイバー", "通信",
"半導体", "ロボット", "ドローン", "自動運転", "システム",
"ソフトウェア", "インターネット", "マイナンバー", "オンライン",
],
"国際・政治": [
"国際", "外交", "外務", "首脳", "大臣会合", "G7", "G20", "ASEAN",
"EU", "国連", "COP", "EPA", "協定", "条約", "海外", "外国",
"日米", "日中", "日韓", "日EU", "二国間", "多国間", "閣僚会合",
],
"社会・環境": [
"環境", "防災", "災害", "地震", "気候", "脱炭素", "GX", "エネルギー",
"交通", "鉄道", "道路", "住宅", "農業", "漁業", "食品", "健康",
"医療", "教育", "子育て", "地域", "インフラ", "安全",
],
}


# ==============================================================================
# 2. スキーマ定義（Structured Outputs）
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


# ==============================================================================
# 3. 取得（RSS新着検知 → リンク先本文抽出）
# ==============================================================================
def http_get(url: str, timeout: int = 30) -> tuple[bytes, str]:
    """URLを取得して (本文バイト列, Content-Type) を返す。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read(), res.headers.get_content_type()


def strip_html(text: str) -> str:
    if not text:
        return ""
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


class _TextExtractor(HTMLParser):
    """HTMLから本文らしいテキストだけを抜く簡易抽出器。"""

    SKIP_TAGS = {"script", "style", "nav", "header", "footer", "form", "noscript"}
    BLOCK_TAGS = {"p", "li", "td", "th", "h1", "h2", "h3", "h4", "div", "br"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self.parts.append(text)


def extract_body_text(html_bytes: bytes) -> str:
    """HTMLバイト列から本文テキストを抽出する。文字コードは自動判定寄り。"""
    for enc in ("utf-8", "shift_jis", "euc_jp"):
        try:
            text = html_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = html_bytes.decode("utf-8", errors="ignore")
    parser = _TextExtractor()
    try:
        parser.feed(text)
    except Exception:
        pass
    lines = [ln.strip() for ln in "".join(parser.parts).split("\n")]
    # 短すぎる行・メニュー/パンくず行・重複行を落とす
    # （総務省などは本文より前にメニュー文が200字以上入るため）
    menu_markers = [
        "メインナビゲーション", "公益通報者保護", "パブリックコメント）",
        "ページの先頭", "サイトマップ", "文字サイズ", "ふりがな",
        "法人番号", "電話リレーサービス", "MIC ICT Policy", "All Rights Reserved",
    ]
    seen = set()
    kept = []
    for ln in lines:
        if len(ln) < 15 or ln in seen:
            continue
        if any(marker in ln for marker in menu_markers):
            continue
        if "トップ>" in ln or "トップ >" in ln:
            continue
        seen.add(ln)
        kept.append(ln)
    return "\n".join(kept)


def fetch_article_body(url: str) -> str:
    """リンク先本文を取得する。PDFや取得失敗は空文字（その記事はスキップ）。"""
    if url.lower().endswith(".pdf"):
        return ""
    try:
        data, ctype = http_get(url)
    except Exception as e:
        print(f"  [WARN] 本文取得失敗 {url}: {e}")
        return ""
    if "pdf" in ctype:
        return ""
    return extract_body_text(data)


def _entry_date(entry) -> datetime.date | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    dt = datetime.datetime(*parsed[:6], tzinfo=datetime.timezone.utc)
    jst = datetime.timezone(datetime.timedelta(hours=9))
    return dt.astimezone(jst).date()


def _parse_gv_credits(raw_html: str) -> tuple[str, str]:
    """Global Voices本文末尾のクレジットから (原著者, 翻訳者) を抜く。

    RSSの author は翻訳者名なので、それだけでは原著者が出ない。
    本文末尾に「記者 (English) X 翻訳 (日本語) Y 原文を見る」の形で入る。
    """
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw_html or ""))
    text = re.sub(r"\s+", " ", text)
    m = re.search(
        r"記者\s*\(English\)\s*(.+?)\s*翻訳\s*\(日本語\)\s*(.+?)\s*原文を見る",
        text,
    )
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", ""


def fetch_rss_articles(source: dict) -> list[dict]:
    """RSSから記事一覧（タイトル・URL・日付）を取る。本文はまだ取らない。"""
    data, _ = http_get(source["url"])
    feed = feedparser.parse(data)
    if getattr(feed, "bozo", False) and not feed.entries:
        raise RuntimeError(f"RSSパース失敗: {getattr(feed, 'bozo_exception', 'unknown')}")
    articles = []
    for entry in feed.entries:
        title = strip_html(entry.get("title", ""))
        link = entry.get("link", "")
        if not title or not link:
            continue
        article = {
            "source_name": source["name"],
            "license": source["license"],
            "hint": source["hint"],
            "title": title,
            "url": link,
            "date": _entry_date(entry),
            "body": "",
            "author": "",
            "translator": "",
        }
        if source["kind"] == "rss_fulltext":
            content = ""
            if entry.get("content"):
                content = entry["content"][0].get("value", "")
            article["body"] = strip_html(content) or strip_html(entry.get("summary", ""))
            author, translator = _parse_gv_credits(content)
            # クレジットが取れなければ RSS author（翻訳者）を著者欄に入れる
            article["author"] = author or entry.get("author", "")
            article["translator"] = translator
        articles.append(article)
    return articles


def fetch_html_list_articles(source: dict) -> list[dict]:
    """一覧HTML（経産省）から日付・タイトル・URLを抽出する。"""
    data, _ = http_get(source["url"])
    if len(data) == 0:
        raise RuntimeError("一覧ページが空（ボット対策の可能性）")
    text = data.decode("utf-8", errors="ignore")
    articles = []
    # 日付（2026年12月14日）とリンクが近接する形を拾う
    pattern = re.compile(
        r"(20\d{2})年(\d{1,2})月(\d{1,2})日.{0,300}?"
        r'href="([^"]+)"[^>]*>(.*?)</a>',
        re.S,
    )
    seen_urls = set()
    for m in pattern.finditer(text):
        year, month, day, href, raw_title = m.groups()
        title = strip_html(raw_title)
        url = urllib.parse.urljoin(source["url"], href)
        if not title or url in seen_urls or "/press/" not in url:
            continue
        seen_urls.add(url)
        try:
            date = datetime.date(int(year), int(month), int(day))
        except ValueError:
            continue
        articles.append({
            "source_name": source["name"],
            "license": source["license"],
            "hint": source["hint"],
            "title": title,
            "url": url,
            "date": date,
            "body": "",
            "author": "",
            "translator": "",
        })
    if not articles:
        raise RuntimeError("一覧から記事を抽出できなかった")
    return articles


def collect_pool(today: datetime.date, used_urls: set) -> tuple[list[dict], dict]:
    """全ソースから直近POOL_DAYS日の未使用・除外フィルタ通過記事を集める。"""
    cutoff = today - datetime.timedelta(days=POOL_DAYS)
    pool = []
    stats = {}
    for source in SOURCES:
        if not source["enabled"]:
            stats[source["name"]] = {"fetched": 0, "kept": 0, "note": "無効"}
            continue
        try:
            if source["kind"] == "html_list":
                articles = fetch_html_list_articles(source)
            else:
                articles = fetch_rss_articles(source)
        except Exception as e:
            print(f"[WARN] [{source['name']}] 取得失敗: {e}")
            stats[source["name"]] = {"fetched": 0, "kept": 0, "note": f"失敗: {e}"}
            continue
        kept = []
        for a in articles:
            if a["url"] in used_urls:
                continue
            if a["date"] is not None and a["date"] < cutoff:
                continue
            if any(kw in a["title"] for kw in EXCLUDE_TITLE_KEYWORDS):
                continue
            kept.append(a)
        stats[source["name"]] = {
            "fetched": len(articles), "kept": len(kept), "note": "",
        }
        print(f"[{source['name']}] 取得{len(articles)}件 → プール{len(kept)}件")
        pool.extend(kept)
    return pool, stats


# ==============================================================================
# 4. ジャンル振り分け（タイトル仮判定 → 本文取得後に再判定）
# ==============================================================================
def classify(article: dict, use_body: bool = True) -> str:
    """タイトル（重み3）＋本文のキーワードスコアでジャンルを決める。

    同点・無得点のときはソースの hint を使う。hint もなければ社会・環境。
    """
    title = article["title"]
    body = article.get("body", "")[:2000] if use_body else ""
    scores = {
        cat: sum(title.count(kw) * 3 + body.count(kw) for kw in keywords)
        for cat, keywords in CATEGORY_KEYWORDS.items()
    }
    best = max(scores.values())
    if best == 0:
        return article["hint"] or "社会・環境"
    winners = [cat for cat, s in scores.items() if s == best]
    if len(winners) == 1:
        return winners[0]
    if article["hint"] in winners:
        return article["hint"]
    return winners[0]


def prepare_candidates(pool: list[dict]) -> dict[str, list[dict]]:
    """候補記事の本文を取得し、本文込みで再分類してジャンル別に返す。

    省庁記事はタイトルだけだと国際系を取りこぼしやすいため、
    新しい順に本文を取得してからジャンルを確定する。
    タイトルに国際系キーワードがある記事は古くても本文取得対象に入れる。
    戻り値は本文が取れた記事だけのジャンル別リスト（新しい順）。
    """
    for a in pool:
        a["title_category"] = classify(a, use_body=False)

    ordered = sorted(
        pool, key=lambda a: a["date"] or datetime.date.min, reverse=True
    )
    intl_keywords = CATEGORY_KEYWORDS["国際・政治"]
    fetch_targets = ordered[:BODY_FETCH_LIMIT]
    target_urls = {a["url"] for a in fetch_targets}
    for a in ordered[BODY_FETCH_LIMIT:]:
        if any(kw in a["title"] for kw in intl_keywords):
            fetch_targets.append(a)
            target_urls.add(a["url"])

    # 本文取得は並列化する（直列だと60件で1分以上かかる）
    need_fetch = [a for a in fetch_targets if not a["body"]]
    if need_fetch:
        with ThreadPoolExecutor(max_workers=8) as executor:
            bodies = list(executor.map(
                lambda a: fetch_article_body(a["url"]), need_fetch
            ))
        for a, body in zip(need_fetch, bodies):
            a["body"] = body
    print(f"本文取得 {len(need_fetch)}件（対象{len(fetch_targets)}件／プール{len(pool)}件）")

    title_counts = {cat: 0 for cat in CATEGORIES}
    final_counts = {cat: 0 for cat in CATEGORIES}
    by_category: dict[str, list[dict]] = {cat: [] for cat in CATEGORIES}
    for a in pool:
        title_counts[a["title_category"]] += 1
        a["body_ok"] = len(a.get("body", "")) >= MIN_BODY_CHARS
        # 本文が取れた記事だけ本文込みで再判定する
        a["category"] = classify(a) if a["body_ok"] else a["title_category"]
        final_counts[a["category"]] += 1
        if a["body_ok"]:
            by_category[a["category"]].append(a)

    print("振り分け（タイトルのみ → 本文込み再判定／うち本文OK）:")
    for cat in CATEGORIES:
        print(f"  [{cat}] {title_counts[cat]}件 → {final_counts[cat]}件"
              f"（本文OK {len(by_category[cat])}件）")

    for cat in CATEGORIES:
        by_category[cat].sort(
            key=lambda a: a["date"] or datetime.date.min, reverse=True
        )
    return by_category


# ==============================================================================
# 5. 検証（ふりがな・穴あけ・英語・数字照合）
# ==============================================================================
def katakana_to_hiragana(text: str) -> str:
    """カタカナをひらがなに正規化し、不要な空白やカギ括弧を除去する"""
    if not text:
        return ""
    zen_to_han = str.maketrans(
        "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
        "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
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
    return re.sub(r"[「」『』\s　]", "", cleaned)


def is_valid_hiragana_reading(text: str) -> bool:
    """読み仮名に漢字や未変換の英数字が残っていないか厳格チェックする。

    「ぁ-ん」だけだと「ゔ」（ヴの変換先）が漏れるので明示的に含める。
    """
    if not text:
        return False
    return bool(re.fullmatch(r"[ぁ-んゔー、。・！？]+", text))


EN_CHAR_MAP = str.maketrans({
    "’": "'", "‘": "'", "“": '"', "”": '"',
    "—": "-", "–": "-", "…": "...", " ": " ",
})


def normalize_english(text: str) -> str:
    return (text or "").translate(EN_CHAR_MAP).strip()


def is_valid_english(text: str) -> bool:
    """キーボードで打てるASCII文字だけかチェックする。"""
    if not text:
        return False
    return all(0x20 <= ord(ch) <= 0x7E for ch in text)


# --- 数字照合 ---------------------------------------------------------------
# 日本語文中の数字が材料（タイトル＋本文）に実在するか機械照合する。
# AIが数字を想像で足す事故を防ぐのが目的。
# - 算用数字（全角含む）・カンマ区切り・小数は正規化して厳密に照合し、
#   無ければ問題を落とす。
# - 漢数字は「十・百・千・万・億・兆」を含むものと、助数詞付きの
#   一桁（三年・五人など）だけ照合する。「一般」「一部」のような
#   慣用表現の一・二まで落とすと誤検出が多すぎるため、それ以外は
#   照合対象にしない（警告にもしない）。
KANJI_DIGITS = {
    "〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
KANJI_SMALL_UNITS = {"十": 10, "百": 100, "千": 1000}
KANJI_BIG_UNITS = {"万": 10 ** 4, "億": 10 ** 8, "兆": 10 ** 12}
COUNTER_CHARS = "年月日時分秒円人件名歳回本個台社割倍つか％%"


def _parse_kanji_number(token: str) -> int | None:
    """漢数字トークン（例：三千五百、二十万）を整数に変換する。"""
    total = 0
    section = 0
    digit = None
    for ch in token:
        if ch in KANJI_DIGITS:
            digit = KANJI_DIGITS[ch]
        elif ch in KANJI_SMALL_UNITS:
            section += (digit if digit is not None else 1) * KANJI_SMALL_UNITS[ch]
            digit = None
        elif ch in KANJI_BIG_UNITS:
            section += digit if digit is not None else 0
            total += (section if section else 1) * KANJI_BIG_UNITS[ch]
            section = 0
            digit = None
        else:
            return None
    return total + section + (digit if digit is not None else 0)


def extract_numbers(text: str) -> set[str]:
    """テキスト中の数字を正規化した文字列集合で返す。

    算用数字はカンマ除去・全角→半角・先行ゼロ除去。
    漢数字は整数値の文字列に変換する（照合対象の絞り込みは上記コメント参照）。
    """
    if not text:
        return set()
    normalized = text.translate(str.maketrans(
        "０１２３４５６７８９．，", "0123456789.,"
    ))
    numbers = set()
    # 算用数字＋漢字単位（1200億円・1.5億円・3千円）は掛けて1つの数字にする。
    # 単位だけを漢数字として二重に拾わないよう、処理済み範囲は空白化する。
    chars = list(normalized)
    unit_multipliers = {**KANJI_SMALL_UNITS, **KANJI_BIG_UNITS}
    for m in re.finditer(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?", normalized):
        raw = m.group(0).replace(",", "")
        value = float(raw) if "." in raw else int(raw)
        end = m.end()
        next_char = normalized[end:end + 1]
        if next_char in unit_multipliers:
            value = value * unit_multipliers[next_char]
            end += 1
        numbers.add(str(int(value)) if float(value).is_integer() else str(value))
        for i in range(m.start(), end):
            chars[i] = " "
    normalized = "".join(chars)
    kanji_pattern = re.compile(
        r"[〇零一二三四五六七八九十百千万億兆]+"
    )
    for m in kanji_pattern.finditer(normalized):
        token = m.group(0)
        if token[0] in KANJI_BIG_UNITS:
            # 「万が一」「億単位」など単位から始まる慣用表現は数字ではない
            continue
        has_unit = any(
            ch in KANJI_SMALL_UNITS or ch in KANJI_BIG_UNITS for ch in token
        )
        next_char = normalized[m.end():m.end() + 1]
        if not has_unit and not (len(token) == 1 and next_char in COUNTER_CHARS):
            continue
        value = _parse_kanji_number(token)
        if value is not None:
            numbers.add(str(value))
    return numbers


def check_numbers_in_material(item: dict, material: str) -> list[str]:
    """日本語文中の数字のうち材料に無いものを返す（空ならOK）。"""
    material_numbers = extract_numbers(material)
    missing = []
    for text in (item["jpNormal"]["kanji"], item["jpQuiz"]["fullSentenceKanji"]):
        for num in extract_numbers(text):
            if num not in material_numbers and num not in missing:
                missing.append(num)
    return missing


def validate_question(item: dict, category: str, material: str) -> dict | None:
    """1問を検証・正規化する。NGなら None。"""
    try:
        jp_norm_hira = katakana_to_hiragana(item["jpNormal"]["hiragana"])
        jp_quiz_full_hira = katakana_to_hiragana(item["jpQuiz"]["fullSentenceHiragana"])
        jp_quiz_ans_hira = katakana_to_hiragana(item["jpQuiz"]["answerHiragana"])

        if not (is_valid_hiragana_reading(jp_norm_hira)
                and is_valid_hiragana_reading(jp_quiz_full_hira)
                and is_valid_hiragana_reading(jp_quiz_ans_hira)):
            print(f"[SKIP] ({category}) 読み仮名に不正文字あり: {jp_norm_hira}")
            return None

        if jp_quiz_ans_hira not in jp_quiz_full_hira:
            print(f"[SKIP] ({category}) クイズの答えひらがな不一致")
            return None

        q = item["jpQuiz"]
        if (q["maskedSentence"].count("[ ？ ]") != 1
                or q["maskedSentence"].replace("[ ？ ]", q["answerKanji"])
                != q["fullSentenceKanji"]):
            print(f"[SKIP] ({category}) 穴あけ文と全文が一致しない")
            return None

        en_text = normalize_english(item["enNormal"]["text"])
        if not is_valid_english(en_text):
            print(f"[SKIP] ({category}) 英語に打てない文字あり: {en_text}")
            return None

        missing = check_numbers_in_material(item, material)
        if missing:
            print(f"[SKIP] ({category}) 材料にない数字: {missing}")
            return None

        item["jpNormal"]["hiragana"] = jp_norm_hira
        item["jpQuiz"]["fullSentenceHiragana"] = jp_quiz_full_hira
        item["jpQuiz"]["answerHiragana"] = jp_quiz_ans_hira
        item["enNormal"]["text"] = en_text
        return item
    except Exception as e:
        print(f"[SKIP] ({category}) 検証エラー: {e}")
        return None


# ==============================================================================
# 6. 出典表示
# ==============================================================================
def build_source_field(article: dict) -> dict:
    """PDL1.0 / CC BY 3.0 の表示要件を満たす出典フィールドを作る。"""
    if article["license"] == "CC BY 3.0":
        author = article.get("author") or "Global Voices"
        translator = article.get("translator") or ""
        credit = f"著者：{author}"
        if translator:
            credit += f"、翻訳：{translator}"
        attribution = (
            f"出典：Global Voices 日本語『{article['title']}』"
            f"（{article['url']}、{credit}、CC BY 3.0）を加工してAIで作成"
        )
        return {
            "name": article["source_name"],
            "title": article["title"],
            "url": article["url"],
            "license": article["license"],
            "author": author,
            "translator": translator,
            "attribution": attribution,
        }
    attribution = (
        f"出典：{article['source_name']}『{article['title']}』"
        f"（{article['url']}）を加工してAIで作成"
    )
    return {
        "name": article["source_name"],
        "title": article["title"],
        "url": article["url"],
        "license": article["license"],
        "attribution": attribution,
    }


def article_date_str(article: dict, today_str: str) -> str:
    """記事の発表日（YYYY.MM.DD）。不明な場合は生成日で代用する。"""
    if article.get("date"):
        return article["date"].strftime("%Y.%m.%d")
    return today_str


def finalize_question(question: dict, article: dict, category: str,
                      today_str: str) -> dict:
    """生成直後の問題に date（発表日）・delivered（生成日）・出典・id を付ける。"""
    question["category"] = category
    question["date"] = article_date_str(article, today_str)
    question["delivered"] = today_str
    question["source"] = build_source_field(article)
    digest = hashlib.md5(
        (article["url"] + question["jpNormal"]["kanji"]).encode("utf-8")
    ).hexdigest()[:8]
    question["id"] = f"auto-{today_str}-{category}-{digest}"
    return question


# ==============================================================================
# 7. Gemini作問
# ==============================================================================
def call_gemini_with_retry(client: genai.Client, prompt: str):
    """リトライ＆バックアップモデル切り替え。json.loadsまで含めて対象。

    戻り値はパース済みのリスト。
    """
    attempts = [
        (PRIMARY_MODEL, 10),
        (PRIMARY_MODEL, 20),
        (BACKUP_MODEL, 0),
    ]
    last_err = None
    for idx, (model_name, wait_sec) in enumerate(attempts):
        try:
            print(f"  -> APIリクエスト ({idx + 1}/{len(attempts)}): {model_name}")
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=list[TypingQuestionItem],
                    temperature=0.2,
                    max_output_tokens=8192,
                ),
            )
            if not response.text:
                raise ValueError("空のレスポンス")
            parsed = json.loads(response.text)
            if not isinstance(parsed, list):
                raise ValueError("レスポンスがリストでない")
            return parsed
        except Exception as e:
            last_err = e
            print(f"  [WARN] {model_name} 失敗: {e}")
            if wait_sec > 0:
                print(f"  -> {wait_sec}秒待機して再試行します...")
                time.sleep(wait_sec)
    raise last_err


def generate_questions(client, article: dict, category: str,
                       today_str: str, count: int) -> list[dict]:
    """1記事から count 問を作り、検証済みだけ返す。"""
    body = article["body"][:MAX_BODY_CHARS]
    date_str = article_date_str(article, today_str)
    prompt = f"""
あなたはプロの日本語校正者兼・時事タイピングアプリの作問AIです。
以下の一次情報（{article['source_name']}の発表）を材料に、
タイピング練習と時事勉強に最適な問題を**{count}問**作成してください。
2問作る場合は、穴あけの答えと元の文が重ならないようにすること。

【絶対厳守ルール】
0. **材料本文にない事実や数字は足さないこと。** 解説・要約・英語文は
   材料本文から言える範囲に限る。数字は本文にあるものだけ使う。
   **見出し（タイトル）をそのまま転載しないこと。** 自分の文で書き直す。
1. 必ず **{count}問** 作成し、`category` はすべて "{category}"、
   `date` は "{date_str}" にすること。
2. `jpNormal.hiragana` と `jpQuiz.fullSentenceHiragana` と
   `jpQuiz.answerHiragana` は、**100%純粋なひらがな
   （と長音「ー」、句読点「、。」）のみ**で書くこと。
   - **数字は必ず読み方のひらがなに展開すること**
     （例：`10%` → `じゅっぱーせんと`、`2026年` → `にせんにじゅうろくねん`）。
   - **アルファベット・略語も必ず発音通りのひらがなに展開すること**
     （例：`AI` → `えーあい`、`GDP` → `じーでぃーぴー`）。
   - **漢字・英数字・スペース・カギ括弧「」は1文字も残さないこと。**
   - 文脈に即した正しい読み仮名にすること
     （例：「行う」→「おこなう」、「日本」→「にほん」）。
3. `jpQuiz.maskedSentence` は重要キーワード1箇所だけを `[ ？ ]` に
   置き換えた文にすること。`[ ？ ]` を `jpQuiz.answerKanji` に
   置き換えると `jpQuiz.fullSentenceKanji` と完全に一致すること。
4. `jpQuiz.fullSentenceHiragana` の中に、必ず
   `jpQuiz.answerHiragana` が完全一致の文字列として含まれていること。
5. `enNormal.text` は自然な英語要約1文（60〜110文字程度）、
   `enNormal.jaTranslation` はその日本語訳にすること。
   英語はキーボードで打てるASCII文字のみを使うこと
   （’ や — のような記号は使わない）。

【材料】
出典：{article['source_name']}
タイトル：{article['title']}
本文：
{body}
"""
    raw_questions = call_gemini_with_retry(client, prompt)
    material = article["title"] + "\n" + article["body"]
    validated = []
    for item in raw_questions:
        ok = validate_question(item, category, material)
        if ok is not None:
            validated.append(ok)
    return validated


# ==============================================================================
# 8. 状態ファイル（used_urls / stock）の入出力とマージ
# ==============================================================================
def load_json_file(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json_atomic(path: str, data) -> None:
    tmp_file = path + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_file, path)


def load_used_urls(today: datetime.date) -> dict:
    """used_urls.json（{url: 使用日}）を読み、古いものを間引く。"""
    raw = load_json_file(USED_URLS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    cutoff = (today - datetime.timedelta(days=USED_KEEP_DAYS)).isoformat()
    return {url: d for url, d in raw.items() if isinstance(d, str) and d >= cutoff}


def question_key(question: dict) -> tuple:
    """重複判定キー（出典URL＋日本語文）。"""
    source = question.get("source") or {}
    kanji = (question.get("jpNormal") or {}).get("kanji", "")
    return (source.get("url", ""), kanji)


def merge_recent_questions(todays_questions: list[dict],
                           today: datetime.date, today_str: str) -> list[dict]:
    """今日の分＋直近KEEP_DAYS日以内の旧問題（source付きのみ）を残す。

    旧データ（sourceなし・deliveredなし）は引き継がない。
    同じid／同じ記事URL＋同じ文の重複は除去する。
    """
    since = (today - datetime.timedelta(days=KEEP_DAYS - 1)).strftime("%Y.%m.%d")
    old = load_json_file(OUTPUT_FILE, [])
    if not isinstance(old, list):
        old = []
    merged = list(todays_questions) + [
        q for q in old
        if isinstance(q, dict) and q.get("source")
        and since <= q.get("delivered", "") < today_str
    ]
    seen_ids = set()
    seen_keys = set()
    deduped = []
    for q in merged:
        qid = q.get("id", "")
        key = question_key(q)
        if qid and qid in seen_ids:
            continue
        if key[0] and key in seen_keys:
            continue
        seen_ids.add(qid)
        seen_keys.add(key)
        deduped.append(q)
    return deduped


def add_to_stock(stock: list, questions: list[dict]) -> int:
    """ストックへ重複なく追加し、追加数を返す。"""
    existing = {question_key(q) for q in stock}
    added = 0
    for q in questions:
        if question_key(q) in existing:
            continue
        stock.append(q)
        existing.add(question_key(q))
        added += 1
    return added


# ==============================================================================
# 9. ジャンルごとの生成（常に2問＋候補フォールバック）
# ==============================================================================
def generate_from_candidates(client, category: str, candidates: list[dict],
                             today_str: str, today_iso: str, used: dict, stock: list,
                             max_articles: int,
                             stock_only: bool = False) -> dict | None:
    """候補記事を順に試して問題を作る。

    常に2問生成し、検証で全滅したら次の候補へ（最大 max_articles 記事）。
    stock_only=False: 1問目を返し、余りをストックへ。
    stock_only=True : 全問ストックへ入れて None を返す（--stock-up用。
                      max_articles 記事ぶん続ける）。
    成功した記事だけ used に記録する。
    """
    tried = 0
    for article in candidates:
        if tried >= max_articles:
            break
        if article["url"] in used:
            continue
        tried += 1
        try:
            made = generate_questions(
                client, article, category, today_str, QUESTIONS_PER_ARTICLE
            )
        except Exception as e:
            print(f"[WARN] [{category}] 生成失敗"
                  f"（{article['source_name']}『{article['title'][:30]}』）: {e}")
            continue
        if not made:
            print(f"[WARN] [{category}] 検証全滅のため次の候補へ"
                  f"（{article['source_name']}『{article['title'][:30]}』）")
            continue
        made = [finalize_question(q, article, category, today_str) for q in made]
        used[article["url"]] = today_iso
        if stock_only:
            added = add_to_stock(stock, made)
            print(f" -> [{category}] ストック追加{added}問"
                  f"（{article['source_name']}『{article['title'][:30]}』）")
            time.sleep(3)
            continue
        added = add_to_stock(stock, made[1:])
        print(f" -> [{category}] 生成完了（余り{added}問をストックへ、"
              f"{article['source_name']}『{article['title'][:30]}』）")
        time.sleep(3)
        return made[0]
    return None


def pop_from_stock(stock: list, category: str, today_str: str) -> dict | None:
    """ストックから同ジャンルを1問出す。delivered は出題日に更新する。

    date（記事の発表日）はそのまま残す。無理に他ジャンルへ分類しない。
    """
    for i, s in enumerate(stock):
        if s.get("category") == category:
            question = stock.pop(i)
            question["delivered"] = today_str
            print(f" -> [{category}] ストックから出題")
            return question
    return None


# ==============================================================================
# 10. ドライラン表示
# ==============================================================================
def print_dry_run(stats: dict, pool: list[dict],
                  by_category: dict[str, list[dict]], stock_up: bool) -> None:
    print("--- ドライラン結果 ---")
    print("ソース別:")
    for name, s in stats.items():
        note = f"（{s['note']}）" if s["note"] else ""
        print(f"  [{name}] 取得{s['fetched']}件 → プール{s['kept']}件{note}")
    print(f"プール合計 {len(pool)}件")
    limit = STOCK_UP_ARTICLES_PER_CATEGORY if stock_up else MAX_ARTICLES_PER_CATEGORY
    order = STOCK_UP_ORDER if stock_up else CATEGORIES
    for cat in order:
        candidates = by_category[cat][:limit]
        if not candidates:
            print(f"[{cat}] 候補なし（ストック／欠番になる）")
            continue
        for rank, a in enumerate(candidates, start=1):
            print(f"[{cat}] 候補{rank}: {a['source_name']}『{a['title']}』"
                  f"（発表{a['date']}、本文{len(a['body'])}字）")
            head = re.sub(r"\s+", " ", a["body"])[:100]
            print(f"    本文冒頭: {head}")


# ==============================================================================
# 11. メイン
# ==============================================================================
def main() -> None:
    parser = argparse.ArgumentParser(description="ニュースタイピング問題の毎日生成")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Geminiを呼ばず、取得→プール→本文取得→再分類→選別までだけ実行する",
    )
    parser.add_argument(
        "--stock-up", action="store_true",
        help="年末年始等に備え、国際枠優先で多めに生成して stock.json に貯める",
    )
    args = parser.parse_args()

    jst = datetime.timezone(datetime.timedelta(hours=9))
    today = datetime.datetime.now(jst).date()
    today_str = today.strftime("%Y.%m.%d")

    used = load_used_urls(today)
    pool, stats = collect_pool(today, set(used.keys()))
    print(f"プール合計 {len(pool)}件")
    by_category = prepare_candidates(pool)

    if args.dry_run:
        print_dry_run(stats, pool, by_category, args.stock_up)
        return

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("環境変数 GEMINI_API_KEY が設定されていません。")
    client = genai.Client(api_key=api_key)

    stock = load_json_file(STOCK_FILE, [])
    if not isinstance(stock, list):
        stock = []

    if args.stock_up:
        before = len(stock)
        for cat in STOCK_UP_ORDER:
            generate_from_candidates(
                client, cat, by_category[cat], today_str, today.isoformat(), used, stock,
                max_articles=STOCK_UP_ARTICLES_PER_CATEGORY, stock_only=True,
            )
        save_json_atomic(USED_URLS_FILE, used)
        save_json_atomic(STOCK_FILE, stock)
        print(f"=== ストック一括生成完了！ {before}問 → {len(stock)}問 ===")
        return

    todays_questions = []
    for cat in CATEGORIES:
        question = generate_from_candidates(
            client, cat, by_category[cat], today_str, today.isoformat(), used, stock,
            max_articles=MAX_ARTICLES_PER_CATEGORY,
        )
        if question is None:
            question = pop_from_stock(stock, cat, today_str)
        if question is None:
            print(f"[WARN] [{cat}] 問題なし（欠番）")
            continue
        todays_questions.append(question)

    if not todays_questions:
        raise RuntimeError("有効な問題が1件も生成できなかったため保存を中止しました。")

    merged = merge_recent_questions(todays_questions, today, today_str)
    save_json_atomic(OUTPUT_FILE, merged)
    save_json_atomic(USED_URLS_FILE, used)
    save_json_atomic(STOCK_FILE, stock)
    print(f"=== 全完了！ 本日{len(todays_questions)}問生成、"
          f"直近{KEEP_DAYS}日分あわせて{len(merged)}問で {OUTPUT_FILE} を更新"
          f"（ストック残{len(stock)}問） ===")


if __name__ == "__main__":
    main()
