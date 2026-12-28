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
    "copyright", "all rights reserved", "©", "numanimation", "imanimation", "animazing",
    "picoani", "ピコアニ", "アニメ",
]

# 恒久的に除外するキーワード（ANiMAZiNG!!!枠のみ）
DEFAULT_EXCLUDE_KEYWORDS = [
    "animazing",
    "アニメイジング",
]

# 放送枠の並び順（数字が小さいほど左に表示）
SLOT_PRIORITY = {
    "imanimation_w": 1,
    "imanimation": 2,
    "numanimation": 3,
    "regular_shinchan": 4,
    "regular_doraemon": 5,
    "picoani": 6,
    "other": 99,
}

def get_slot_from_url(url):
    u = (url or "").lower()
    if "imanimation_w" in u:
        return "imanimation_w"
    if "imanimation" in u:
        return "imanimation"
    if "numanimation" in u:
        return "numanimation"
    if "picoani" in u:
        return "picoani"
    return "other"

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
    s = re.sub(r"^(TVアニメ|アニメ)\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*(公式サイト|公式HP|｜テレビ朝日|\|\s*テレビ朝日).*$", "", s)
    return s.strip()

def is_excluded(text, exclude_keywords):
    if not text:
        return True
    low = text.lower()
    return any(ex in low for ex in exclude_keywords if ex)

def is_valid_title(text, exclude_keywords):
    if not text or len(text) < 2 or len(text) > 50:
        return False
    if not has_japanese(text):
        return False
    if is_excluded(text, exclude_keywords):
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

def fetch_titles_from_url(url, exclude_keywords):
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
            if is_valid_title(title, exclude_keywords):
                found.add(title)
    except Exception as e:
        print(f"[WARN] Failed to fetch {url}: {e}")
    return found

def infer_slot(title, slot_map):
    t_norm = normalize_title(title)
    t_low = t_norm.lower()
    if "クレヨンしんちゃん" in t_low:
        return "regular_shinchan"
    if "ドラえもん" in t_low:
        return "regular_doraemon"
    # slot_map に一致するものがいれば優先
    for k, v in slot_map.items():
        if normalize_title(k).lower() == t_low or normalize_title(k).lower() in t_low:
            return v
    return "other"

def main():
    if not os.path.exists(JSON_PATH):
        print(f"[ERROR] {JSON_PATH} not found.")
        return

    with open(JSON_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    sources = data.get("sources", [])
    # ANiMAZiNG!!!枠のURLは恒久的にスキップ
    sources = [u for u in sources if "animazing" not in u.lower()]
    # picoani/program/ が無ければ自動補完
    if not any("picoani" in u.lower() for u in sources):
        sources.append("https://www.tv-asahi.co.jp/picoani/program/")

    exclude_keywords = sorted(set(
        [k.lower() for k in data.get("exclude_keywords", [])] +
        [k.lower() for k in DEFAULT_EXCLUDE_KEYWORDS]
    ))

    existing_keywords = [k for k in data.get("keywords", []) if not is_excluded(k, exclude_keywords)]
    slot_map = data.get("slot_map", {})
    if not isinstance(slot_map, dict):
        slot_map = {}
    by_season = data.get("by_season", {})
    if not isinstance(by_season, dict):
        by_season = {}

    season = get_current_season_jst()
    today = get_today_str_jst()

    season_list = [s for s in by_season.get(season, []) if not is_excluded(s, exclude_keywords)]
    season_set_lower = {normalize_title(s).lower() for s in season_list}
    kw_set_lower = {normalize_title(k).lower() for k in existing_keywords}

    # 枠ごとにタイトルを収集（other より固有枠を優先して slot_map を更新）
    scraped_by_slot = {}
    for url in sources:
        slot = get_slot_from_url(url)
        titles = fetch_titles_from_url(url, exclude_keywords)
        for t in titles:
            scraped_by_slot.setdefault(t, set()).add(slot)

    def pick_best_slot(slots):
        return sorted(slots, key=lambda s: SLOT_PRIORITY.get(s, 99))[0]

    added_count = 0

    # 既存キーワードと照合し、枠情報を自動記録＆当クールに追加
    for kw in existing_keywords:
        kw_norm = normalize_title(kw)
        if not has_japanese(kw_norm) or is_excluded(kw_norm, exclude_keywords):
            continue
        kw_low = kw_norm.lower()

        matched_slots = set()
        for st, slots in scraped_by_slot.items():
            st_low = st.lower()
            if kw_low in st_low or st_low in kw_low:
                matched_slots.update(slots)

        if matched_slots:
            best = pick_best_slot(matched_slots)
            current_slot = slot_map.get(kw, "other")
            if SLOT_PRIORITY.get(best, 99) < SLOT_PRIORITY.get(current_slot, 99):
                slot_map[kw] = best
            if kw_low not in season_set_lower:
                season_list.append(kw)
                season_set_lower.add(kw_low)
                added_count += 1

    # 未知の新規作品があれば keywords / slot_map / 当クール のすべてに自動追記
    for st in sorted(scraped_by_slot.keys()):
        st_low = st.lower()
        if is_excluded(st, exclude_keywords):
            continue
        if any(st_low in ek or ek in st_low for ek in kw_set_lower if has_japanese(ek)):
            continue
        best = pick_best_slot(scraped_by_slot[st])
        existing_keywords.append(st)
        kw_set_lower.add(st_low)
        slot_map[st] = best
        if st_low not in season_set_lower:
            season_list.append(st)
            season_set_lower.add(st_low)
            added_count += 1

    # 枠の優先度順に自動ソート（IMAnimation W → IMAnimation → NUMAnimation → しんちゃん → ドラえもん → ピコアニ → その他）
    old_order = data.get("display_order", [])
    def sort_key(title):
        slot = infer_slot(title, slot_map)
        prio = SLOT_PRIORITY.get(slot, 99)
        t_low = normalize_title(title).lower()
        old_idx = 9999
        for i, o in enumerate(old_order):
            o_low = normalize_title(o).lower()
            if o_low and (o_low == t_low or o_low in t_low or t_low in o_low):
                old_idx = i
                break
        return (prio, old_idx, title)

    sorted_season = sorted(set(season_list), key=sort_key)

    by_season[season] = sorted_season
    data["sources"] = sources
    data["exclude_keywords"] = exclude_keywords
    data["slot_map"] = slot_map
    data["display_order"] = sorted_season
    data["keywords"] = sorted(set(existing_keywords))
    data["by_season"] = by_season
    data["updated_at"] = today

    with open(JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"[OK] Updated {JSON_PATH} for season={season} (added={added_count}, total_in_season={len(sorted_season)})")

if __name__ == "__main__":
    main()
