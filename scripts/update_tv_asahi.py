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

# 恒久的に排除するゴミ作品（部分一致）
BLOCKED_WORK_KEYWORDS = (
    "メダリスト",
    "勇者刑に処す",
    "魔術師クノンは見えている",
    "クノン",
)

# 放送枠の固定優先順（数字が小さいほど左に表示）
SLOT_PRIORITY = {
    "imanimation_w": 1,
    "imanimationw": 1,
    "imanimation": 2,
    "numanimation": 3,
    "regular_shinchan": 4,
    "クレヨンしんちゃん": 4,
    "regular_doraemon": 5,
    "ドラえもん": 5,
    "しろたん": 6,
    "コウペンちゃん": 7,
    "ポップパップポルターズ": 8,
    "picoani": 9,
    "other": 99,
}

# 2026年秋など、手動で確定させた並び順（部分一致で最優先判定）
FIXED_TITLE_PRIORITY = [
    ("魔法騎士レイアース", 1),
    ("ゾンビさがしてます", 2),
    ("貸した魔力は", 3),
    ("クレヨンしんちゃん", 4),
    ("ドラえもん", 5),
    ("しろたん", 6),
    ("コウペンちゃん", 7),
    ("ポップパップポルターズ", 8),
]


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


def normalize_match_key(text):
    s = normalize_title(text).lower()
    s = re.sub(r"[#＃\s・：:！!？?「」『』（）()【】\[\]\-_]", "", s)
    return s


def is_excluded(text, exclude_keywords):
    if not text:
        return True
    low = text.lower()
    if any(b in text for b in BLOCKED_WORK_KEYWORDS):
        return True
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


def infer_priority(title, slot_map):
    t_key = normalize_match_key(title)

    # 1. 確定済みの作品順（最優先）
    for kw, prio in FIXED_TITLE_PRIORITY:
        if normalize_match_key(kw) in t_key:
            return prio

    # 2. slot_map の枠順（表記ゆれを吸収）
    for k, v in slot_map.items():
        k_key = normalize_match_key(k)
        if k_key and (k_key == t_key or k_key in t_key or t_key in k_key):
            slot_key = str(v or "").strip().lower()
            return SLOT_PRIORITY.get(slot_key, SLOT_PRIORITY.get(v, 99))

    return 99


def main():
    if not os.path.exists(JSON_PATH):
        print(f"[ERROR] {JSON_PATH} not found.")
        return

    with open(JSON_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    sources = data.get("sources", [])
    sources = [u for u in sources if "animazing" not in u.lower()]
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
    season_key_set = {normalize_match_key(s) for s in season_list}

    # 枠ごとにタイトルを収集（slot_map の補完用）
    scraped_by_slot = {}
    for url in sources:
        slot = get_slot_from_url(url)
        titles = fetch_titles_from_url(url, exclude_keywords)
        for t in titles:
            scraped_by_slot.setdefault(t, set()).add(slot)

    def pick_best_slot(slots):
        return sorted(slots, key=lambda s: SLOT_PRIORITY.get(s, 99))[0]

    # 既存キーワードの slot_map のみ補完（by_season の手動並びを壊さない）
    for kw in existing_keywords:
        kw_key = normalize_match_key(kw)
        if not kw_key or not has_japanese(kw) or is_excluded(kw, exclude_keywords):
            continue
        matched_slots = set()
        for st, slots in scraped_by_slot.items():
            st_key = normalize_match_key(st)
            if kw_key in st_key or st_key in kw_key:
                matched_slots.update(slots)
        if matched_slots and kw not in slot_map:
            slot_map[kw] = pick_best_slot(matched_slots)

    # display_order が未設定なら season_list をベースにする
    base_list = season_list if season_list else [
        k for k in data.get("display_order", []) if not is_excluded(k, exclude_keywords)
    ]

    old_order = data.get("display_order", [])

    def sort_key(title):
        prio = infer_priority(title, slot_map)
        t_key = normalize_match_key(title)
        old_idx = 9999
        for i, o in enumerate(old_order):
            o_key = normalize_match_key(o)
            if o_key and (o_key == t_key or o_key in t_key or t_key in o_key):
                old_idx = i
                break
        return (prio, old_idx, title)

    sorted_season = sorted(dict.fromkeys(base_list), key=sort_key)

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

    print(f"[OK] Updated {JSON_PATH} for season={season} (total_in_season={len(sorted_season)})")


if __name__ == "__main__":
    main()
