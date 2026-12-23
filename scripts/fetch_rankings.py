import datetime
import json
import os
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from normalizer import WorkNormalizer, append_daily_history

JST = datetime.timezone(datetime.timedelta(hours=9))
NOW = datetime.datetime.now(JST)
TODAY = NOW.strftime("%Y-%m-%d")
DATA_DIR = "data"
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
os.makedirs(ARCHIVE_DIR, exist_ok=True)


def get_current_season(dt: datetime.datetime) -> str:
    m = dt.month
    if m in (1, 2, 3):
        s = "winter"
    elif m in (4, 5, 6):
        s = "spring"
    elif m in (7, 8, 9):
        s = "summer"
    else:
        s = "fall"
    return f"{dt.year}-{s}"


def fetch_myanimelist_top10():
    # 1. まず Jikan API (MyAnimeList) を試行
    url = "https://api.jikan.moe/v4/top/anime?filter=airing&limit=10"
    try:
        res = requests.get(url, timeout=15)
        res.raise_for_status()
        data = res.json().get("data", [])
        if data:
            items = []
            for idx, entry in enumerate(data, start=1):
                mal_id = entry.get("mal_id")
                title = entry.get("title_japanese") or entry.get("title")
                items.append({
                    "rank": idx,
                    "canonical_id": f"mal_{mal_id}" if mal_id else None,
                    "canonical_title": title,
                    "title": title,
                    "raw_title": title,
                    "is_anime": True,
                    "url": entry.get("url", ""),
                    "score": entry.get("score"),
                })
            print(f"[OK] MyAnimeList (Jikan): {len(items)} items")
            return items
    except Exception as e:
        print(f"[WARN] Jikan API failed, switching to AniList API: {e}")

    # 2. 失敗時は AniList GraphQL API から放送中トレンドTOP10を取得
    query = """
    query {
      Page(page: 1, perPage: 10) {
        media(type: ANIME, status: RELEASING, sort: TRENDING_DESC) {
          idMal
          title { native romaji english }
          siteUrl
          averageScore
        }
      }
    }
    """
    try:
        res = requests.post("https://graphql.anilist.co", json={"query": query}, timeout=15)
        res.raise_for_status()
        media = res.json().get("data", {}).get("Page", {}).get("media", [])
        items = []
        for idx, m in enumerate(media, start=1):
            t = m.get("title", {})
            title = t.get("native") or t.get("romaji") or t.get("english") or ""
            mal_id = m.get("idMal")
            items.append({
                "rank": idx,
                "canonical_id": f"mal_{mal_id}" if mal_id else None,
                "canonical_title": title,
                "title": title,
                "raw_title": title,
                "is_anime": True,
                "url": m.get("siteUrl", ""),
                "score": m.get("averageScore"),
            })
        print(f"[OK] MyAnimeList (AniList fallback): {len(items)} items")
        return items
    except Exception as e:
        print(f"[ERROR] AniList API also failed: {e}")
        return []


def fetch_with_playwright(page, name, url, wait_selector, parser_fn, wait_ms=5000):
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(wait_ms)
        if wait_selector:
            try:
                page.wait_for_selector(wait_selector, timeout=8000)
            except Exception:
                pass
        soup = BeautifulSoup(page.content(), "html.parser")
        items = parser_fn(soup)
        page_title = soup.title.string.strip() if soup.title and soup.title.string else "N/A"
        print(f"[OK] {name}: {len(items)} items (page_title={page_title})")
        if len(items) == 0:
            print(f"  [DEBUG] {name} body snippet: {soup.get_text(' ', strip=True)[:200]}")
        return items
    except Exception as e:
        print(f"[ERROR] Fetch failed for {name} ({url}): {e}")
        return []


def parse_generic_top10(soup, selector, normalizer, unmatched, is_all_anime=False, exclude_words=None):
    exclude_words = exclude_words or []
    items = []
    seen = set()
    elements = soup.select(selector)
    for el in elements:
        raw = el.get_text(" ", strip=True)
        if not raw or len(raw) < 2 or len(raw) > 120 or raw in seen:
            continue
        if any(w in raw for w in exclude_words):
            continue
        seen.add(raw)
        cid, ctitle, matched = normalizer.resolve(raw)
        is_anime = True if is_all_anime else matched
        if not matched and raw:
            unmatched.append(raw)
        items.append({
            "rank": len(items) + 1,
            "canonical_id": cid,
            "canonical_title": ctitle,
            "title": ctitle,
            "raw_title": raw,
            "is_anime": is_anime,
            "url": "",
        })
        if len(items) >= 10:
            break
    return items


def parse_flixpatrol_tv(soup, normalizer, unmatched):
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
        cid, ctitle, matched = normalizer.resolve(raw)
        if not matched:
            unmatched.append(raw)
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


def load_previous_data():
    files = sorted(
        [f for f in os.listdir(ARCHIVE_DIR) if f.endswith(".json") and f < f"{TODAY}.json"],
        reverse=True,
    )
    if not files:
        return {}
    try:
        with open(os.path.join(ARCHIVE_DIR, files[0]), "r", encoding="utf-8") as f:
            return json.load(f).get("platforms", {})
    except Exception:
        return {}


def apply_diff_marks(current_items, prev_items):
    prev_map = {
        (item.get("canonical_id") or item["title"]): item["rank"]
        for item in prev_items
        if item.get("is_anime")
    }
    for item in current_items:
        if not item.get("is_anime"):
            item["status"] = "excluded"
            item["diff"] = 0
            continue
        key = item.get("canonical_id") or item["title"]
        if key not in prev_map:
            item["status"] = "new"
            item["diff"] = 0
        else:
            diff = prev_map[key] - item["rank"]
            item["diff"] = diff
            item["status"] = "up" if diff > 0 else ("down" if diff < 0 else "stay")
    return current_items


def main():
    season = get_current_season(NOW)
    normalizer = WorkNormalizer()
    unmatched = []

    platforms = {
        "myanimelist": {"name": "MyAnimeList", "type": "anime_only", "items": fetch_myanimelist_top10()},
        "netflix": {"name": "Netflix", "type": "overall", "items": []},
        "prime_video": {"name": "Prime Video", "type": "overall", "items": []},
        "abema": {"name": "ABEMA", "type": "overall", "items": []},
        "unext": {"name": "U-NEXT", "type": "overall", "items": []},
        "hulu": {"name": "Hulu", "type": "overall", "items": []},
        "danime": {"name": "dアニメストア", "type": "anime_only", "items": []},
        "disney_plus": {"name": "Disney+", "type": "overall", "items": []},
        "anime_trending": {"name": "Anime Trending", "type": "anime_only", "items": []},
        "crunchyroll": {"name": "Crunchyroll", "type": "anime_only", "items": []},
    }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="ja-JP",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        )
        page = context.new_page()

        # FlixPatrol（日本・TV Shows）
        platforms["netflix"]["items"] = fetch_with_playwright(
            page, "Netflix", "https://flixpatrol.com/top10/netflix/japan/", "table",
            lambda s: parse_flixpatrol_tv(s, normalizer, unmatched),
        )
        platforms["prime_video"]["items"] = fetch_with_playwright(
            page, "Prime Video", "https://flixpatrol.com/top10/amazon-prime/japan/", "table",
            lambda s: parse_flixpatrol_tv(s, normalizer, unmatched),
        )
        platforms["disney_plus"]["items"] = fetch_with_playwright(
            page, "Disney+", "https://flixpatrol.com/top10/disney/japan/", "table",
            lambda s: parse_flixpatrol_tv(s, normalizer, unmatched),
        )

        # 国内サイト
        platforms["unext"]["items"] = fetch_with_playwright(
            page, "U-NEXT", "https://video.unext.jp/ranking", "a[href*='/title/']",
            lambda s: parse_generic_top10(s, "a[href*='/title/']", normalizer, unmatched),
        )
        platforms["abema"]["items"] = fetch_with_playwright(
            page, "ABEMA", "https://abema.tv/video/genre/ranking", "a[href*='/video/title/']",
            lambda s: parse_generic_top10(s, "a[href*='/video/title/'], h3", normalizer, unmatched),
        )
        platforms["danime"]["items"] = fetch_with_playwright(
            page, "dアニメストア", "https://animestore.docomo.ne.jp/animestore/CF/ranking_daily", "a[href*='workId']",
            lambda s: parse_generic_top10(
                s,
                ".itemModule a .title, a[href*='workId'] .title, a[href*='workId'], .textContainer h3",
                normalizer,
                unmatched,
                is_all_anime=True,
                exclude_words=["ログイン", "新規会員登録", "ポイント", "アプリダウンロード", "メニュー"],
            ),
            wait_ms=6000,
        )
        platforms["hulu"]["items"] = fetch_with_playwright(
            page, "Hulu", "https://www.hulu.jp/rankings", "a[href*='/title/'], h3",
            lambda s: parse_generic_top10(
                s,
                "a[href*='/title/'], a[href*='/watch/'], .title, h3, [class*='title']",
                normalizer,
                unmatched,
                exclude_words=["Hulu", "ログイン", "登録", "ヘルプ"],
            ),
            wait_ms=6000,
        )

        # 海外サイト
        platforms["anime_trending"]["items"] = fetch_with_playwright(
            page, "Anime Trending", "https://www.anitrendz.com/charts/top-anime", ".entry-title, .at-mcc-entry",
            lambda s: parse_generic_top10(
                s,
                ".entry-title, .at-mcc-entry .entry-title, [class*='entry-title'], h3, h4",
                normalizer,
                unmatched,
                is_all_anime=True,
                exclude_words=["ANIME TRENDING", "CHARTS", "POLLS", "AWARDS", "NEWS"],
            ),
            wait_ms=6000,
        )
        platforms["crunchyroll"]["items"] = fetch_with_playwright(
            page, "Crunchyroll", "https://www.crunchyroll.com/videos/popular", "a[href*='/series/']",
            lambda s: parse_generic_top10(
                s,
                "h4, .browse-card__title-link, a[href*='/series/']",
                normalizer,
                unmatched,
                is_all_anime=True,
                exclude_words=["Watch", "Popular", "Sign In", "Log In"],
            ),
            wait_ms=6000,
        )
        browser.close()

    prev_platforms = load_previous_data()
    for key, pdata in platforms.items():
        pdata["items"] = apply_diff_marks(pdata["items"], prev_platforms.get(key, {}).get("items", []))

    normalizer.save_unmatched_log(unmatched)
    append_daily_history(TODAY, season, platforms)

    archive_dates = list(dict.fromkeys(sorted(
        [f.replace(".json", "") for f in os.listdir(ARCHIVE_DIR) if f.endswith(".json")] + [TODAY],
        reverse=True,
    )))

    output = {
        "updated_at": NOW.isoformat(),
        "date": TODAY,
        "season": season,
        "available_dates": archive_dates[:60],
        "platforms": platforms,
    }
    with open(os.path.join(DATA_DIR, "latest.json"), "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    with open(os.path.join(ARCHIVE_DIR, f"{TODAY}.json"), "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"[DONE] Saved rankings for {TODAY}")


if __name__ == "__main__":
    main()
