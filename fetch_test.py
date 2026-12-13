#!/usr/bin/env python3
"""GitHub Actions上から各ソースへ取得できるかを確認するテスト。

標準ライブラリのみ使用（pip不要）。失敗しても止まらず全件試す。
使い方: python3 fetch_test.py
"""
import re
import time
import urllib.error
import urllib.request

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
)

# (名前, URL, 備考)
TARGETS = [
    ("国交省 RSS", "https://www.mlit.go.jp/pressrelease.rdf", ""),
    ("農水省 RSS", "https://www.maff.go.jp/rss.xml", ""),
    ("デジタル庁 RSS", "https://www.digital.go.jp/rss/news.xml", ""),
    ("総務省 RSS", "https://www.soumu.go.jp/news.rdf", ""),
    ("経産省 報道発表一覧", "https://www.meti.go.jp/press/index.html", "RSS停止中のため一覧HTML"),
    ("金融庁 RSS", "https://www.fsa.go.jp/fsaNewsListAll_rss2.xml", ""),
    # 外務省・環境省は報道発表RSSが確認できていないため代表ページで代用。
    # URLが正確でない可能性がある点に注意（403判定の参考用）。
    ("外務省 報道発表一覧(代表)", "https://www.mofa.go.jp/mofaj/press/index.html", "代表ページ・要URL確認"),
    ("環境省 報道発表一覧(代表)", "https://www.env.go.jp/press/press_list.html", "代表ページ・要URL確認"),
    ("Global Voices 日本語 RSS", "https://jp.globalvoices.org/feed/", ""),
]


def decode(data: bytes) -> str:
    for enc in ("utf-8", "shift_jis", "euc_jp"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


def first_title(text: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    if not m:
        return "(titleなし)"
    title = re.sub(r"<[^>]+>", "", m.group(1)).strip()
    title = re.sub(r"\s+", " ", title)
    return title[:80] if title else "(空)"


def check(name: str, url: str, note: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
            status = resp.status
        elapsed = time.time() - start
        print(f"[OK]   {name}: status={status} size={len(data)}B time={elapsed:.1f}s")
        print(f"       title: {first_title(decode(data))}")
    except urllib.error.HTTPError as e:
        elapsed = time.time() - start
        print(f"[NG]   {name}: status={e.code} time={elapsed:.1f}s ({e.reason})")
    except Exception as e:
        elapsed = time.time() - start
        print(f"[NG]   {name}: error={type(e).__name__}: {e} time={elapsed:.1f}s")
    if note:
        print(f"       note: {note}")
    print(f"       url: {url}")


def main() -> None:
    print("=== 取得テスト開始 ===")
    for name, url, note in TARGETS:
        check(name, url, note)
    print("=== 取得テスト終了 ===")


if __name__ == "__main__":
    main()
