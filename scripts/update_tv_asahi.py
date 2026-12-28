import datetime
import json
import os
import re
import urllib.request
from html.parser import HTMLParser

JSON_PATH = "data/tv_asahi_works.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

NOISE_WORDS = [
    "テレビ朝日", "tv asahi", "公式", "トップ", "ニュース", "番組", "一覧", "放送", "配信",
    "オンデマンド", "tver", "abema", "telasa", "動画", "サイト", "プライバシー", "利用規約",
    "お問い合わせ", "メニュー", "閉じる", "もっと見る", "back", "next", "top", "home", "news",
    "onair", "streaming", "goods", "music", "movie", "staff", "cast", "story", "character",
    "copyright", "all rights reserved", "©", "numanimation", "imanimation", "アニメ",
]

def get_current_season_jst():
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now = datetime.datetime.now(jst)
    y = now.year
    m = now.month
    if m in (1, 2, 3):
        return f"{y}-winter"
    elif m in (4, 5, 6):
        return f"{y}-spring"
    elif m in (7, 8, 9):
        return f"{y}-summer"
    else:
        return f"{y}-fall"

def get_today_str_jst():
    jst = datetime.timezone(datetime.timedelta(hours=9))
    return datetime.datetime.now(jst).strftime("%Y-%m-%d")

def has_japanese(text):
    return bool(re.search(r"[\u3040-\u30FF\u3400-\u9FFF]", text or ""))

def normalize_title(text):
    if not text:
        return ""
    s = re.sub(r"\s+", " ", text).strip()
    s = s.replace("＃", "#").replace("〜", "～")
    # 末尾や先頭の装飾を簡易除去
    s = re.sub(r"^(TVアニメ|アニメ)\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*(公式サイト|公式HP|｜テレビ朝日|\|\s*テレビ朝日).*$", "", s)
    return s.strip()

def is_valid_title(text):
    if not text or len(text) < 2 or len(text) > 50:
        return False
    if not has_japanese(text):
        return False
    low = text.lower()
    for nw in NOISE_WORDS:
        if low == nw or (nw in low and len(text) <= len(nw) + 4):
            return False
    return True

class TitleExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_target = False
        self.current_tag = None
        self.buffer = []
        self.candidates = []

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        if tag == "img":
            alt = attr_dict.get("alt", "")
            if alt:
                self.candidates.append(alt)
        if tag in ("h1", "h2", "h3", "a", "p", "span"):
            self.in_target = True
            self.current_tag = tag
            self.buffer = []

    def handle_endtag(self, tag):
        if self.in_target and tag == self.current_tag:
            text = "".join(self.buffer).strip()
            if text:
                self.candidates.append(text)
            self.in_target = False
            self.current_tag = None
            self.buffer = []

    def handle_data(self, data):
        if self.in_target:
            self.buffer.append(data)

def fetch_titles_from_url(url):
    found = set()
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=15) as res:
            raw = res.read()
            charset = res.headers.get_content_charset() or "utf-8"
            html = raw.decode(charset, errors="ignore")
        parser = TitleExtractor()
        parser.feed(html)
        for cand in parser.candidates:
            title = normalize_title(cand)
            if is_valid_title(title):
                found.add(title)
    except Exception as e:
        print(f"[WARN] Failed to fetch {url}: {e}")
    return found

def main():
    if not os.path.exists(JSON_PATH):
        print(f"[ERROR] {JSON_PATH} not found.")
        return

    with open(JSON_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    sources = data.get("sources", [])
    existing_keywords = data.get("keywords", [])
    by_season = data.get("by_season", {})
    if not isinstance(by_season, dict):
        by_season = {}

    season = get_current_season_jst()
    today = get_today_str_jst()

    # 既存リストを取得（同クール内は消さずに追記・保持）
    season_list = list(by_season.get(season, []))
    season_set_lower = {s.lower() for s in season_list}
    kw_set_lower = {k.lower() for k in existing_keywords}

    # 公式サイトからタイトルを収集
    scraped_titles = set()
    for url in sources:
        scraped_titles.update(fetch_titles_from_url(url))

    # すでに keywords に登録されている日本語タイトルが公式ページに見つかったら優先して当クールに追加
    added_count = 0
    for kw in existing_keywords:
        kw_norm = normalize_title(kw)
        if not has_japanese(kw_norm):
            continue
        if kw_norm.lower() in season_set_lower:
            continue
        # スクレイピング結果と部分一致すれば放送中とみなす
        if any(kw_norm.lower() in st.lower() or st.lower() in kw_norm.lower() for st in scraped_titles):
            season_list.append(kw)
            season_set_lower.add(kw_norm.lower())
            added_count += 1

    # 未知の新規作品があれば keywords と 当クール の両方に自動追記
    for st in sorted(scraped_titles):
        st_low = st.lower()
        # 既存のキーワードと部分一致するものは重複追加しない
        if any(st_low in ek or ek in st_low for ek in kw_set_lower if has_japanese(ek)):
            continue
        existing_keywords.append(st)
        kw_set_lower.add(st_low)
        if st_low not in season_set_lower:
            season_list.append(st)
            season_set_lower.add(st_low)
            added_count += 1

    # 重複整理してソート
    by_season[season] = sorted(set(season_list))
    data["keywords"] = sorted(set(existing_keywords))
    data["by_season"] = by_season
    data["updated_at"] = today

    with open(JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"[OK] Updated {JSON_PATH} for season={season} (added={added_count}, total_in_season={len(by_season[season])})")

if __name__ == "__main__":
    main()
