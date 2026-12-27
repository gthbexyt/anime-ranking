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


def fetch_abema_ranking(page, normalizer):
    """ABEMA の総合ランキングを取得"""
    url = "https://abema.tv/video/genre/ranking"
    badge_exact = {
        "ABEMA", "ランキング", "総合", "すべて見る", "ログイン", "登録", "プレミアム",
        "新着 最新話無料", "全話無料", "最新話無料", "新着 全話無料", "新着", "無料",
        "見放題", "一部無料", "独占", "先行", "ABEMAプレミアム", "レンタル",
    }
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(6000)
        page.evaluate("window.scrollTo(0, 1000)")
        page.wait_for_timeout(2000)
        page.evaluate("window.scrollTo(0, 2000)")
        page.wait_for_timeout(2000)
        soup = BeautifulSoup(page.content(), "html.parser")

        items = []
        seen = set()
        for el in soup.select("a[href*='/video/title/']"):
            raw = ""
            img = el.select_one("img[alt]")
            if img and img.get("alt", "").strip():
                raw = img.get("alt", "").strip()
            if not raw and el.get("aria-label", "").strip():
                raw = el.get("aria-label", "").strip()
            if not raw:
                raw = el.get_text(" ", strip=True)
            if not raw or len(raw) < 2 or len(raw) > 100 or raw in seen:
                continue
            if raw in badge_exact or re.fullmatch(r"(新着|無料|全話無料|最新話無料|見放題|独占|プレミアム|\s)+", raw):
                continue
            seen.add(raw)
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

        page_title = soup.title.string.strip() if soup.title and soup.title.string else "N/A"
        print(f"[OK] ABEMA: {len(items)} items (page_title={page_title})")
        return items
    except Exception as e:
        print(f"[ERROR] ABEMA: {e}")
        return []


def fetch_danime_ranking(page, normalizer):
    """dアニメストア：デイリーランキングページ（CR00000013）から直接取得"""
    url = "https://animestore.docomo.ne.jp/animestore/CR/CR00000013"
    exclude_words = ["ログイン", "新規会員登録", "ポイント", "アプリダウンロード", "メニュー", "dアニメストア", "マイページ", "選べる特典", "お知らせ", "キャンペーン"]
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(6000)
        page.evaluate("window.scrollTo(0, 800)")
        page.wait_for_timeout(2000)
        soup = BeautifulSoup(page.content(), "html.parser")

        page_title = soup.title.string.strip() if soup.title and soup.title.string else "N/A"
        items = []
        seen = set()

        # タイトル要素を優先的に探索
        for el in soup.select(".itemModule a .title, .itemModule .textContainer h3, a[href*='workId'] .title, .textContainer h3, .itemName, a[href*='workId']"):
            raw = el.get_text(" ", strip=True)
            if not raw or len(raw) < 2 or len(raw) > 100 or raw in seen:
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
                "is_anime": True,
                "url": "",
            })
            if len(items) >= 10:
                break

        # フォールバック：img の alt 属性から抽出
        if not items:
            for img in soup.select("img[alt]"):
                raw = img.get("alt", "").strip()
                if not raw or len(raw) < 2 or len(raw) > 100 or raw in seen:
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
                    "is_anime": True,
                    "url": "",
                })
                if len(items) >= 10:
                    break

        print(f"[OK] dアニメストア: {len(items)} items (page_title={page_title})")
        if len(items) == 0:
            print(f"  [DEBUG] dアニメ body snippet: {soup.get_text(' ', strip=True)[:220]}")
        return items
    except Exception as e:
        print(f"[ERROR] dアニメストア: {e}")
        return []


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
        launch_args = ["--disable-blink-features=AutomationControlled", "--no-sandbox"]
        try:
            browser = p.chromium.launch(headless=False, channel="chrome", args=launch_args)
        except Exception:
            browser = p.chromium.launch(headless=False, args=launch_args)

        context = browser.new_context(
            locale="ja-JP",
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()

        abema_items = fetch_abema_ranking(page, normalizer)
        if abema_items:
            platforms["abema"] = {"name": "ABEMA", "type": "overall", "items": abema_items}

        danime_items = fetch_danime_ranking(page, normalizer)
        if danime_items:
            platforms["danime"] = {"name": "dアニメストア", "type": "anime_only", "items": danime_items}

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
