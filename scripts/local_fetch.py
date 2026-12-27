import datetime
import json
import os
import re
import subprocess
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from normalizer import WorkNormalizer, append_daily_history

JST = datetime.timezone(datetime.timedelta(hours=9))
NOW = datetime.datetime.now(JST)
TODAY = NOW.strftime("%Y-%m-%d")
DATA_DIR = "data"
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
LATEST_PATH = os.path.join(DATA_DIR, "latest.json")
os.makedirs(ARCHIVE_DIR, exist_ok=True)

KNOWN_ANIME_FALLBACK = [
    ("名探偵コナン", "mal_235", "名探偵コナン"),
    ("ダイヤのA", "mal_18689", "ダイヤのA"),
]


def get_current_season(dt: datetime.datetime) -> str:
    m = dt.month
    s = "winter" if m in (1, 2, 3) else ("spring" if m in (4, 5, 6) else ("summer" if m in (7, 8, 9) else "fall"))
    return f"{dt.year}-{s}"


def clean_title_noise(text: str) -> str:
    t = re.sub(r"\s+", " ", text).strip()
    t = re.sub(r"\s+Thumbnail$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"[\s ]+(第?\d+話|#\d+|\d+)$", "", t)
    return t.strip()


def strip_english_season_suffix(text: str) -> str:
    t = text.strip()
    t = re.sub(r"\s+(S\d+|Season\s*\d+)(\s+(P\d+|Part\s*\d+|Cour\s*\d+))?$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+(Part|Cour)\s*\d+$", "", t, flags=re.IGNORECASE)
    return t.strip()


def normalize_for_fuzzy(text: str) -> str:
    t = text.replace("½", "1/2").replace("／", "/").lower()
    t = re.sub(r"[\s :：!！?？\-\‐・,.、。'’\"”()（）\[\]【】]", "", t)
    return t


def resolve_with_fallback(raw: str, normalizer: WorkNormalizer):
    cid, ctitle, matched = normalizer.resolve(raw)
    if matched:
        return cid, ctitle, True

    cleaned = clean_title_noise(raw)
    if cleaned != raw:
        cid, ctitle, matched = normalizer.resolve(cleaned)
        if matched:
            return cid, ctitle, True

    en_base = strip_english_season_suffix(cleaned)
    if en_base and en_base != cleaned:
        cid, ctitle, matched = normalizer.resolve(en_base)
        if matched:
            return cid, ctitle, True

    recap_match = re.match(r"^(総集編|特別総集編|ダイジェスト)[\s ]*(.+)$", cleaned)
    if recap_match:
        prefix = recap_match.group(1)
        base_raw = recap_match.group(2).strip()
        base_cid, base_title, base_matched = resolve_with_fallback(base_raw, normalizer)
        if base_matched:
            return f"{base_cid}_recap", f"{prefix} {base_title}", True

    for keyword, fb_cid, fb_title in KNOWN_ANIME_FALLBACK:
        if keyword in cleaned:
            return fb_cid, fb_title, True

    targets = [cleaned]
    if en_base and en_base != cleaned:
        targets.append(en_base)
    norm_targets = [normalize_for_fuzzy(t) for t in targets if t]

    best_match = None
    best_len = 0
    for w in normalizer.works:
        for candidate in [w.get("canonical_title", "")] + list(w.get("aliases", [])):
            if not candidate or len(candidate) < 3:
                continue
            cand_lower = candidate.lower()
            cand_norm = normalize_for_fuzzy(candidate)
            for t in targets:
                if cand_lower in t.lower() and len(candidate) > best_len:
                    best_match = w
                    best_len = len(candidate)
            for nt in norm_targets:
                if len(cand_norm) >= 4 and (cand_norm == nt or cand_norm in nt) and len(cand_norm) > best_len:
                    best_match = w
                    best_len = len(cand_norm)
    if best_match:
        return best_match.get("canonical_id"), best_match.get("canonical_title"), True

    return None, cleaned, False


def fetch_with_playwright(page, name, url, wait_selector, parser_fn, wait_ms=8000, scroll=True):
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(wait_ms)
        if scroll:
            try:
                page.evaluate("window.scrollTo(0, 800)")
                page.wait_for_timeout(1500)
                page.evaluate("window.scrollTo(0, 1600)")
                page.wait_for_timeout(1500)
            except Exception:
                pass
        if wait_selector:
            try:
                page.wait_for_selector(wait_selector, timeout=10000)
            except Exception:
                pass
        soup = BeautifulSoup(page.content(), "html.parser")
        items = parser_fn(soup)
        page_title = soup.title.string.strip() if soup.title and soup.title.string else "N/A"
        print(f"[OK] {name}: {len(items)} items (page_title={page_title})")
        return items
    except Exception as e:
        print(f"[ERROR] {name}: {e}")
        return []


def parse_flixpatrol_tv(soup, normalizer):
    target_table = None
    for heading in soup.select("h2, h3, h4"):
        if "TV Shows" in heading.get_text():
            target_table = heading.find_next("table")
            if target_table:
                break
    if target_table is None:
        tables = soup.select("table")
        target_table = tables[1] if len(tables) > 1 else (tables[0] if tables else None)
    if not target_table:
        return []
    items = []
    for row in target_table.select("tbody tr"):
        link = row.select_one("td:nth-child(3) a") or row.select_one("a")
        if not link:
            continue
        raw = link.get_text(strip=True)
        if not raw:
            continue
        cid, ctitle, matched = resolve_with_fallback(raw, normalizer)
        items.append({
            "rank": len(items) + 1,
            "canonical_id": cid,
            "canonical_title": ctitle,
            "title": ctitle,
            "raw_title": raw,
            "is_anime": matched,
            "url": "",
        })
        if len(items) >= 10:
            break
    return items


def parse_generic_top10(soup, selector, normalizer, is_all_anime=False, exclude_words=None):
    exclude_words = exclude_words or []
    items = []
    seen = set()
    for el in soup.select(selector):
        raw = el.get_text(" ", strip=True)
        if not raw or len(raw) < 2 or len(raw) > 120 or raw in seen:
            continue
        if any(w in raw for w in exclude_words):
            continue
        seen.add(raw)
        cid, ctitle, matched = resolve_with_fallback(raw, normalizer)
        items.append({
            "rank": len(items) + 1,
            "canonical_id": cid,
            "canonical_title": ctitle,
            "title": ctitle,
            "raw_title": raw,
            "is_anime": True if is_all_anime else matched,
            "url": "",
        })
        if len(items) >= 10:
            break
    return items


def main():
    season = get_current_season(NOW)
    normalizer = WorkNormalizer()

    if os.path.exists(LATEST_PATH):
        with open(LATEST_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {
            "updated_at": NOW.isoformat(),
            "date": TODAY,
            "season": season,
            "available_dates": [TODAY],
            "platforms": {},
        }

    platforms = data.get("platforms", {})

    with sync_playwright() as p:
        # 普段のGoogle Chromeを優先して使用し、自動操作の検知を回避する設定を追加
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
        ]
        try:
            browser = p.chromium.launch(headless=False, channel="chrome", args=launch_args)
        except Exception:
            browser = p.chromium.launch(headless=False, args=launch_args)

        context = browser.new_context(
            locale="ja-JP",
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        # webdriverフラグを隠す
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()

        targets = [
            ("netflix", "Netflix", "overall", "https://flixpatrol.com/top10/netflix/japan/", "table",
             lambda s: parse_flixpatrol_tv(s, normalizer)),
            ("prime_video", "Prime Video", "overall", "https://flixpatrol.com/top10/amazon-prime/japan/", "table",
             lambda s: parse_flixpatrol_tv(s, normalizer)),
            ("disney_plus", "Disney+", "overall", "https://flixpatrol.com/top10/disney/japan/", "table",
             lambda s: parse_flixpatrol_tv(s, normalizer)),
            ("abema", "ABEMA", "overall", "https://abema.tv/video/genre/ranking", "a[href*='/video/title/']",
             lambda s: parse_generic_top10(s, "a[href*='/video/title/'], h3", normalizer, is_all_anime=False)),
            ("danime", "dアニメストア", "anime_only", "https://animestore.docomo.ne.jp/animestore/CF/ranking_daily", "a[href*='workId']",
             lambda s: parse_generic_top10(s, ".itemModule a .title, a[href*='workId'] .title, a[href*='workId']", normalizer, is_all_anime=True)),
            ("crunchyroll", "Crunchyroll", "anime_only", "https://www.crunchyroll.com/videos/popular", "a[href*='/series/']",
             lambda s: parse_generic_top10(s, ".browse-card__title-link, a[href*='/series/']", normalizer, is_all_anime=True, exclude_words=["Watch", "Popular", "Sign In", "Log In", "Cookie", "Cookies"])),
        ]

        for key, name, ptype, url, wait_sel, parser_fn in targets:
            items = fetch_with_playwright(page, name, url, wait_sel, parser_fn)
            if items:
                platforms[key] = {"name": name, "type": ptype, "items": items}

        browser.close()

    data["updated_at"] = NOW.isoformat()
    data["date"] = TODAY
    data["season"] = season
    data["platforms"] = platforms

    archive_dates = list(dict.fromkeys(sorted(
        [f.replace(".json", "") for f in os.listdir(ARCHIVE_DIR) if f.endswith(".json")] + [TODAY],
        reverse=True,
    )))
    data["available_dates"] = archive_dates[:60]

    with open(LATEST_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    with open(os.path.join(ARCHIVE_DIR, f"{TODAY}.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    append_daily_history(TODAY, season, platforms)
    print("[DONE] Local fetch merged into latest.json")

    try:
        subprocess.run(["git", "add", "data/"], check=True)
        subprocess.run(["git", "commit", "-m", f"Local補完更新: {TODAY}"], check=False)
        subprocess.run(["git", "push"], check=True)
        print("[OK] Pushed to GitHub!")
    except Exception as e:
        print(f"[INFO] git push skipped or failed: {e}")


if __name__ == "__main__":
    main()
