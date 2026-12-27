import datetime
import json
import os
import re
import subprocess
import sys
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from normalizer import WorkNormalizer, append_daily_history

JST = datetime.timezone(datetime.timedelta(hours=9))
NOW = datetime.datetime.now(JST)
TODAY = NOW.strftime("%Y-%m-%d")
DATA_DIR = "data"
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
LATEST_PATH = os.path.join(DATA_DIR, "latest.json")
PROFILE_DIR = os.path.abspath("chrome_profile")
os.makedirs(ARCHIVE_DIR, exist_ok=True)
os.makedirs(PROFILE_DIR, exist_ok=True)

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


def _make_item(rank, raw, normalizer, is_all_anime=False):
    cid, ctitle, matched = resolve_with_fallback(raw, normalizer)
    return {
        "rank": rank,
        "canonical_id": cid,
        "canonical_title": ctitle,
        "title": ctitle,
        "raw_title": raw,
        "is_anime": True if is_all_anime else matched,
        "url": "",
    }


def _scroll_slowly(page, steps=4, px=700, wait_ms=1000):
    for i in range(1, steps + 1):
        try:
            page.evaluate(f"window.scrollTo(0, {px * i})")
            page.wait_for_timeout(wait_ms)
        except Exception:
            break


def _extract_titles_near_heading(page, heading_keywords, item_selectors, exclude_words=None):
    """指定の見出し（例: TOP10 / 日本）の直後にあるコンテナからタイトルを最大10件抽出"""
    exclude_words = exclude_words or []
    soup = BeautifulSoup(page.content(), "html.parser")
    container = None

    for kw in heading_keywords:
        for el in soup.find_all(["h1", "h2", "h3", "h4", "span", "div", "p"]):
            txt = el.get_text(" ", strip=True)
            if kw in txt and len(txt) <= 40:
                parent = el.parent
                if parent and parent.parent:
                    container = parent.parent
                elif parent:
                    container = parent
                break
        if container:
            break

    target_root = container if container else soup
    results = []
    seen = set()

    for sel in item_selectors:
        for el in target_root.select(sel):
            raw = ""
            if el.name == "img":
                raw = (el.get("alt") or "").strip()
            else:
                raw = (el.get("aria-label") or "").strip()
                if not raw:
                    img = el.select_one("img[alt]")
                    if img and img.get("alt", "").strip():
                        raw = img.get("alt", "").strip()
                if not raw:
                    raw = el.get_text(" ", strip=True)
            raw = re.sub(r"\s+", " ", raw).strip()
            if not raw or len(raw) < 2 or len(raw) > 100 or raw in seen:
                continue
            if any(w in raw for w in exclude_words):
                continue
            if raw.isdigit():
                continue
            seen.add(raw)
            results.append(raw)
            if len(results) >= 10:
                return results
    return results


def fetch_netflix_home(page, normalizer):
    url = "https://www.netflix.com/browse"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=40000)
        page.wait_for_timeout(6000)
        if "login" in page.url.lower():
            print("[WARN] Netflix: 未ログイン状態です。login_setup.bat でログインしてください。")
            return []
        _scroll_slowly(page, steps=5, px=600, wait_ms=1000)

        titles = _extract_titles_near_heading(
            page,
            heading_keywords=["今日のシリーズTOP10", "シリーズTOP10", "TOP10(日本)", "Top 10"],
            item_selectors=[
                "a[aria-label]",
                ".title-card-container a[aria-label]",
                ".slider-item img[alt]",
                "img[alt]",
            ],
            exclude_words=["Netflix", "プロフィール", "ホーム", "番組", "映画", "マイリスト", "再生", "詳細情報", "TOP10", "今日の"],
        )
        items = [_make_item(i + 1, t, normalizer) for i, t in enumerate(titles)]
        print(f"[OK] Netflix: {len(items)} items (url={page.url})")
        if not items:
            print("  [DEBUG] Netflix title:", page.title())
        return items
    except Exception as e:
        print(f"[ERROR] Netflix: {e}")
        return []


def fetch_disney_home(page, normalizer):
    url = "https://www.disneyplus.com/ja-jp/home"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=40000)
        page.wait_for_timeout(7000)
        if "login" in page.url.lower() or "identity" in page.url.lower():
            print("[WARN] Disney+: 未ログイン状態です。login_setup.bat でログインしてください。")
            return []
        _scroll_slowly(page, steps=5, px=600, wait_ms=1200)

        titles = _extract_titles_near_heading(
            page,
            heading_keywords=["今日のシリーズTOP10", "シリーズTOP10", "TOP10(日本)", "TOP10"],
            item_selectors=[
                "a[aria-label]",
                "a[data-testid*='set-item']",
                "img[alt]",
            ],
            exclude_words=["Disney+", "ディズニープラス", "ホーム", "検索", "ウォッチリスト", "プロフィール", "TOP10", "今日の"],
        )
        items = [_make_item(i + 1, t, normalizer) for i, t in enumerate(titles)]
        print(f"[OK] Disney+: {len(items)} items (url={page.url})")
        if not items:
            print("  [DEBUG] Disney+ title:", page.title())
        return items
    except Exception as e:
        print(f"[ERROR] Disney+: {e}")
        return []


def fetch_prime_home(page, normalizer):
    url = "https://www.amazon.co.jp/gp/video/storefront?tr=jp"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=40000)
        page.wait_for_timeout(6000)
        if "signin" in page.url.lower() or "ap/signin" in page.url.lower():
            print("[WARN] Prime Video: 未ログイン状態です。login_setup.bat でログインしてください。")
            return []
        _scroll_slowly(page, steps=5, px=600, wait_ms=1000)

        titles = _extract_titles_near_heading(
            page,
            heading_keywords=["TOP10(日本)", "日本のトップ10", "TOP10"],
            item_selectors=[
                "article a[aria-label]",
                "a[aria-label]",
                "img[alt]",
            ],
            exclude_words=["Prime Video", "Amazon", "ホーム", "映画", "TV番組", "マイアイテム", "ログイン", "TOP10", "すべて見る", "プライム"],
        )
        items = [_make_item(i + 1, t, normalizer) for i, t in enumerate(titles)]
        print(f"[OK] Prime Video: {len(items)} items (url={page.url})")
        if not items:
            print("  [DEBUG] Prime Video title:", page.title())
        return items
    except Exception as e:
        print(f"[ERROR] Prime Video: {e}")
        return []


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
            items.append(_make_item(len(items) + 1, raw, normalizer))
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

        for el in soup.select(".itemModule a .title, .itemModule .textContainer h3, a[href*='workId'] .title, .textContainer h3, .itemName, a[href*='workId']"):
            raw = el.get_text(" ", strip=True)
            if not raw or len(raw) < 2 or len(raw) > 100 or raw in seen:
                continue
            if any(w in raw for w in exclude_words):
                continue
            seen.add(raw)
            items.append(_make_item(len(items) + 1, raw, normalizer, is_all_anime=True))
            if len(items) >= 10:
                break

        if not items:
            for img in soup.select("img[alt]"):
                raw = img.get("alt", "").strip()
                if not raw or len(raw) < 2 or len(raw) > 100 or raw in seen:
                    continue
                if any(w in raw for w in exclude_words):
                    continue
                seen.add(raw)
                items.append(_make_item(len(items) + 1, raw, normalizer, is_all_anime=True))
                if len(items) >= 10:
                    break

        print(f"[OK] dアニメストア: {len(items)} items (page_title={page_title})")
        return items
    except Exception as e:
        print(f"[ERROR] dアニメストア: {e}")
        return []


def run_login_setup():
    """初回ログイン用モード：3つのタブを開いて待機"""
    print("=== 初回ログイン設定モード ===")
    print("開いたChromeで Netflix / Disney+ / Prime Video にそれぞれログインしてください。")
    print("3つともホーム画面が表示されたら、この黒い画面に戻って Enter キーを押してください。")
    with sync_playwright() as p:
        launch_args = ["--disable-blink-features=AutomationControlled", "--no-sandbox"]
        try:
            context = p.chromium.launch_persistent_context(
                PROFILE_DIR, headless=False, channel="chrome", args=launch_args,
                locale="ja-JP", viewport={"width": 1280, "height": 900},
            )
        except Exception:
            context = p.chromium.launch_persistent_context(
                PROFILE_DIR, headless=False, args=launch_args,
                locale="ja-JP", viewport={"width": 1280, "height": 900},
            )
        p1 = context.pages[0] if context.pages else context.new_page()
        p1.goto("https://www.netflix.com/browse")
        p2 = context.new_page()
        p2.goto("https://www.disneyplus.com/ja-jp/home")
        p3 = context.new_page()
        p3.goto("https://www.amazon.co.jp/gp/video/storefront?tr=jp")
        input("\nログインが完了したら Enter キーを押してください... ")
        context.close()
    print("[OK] ログイン情報を保存しました！これからは update_local.bat だけでOKです。")


def main():
    if "--login" in sys.argv:
        run_login_setup()
        return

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
            context = p.chromium.launch_persistent_context(
                PROFILE_DIR, headless=False, channel="chrome", args=launch_args,
                locale="ja-JP", viewport={"width": 1280, "height": 900},
            )
        except Exception:
            context = p.chromium.launch_persistent_context(
                PROFILE_DIR, headless=False, args=launch_args,
                locale="ja-JP", viewport={"width": 1280, "height": 900},
            )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.pages[0] if context.pages else context.new_page()

        netflix_items = fetch_netflix_home(page, normalizer)
        if netflix_items:
            platforms["netflix"] = {"name": "Netflix", "type": "overall", "items": netflix_items}

        disney_items = fetch_disney_home(page, normalizer)
        if disney_items:
            platforms["disney_plus"] = {"name": "Disney+", "type": "overall", "items": disney_items}

        prime_items = fetch_prime_home(page, normalizer)
        if prime_items:
            platforms["prime_video"] = {"name": "Prime Video", "type": "overall", "items": prime_items}

        abema_items = fetch_abema_ranking(page, normalizer)
        if abema_items:
            platforms["abema"] = {"name": "ABEMA", "type": "overall", "items": abema_items}

        danime_items = fetch_danime_ranking(page, normalizer)
        if danime_items:
            platforms["danime"] = {"name": "dアニメストア", "type": "anime_only", "items": danime_items}

        context.close()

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
