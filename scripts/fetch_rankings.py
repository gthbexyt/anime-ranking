import datetime
import json
import os
import re
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from normalizer import WorkNormalizer, append_daily_history

JST = datetime.timezone(datetime.timedelta(hours=9))
NOW = datetime.datetime.now(JST)
TODAY = NOW.strftime("%Y-%m-%d")
DATA_DIR = "data"
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
TV_ASAHI_PATH = os.path.join(DATA_DIR, "tv_asahi_works.json")
WORKS_MASTER_PATH = os.path.join(DATA_DIR, "works_master.json")
os.makedirs(ARCHIVE_DIR, exist_ok=True)

TV_ASAHI_URLS = [
    "https://www.tv-asahi.co.jp/anime/",
    "https://www.tv-asahi.co.jp/numanimation/",
    "https://www.tv-asahi.co.jp/imanimation/",
    "https://www.tv-asahi.co.jp/imanimation_w/",
    "https://www.tv-asahi.co.jp/picoani/program/",
]

# ローカル補完（update_local.bat）が必要なPF（0件でも前日データを引き継がない）
LOCAL_ONLY_PFS = {"netflix", "prime_video", "disney_plus", "abema", "danime"}

# 辞書（works_master.json）に未登録の長期・定番アニメ・表記揺れ用の補完リスト
KNOWN_ANIME_FALLBACK = [
    ("名探偵コナン", "mal_235", "名探偵コナン"),
    ("ダイヤのA actⅡ -Second Season-", "daiya_act2_s2", "ダイヤのA actⅡ -Second Season-"),
    ("ダイヤのA actII -Second Season-", "daiya_act2_s2", "ダイヤのA actⅡ -Second Season-"),
    ("ダイヤのA actⅡ", "daiya_act2", "ダイヤのA actⅡ"),
    ("ダイヤのA actII", "daiya_act2", "ダイヤのA actⅡ"),
    ("ダイヤのA", "mal_18689", "ダイヤのA"),
    ("東京リベンジャーズ 三天戦争編", "tokyo_revengers", "東京リベンジャーズ 三天戦争編"),
    ("東京リベンジャーズ", "tokyo_revengers", "東京リベンジャーズ 三天戦争編"),
    ("Tokyo Revengers", "tokyo_revengers", "東京リベンジャーズ 三天戦争編"),
    ("ツイステッドワンダーランド", "twisted_wonderland", "ディズニー ツイステッドワンダーランド ザ アニメーション"),
    ("Twisted Wonderland", "twisted_wonderland", "ディズニー ツイステッドワンダーランド ザ アニメーション"),
    ("らんま1/2", "ranma_half", "らんま1/2"),
    ("Ranma 1/2", "ranma_half", "らんま1/2"),
    ("Ranma ½", "ranma_half", "らんま1/2"),
]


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


def update_works_master(season_str: str):
    """AniList API から今期アニメ上位50件を取得し、data/works_master.json に未登録作品・別名を自動追記する。"""
    year_str, season_name = season_str.split("-")
    year = int(year_str)
    season_enum = season_name.upper()

    # 既存の works_master.json を読み込み
    raw_data = None
    works_list = []
    if os.path.exists(WORKS_MASTER_PATH):
        try:
            with open(WORKS_MASTER_PATH, "r", encoding="utf-8") as f:
                raw_data = json.load(f)
            if isinstance(raw_data, list):
                works_list = raw_data
            elif isinstance(raw_data, dict):
                works_list = raw_data.get("works", [])
        except Exception as e:
            print(f"[WARN] Could not load {WORKS_MASTER_PATH}: {e}")
            return

    by_id = {w.get("canonical_id"): w for w in works_list if w.get("canonical_id")}

    query = """
    query ($season: MediaSeason, $seasonYear: Int) {
      Page(page: 1, perPage: 50) {
        media(season: $season, seasonYear: $seasonYear, type: ANIME, sort: POPULARITY_DESC) {
          id
          idMal
          title {
            native
            romaji
            english
          }
          synonyms
        }
      }
    }
    """
    try:
        res = requests.post(
            "https://graphql.anilist.co",
            json={"query": query, "variables": {"season": season_enum, "seasonYear": year}},
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=20,
        )
        res.raise_for_status()
        media_list = res.json().get("data", {}).get("Page", {}).get("media", [])
    except Exception as e:
        print(f"[WARN] update_works_master API failed: {e}")
        return

    added_works = 0
    added_aliases = 0

    for m in media_list:
        mal_id = m.get("idMal")
        al_id = m.get("id")
        cid = f"mal_{mal_id}" if mal_id else (f"anilist_{al_id}" if al_id else None)
        if not cid:
            continue

        titles = m.get("title") or {}
        native = (titles.get("native") or "").strip()
        romaji = (titles.get("romaji") or "").strip()
        english = (titles.get("english") or "").strip()
        synonyms = [str(s).strip() for s in (m.get("synonyms") or []) if str(s).strip()]

        canonical_title = native or english or romaji
        if not canonical_title:
            continue

        candidates = []
        for c in [native, romaji, english] + synonyms:
            if c and len(c) >= 2 and c not in candidates:
                candidates.append(c)

        if cid in by_id:
            entry = by_id[cid]
            existing_aliases = list(entry.get("aliases", []))
            existing_lower = {a.lower() for a in existing_aliases}
            if entry.get("canonical_title"):
                existing_lower.add(entry["canonical_title"].lower())
            for c in candidates:
                if c.lower() not in existing_lower:
                    existing_aliases.append(c)
                    existing_lower.add(c.lower())
                    added_aliases += 1
            entry["aliases"] = existing_aliases
        else:
            aliases = [c for c in candidates if c.lower() != canonical_title.lower()]
            new_entry = {
                "canonical_id": cid,
                "canonical_title": canonical_title,
                "aliases": aliases,
            }
            works_list.append(new_entry)
            by_id[cid] = new_entry
            added_works += 1

    if added_works == 0 and added_aliases == 0:
        print(f"[OK] works_master.json is up to date (0 changes)")
        return

    try:
        if isinstance(raw_data, list):
            out = works_list
        elif isinstance(raw_data, dict):
            raw_data["works"] = works_list
            raw_data["updated_at"] = TODAY
            out = raw_data
        else:
            out = {"updated_at": TODAY, "works": works_list}

        with open(WORKS_MASTER_PATH, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        print(f"[OK] Updated {WORKS_MASTER_PATH}: +{added_works} works, +{added_aliases} aliases")
    except Exception as e:
        print(f"[ERROR] Failed to save {WORKS_MASTER_PATH}: {e}")


def clean_title_noise(text: str) -> str:
    t = re.sub(r"[\s\u3000]+", " ", str(text or "")).strip()
    t = re.sub(r"\s+Thumbnail$", "", t, flags=re.IGNORECASE)
    # 末尾の「第○話」「#○」「順位数字（例: VIVANT(2026) 1）」を除去
    t = re.sub(r"[\s\u3000]+(?:第?\d+話|#\d+|\d+)$", "", t)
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
    cleaned = clean_title_noise(raw)
    norm_raw = normalize_for_fuzzy(cleaned)

    # 総集編・特別総集編・ダイジェスト判定を一番先頭で行い、通常版に吸い込まれるのを防ぐ
    recap_match = re.match(r"^(総集編|特別総集編|ダイジェスト)[\s\u3000・:：]*(.+)$", cleaned)
    if recap_match:
        prefix = recap_match.group(1)
        base_raw = recap_match.group(2).strip()
        base_cid, _, base_matched = resolve_with_fallback(base_raw, normalizer)
        if base_matched:
            return f"{base_cid}_recap", f"{prefix} {base_raw}", True
        return None, f"{prefix} {base_raw}", False

    for keyword, fb_cid, fb_title in KNOWN_ANIME_FALLBACK:
        if keyword.lower() in cleaned.lower() or normalize_for_fuzzy(keyword) in norm_raw:
            return fb_cid, fb_title, True

    cid, ctitle, matched = normalizer.resolve(raw)
    if matched:
        return cid, ctitle, True

    if cleaned != raw:
        cid, ctitle, matched = normalizer.resolve(cleaned)
        if matched:
            return cid, ctitle, True

    en_base = strip_english_season_suffix(cleaned)
    if en_base and en_base != cleaned:
        cid, ctitle, matched = normalizer.resolve(en_base)
        if matched:
            return cid, ctitle, True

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


def update_tv_asahi_works(normalizer: WorkNormalizer, season: str):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "ja-JP,ja;q=0.9",
    }
    noise_words = (
        "テレビ朝日", "tv asahi", "numanimation", "imanimation", "アニメ", "バックナンバー",
        "backnumber", "back number", "放送", "毎週", "土曜", "金曜", "日曜", "深夜",
        "公式サイト", "公式", "特設", "ニュース", "news", "一覧", "もっと見る", "more",
        "詳しく", "はこちら", "トップ", "top", "home", "ホーム", "番組表", "tver",
        "abema", "telasa", "テラサ", "プライバシー", "利用規約", "お問い合わせ",
        "著作権", "コピーライト", "sns", "twitter", "x", "youtube", "tiktok",
        "instagram", "シェア", "share", "メニュー", "menu", "閉じる", "close",
    )

    existing = {}
    keywords = set()
    if os.path.exists(TV_ASAHI_PATH):
        try:
            with open(TV_ASAHI_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
                for kw in existing.get("keywords", []):
                    k = str(kw).strip()
                    if len(k) >= 2:
                        keywords.add(k)
        except Exception as e:
            print(f"[WARN] Could not load existing {TV_ASAHI_PATH}: {e}")

    def _clean_kw(raw: str) -> str:
        t = re.sub(r"\s+", " ", raw).strip()
        t = re.sub(r"^(?:TVアニメ|アニメ|映画|劇場版|『|「)", "", t).strip()
        t = re.sub(r"(?:』|」|公式サイト|公式|TVアニメ)$", "", t).strip()
        return t

    def _is_valid_kw(t: str) -> bool:
        if not t or len(t) < 2 or len(t) > 60:
            return False
        low = t.lower()
        if any(nw == low for nw in noise_words):
            return False
        if any(p in low for p in ("http://", "https://", "毎週", "よる", "あさ", "深夜", "著作権", "copyright", "©")):
            return False
        if re.fullmatch(r"[\d\s\./\-:：年月日時分秒クール]+", t):
            return False
        return True

    before_count = len(keywords)
    for url in TV_ASAHI_URLS:
        try:
            res = requests.get(url, headers=headers, timeout=20)
            res.raise_for_status()
            res.encoding = res.apparent_encoding or "utf-8"
            soup = BeautifulSoup(res.text, "html.parser")

            candidates = []
            for el in soup.select("h1, h2, h3, h4, .title, .name, a[href], img[alt]"):
                raw = el.get("alt", "") if el.name == "img" else el.get_text(" ", strip=True)
                t = _clean_kw(raw)
                if _is_valid_kw(t):
                    candidates.append(t)

            for cand in candidates:
                cid, ctitle, matched = resolve_with_fallback(cand, normalizer)
                if matched and ctitle:
                    keywords.add(ctitle)
                    keywords.add(cand)
                elif len(cand) <= 40 and not any(nw in cand.lower() for nw in ("バックナンバー", "番組", "こちら", "一覧", "詳しく")):
                    if re.search(r"[ぁ-んァ-ヶ一-龥A-Za-z]", cand):
                        keywords.add(cand)

            print(f"[OK] TV Asahi scan ({url}): scanned {len(candidates)} candidates")
        except Exception as e:
            print(f"[WARN] TV Asahi scan failed ({url}): {e}")

    by_season = dict(existing.get("by_season", {}))
    existing_season_list = by_season.get(season)

    # 今期のリストが未登録なら、スキャンで見つかった候補＋レギュラー枠で自動初期化
    if not existing_season_list:
        auto_list = []
        for kw in sorted(keywords):
            if kw in ("ドラえもん", "クレヨンしんちゃん") or kw in existing.get("slot_map", {}):
                continue
            auto_list.append(kw)
        for reg in ("ドラえもん", "クレヨンしんちゃん"):
            if reg not in auto_list:
                auto_list.append(reg)
        by_season[season] = auto_list
        display_order = auto_list
    else:
        display_order = existing_season_list

    sorted_keywords = sorted(keywords)
    payload = {
        "sources": existing.get("sources") or TV_ASAHI_URLS,
        "updated_at": TODAY,
        "keywords": sorted_keywords,
        "exclude_keywords": existing.get("exclude_keywords", ["animazing", "アニメイジング"]),
        "slot_map": existing.get("slot_map", {}),
        "display_order": display_order,
        "by_season": by_season,
    }
    try:
        with open(TV_ASAHI_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"[OK] Saved {TV_ASAHI_PATH}: {len(sorted_keywords)} keywords (+{len(sorted_keywords) - before_count} new)")
    except Exception as e:
        print(f"[ERROR] Failed to save {TV_ASAHI_PATH}: {e}")


def fetch_myanimelist_top10(season_str: str, normalizer: WorkNormalizer):
    year, season_name = season_str.split("-")
    url = f"https://myanimelist.net/anime/season/{year}/{season_name}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    id_to_ja = {w["canonical_id"]: w["canonical_title"] for w in normalizer.works if w.get("canonical_id")}

    try:
        res = requests.get(url, headers=headers, timeout=20)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")

        items = []
        seen = set()
        for card in soup.select(".seasonal-anime"):
            link = card.select_one(".h2_anime_title a, h2.h2_anime_title a, .link-title")
            if not link:
                continue
            raw_title = link.get_text(strip=True)
            href = link.get("href", "")
            if not raw_title or raw_title in seen:
                continue
            seen.add(raw_title)

            mal_id = None
            if "/anime/" in href:
                parts = href.split("/anime/")
                if len(parts) > 1:
                    first = parts[1].split("/")[0]
                    if first.isdigit():
                        mal_id = first

            cid = f"mal_{mal_id}" if mal_id else None
            if cid and cid in id_to_ja:
                display_title = id_to_ja[cid]
            else:
                resolved_cid, resolved_title, matched = resolve_with_fallback(raw_title, normalizer)
                cid = resolved_cid if matched else cid
                display_title = resolved_title if matched else raw_title

            score_el = card.select_one(".score-label, .score")
            score_text = score_el.get_text(strip=True) if score_el else None

            items.append({
                "rank": len(items) + 1,
                "canonical_id": cid,
                "canonical_title": display_title,
                "title": display_title,
                "raw_title": raw_title,
                "is_anime": True,
                "url": href,
                "score": score_text,
            })
            if len(items) >= 10:
                break

        print(f"[OK] MyAnimeList ({url}): {len(items)} items")
        return items
    except Exception as e:
        print(f"[ERROR] MyAnimeList ({url}): {e}")
        return []


def fetch_anilist_trending_top10(season_str: str, normalizer: WorkNormalizer):
    year_str, season_name = season_str.split("-")
    year = int(year_str)
    season_enum = season_name.upper()
    id_to_ja = {w["canonical_id"]: w["canonical_title"] for w in normalizer.works if w.get("canonical_id")}

    query = """
    query ($season: MediaSeason, $seasonYear: Int) {
      Page(page: 1, perPage: 10) {
        media(season: $season, seasonYear: $seasonYear, type: ANIME, sort: TRENDING_DESC) {
          id
          idMal
          title {
            native
            romaji
            english
          }
          siteUrl
          averageScore
        }
      }
    }
    """
    try:
        res = requests.post(
            "https://graphql.anilist.co",
            json={"query": query, "variables": {"season": season_enum, "seasonYear": year}},
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=20,
        )
        res.raise_for_status()
        media_list = res.json().get("data", {}).get("Page", {}).get("media", [])

        items = []
        for idx, m in enumerate(media_list, start=1):
            titles = m.get("title") or {}
            raw_title = titles.get("native") or titles.get("english") or titles.get("romaji") or ""
            if not raw_title:
                continue

            mal_id = m.get("idMal")
            cid = f"mal_{mal_id}" if mal_id else None
            if cid and cid in id_to_ja:
                display_title = id_to_ja[cid]
            else:
                resolved_cid, resolved_title, matched = resolve_with_fallback(raw_title, normalizer)
                if not matched and titles.get("english"):
                    resolved_cid, resolved_title, matched = resolve_with_fallback(titles["english"], normalizer)
                if not matched and titles.get("romaji"):
                    resolved_cid, resolved_title, matched = resolve_with_fallback(titles["romaji"], normalizer)
                cid = resolved_cid if matched else cid
                display_title = resolved_title if matched else raw_title

            items.append({
                "rank": idx,
                "canonical_id": cid,
                "canonical_title": display_title,
                "title": display_title,
                "raw_title": raw_title,
                "is_anime": True,
                "url": m.get("siteUrl", ""),
                "score": str(m["averageScore"]) if m.get("averageScore") else None,
            })

        print(f"[OK] AniList (API {year}-{season_enum}): {len(items)} items")
        return items
    except Exception as e:
        print(f"[ERROR] AniList API: {e}")
        return []


def fetch_anime_corner_top10(normalizer: WorkNormalizer):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    }
    try:
        index_res = requests.get(
            "https://animecorner.me/category/anime-corner/rankings/anime-of-the-week/",
            headers=headers,
            timeout=20,
        )
        index_res.raise_for_status()
        index_soup = BeautifulSoup(index_res.text, "html.parser")

        article_url = None
        for a in index_soup.select("a[href]"):
            href = a.get("href", "")
            text = a.get_text(" ", strip=True)
            if "anime-rankings" in href.lower() and (
                "week" in href.lower() or "week" in text.lower() or "top 10" in text.lower()
            ):
                article_url = href
                break

        if not article_url:
            print("[WARN] Anime Corner: 最新チャート記事が見つかりませんでした")
            return []

        art_res = requests.get(article_url, headers=headers, timeout=20)
        art_res.raise_for_status()
        art_soup = BeautifulSoup(art_res.text, "html.parser")

        table = art_soup.select_one("figure.wp-block-table table") or art_soup.select_one("table.has-fixed-layout") or art_soup.select_one("table")
        if not table:
            print(f"[WARN] Anime Corner ({article_url}): table が見つかりません")
            return []

        all_rows = table.select("tbody tr") or table.select("tr")
        items = []
        seen = set()

        for row in all_rows:
            cells = row.select("td, th")
            if len(cells) < 2:
                continue
            c0 = re.sub(r"\s+", " ", cells[0].get_text(" ", strip=True)).strip()
            c1 = re.sub(r"\s+", " ", cells[1].get_text(" ", strip=True)).strip()
            if c0.lower() in ("rank", "#", "no", "position") or c1.lower() in ("title", "anime", "name"):
                continue

            m_rank = re.search(r"(\d{1,2})", c0)
            if m_rank:
                rank_num = int(m_rank.group(1))
                title_txt = c1
            else:
                rank_num = len(items) + 1
                title_txt = c0 if len(c0) >= 2 and not c0.isdigit() else c1

            if not title_txt or title_txt in seen:
                continue
            seen.add(title_txt)

            cid, ctitle, _ = resolve_with_fallback(title_txt, normalizer)
            score_txt = cells[2].get_text(" ", strip=True) if len(cells) >= 3 else None
            items.append({
                "rank": rank_num,
                "canonical_id": cid,
                "canonical_title": ctitle,
                "title": ctitle,
                "raw_title": title_txt,
                "is_anime": True,
                "url": article_url,
                "score": score_txt,
            })
            if len(items) >= 10:
                break

        print(f"[OK] Anime Corner ({article_url}): {len(items)} items")
        return items
    except Exception as e:
        print(f"[ERROR] Anime Corner: {e}")
        return []


def fetch_with_playwright(page, name, url, wait_selector, parser_fn, wait_ms=7000, scroll=True):
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(wait_ms)
        if scroll:
            try:
                page.evaluate("window.scrollTo(0, 800)")
                page.wait_for_timeout(2000)
                page.evaluate("window.scrollTo(0, 1600)")
                page.wait_for_timeout(2000)
            except Exception:
                pass
        if wait_selector:
            try:
                page.wait_for_selector(wait_selector, timeout=6000)
            except Exception:
                pass
        soup = BeautifulSoup(page.content(), "html.parser")
        items = parser_fn(soup)
        page_title = soup.title.string.strip() if soup.title and soup.title.string else "N/A"
        print(f"[OK] {name}: {len(items)} items (page_title={page_title})")
        return items
    except Exception as e:
        print(f"[ERROR] Fetch failed for {name} ({url}): {e}")
        return []


def fetch_danime_via_api_or_page(page, normalizer, unmatched):
    api_urls = [
        "https://animestore.docomo.ne.jp/animestore/rest/WS000105?rankingType=1&length=10",
        "https://animestore.docomo.ne.jp/animestore/rest/WS000105?rankingType=2&length=10",
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Referer": "https://animestore.docomo.ne.jp/animestore/CF/ranking_daily",
    }
    for api_url in api_urls:
        try:
            res = requests.get(api_url, headers=headers, timeout=15)
            if res.status_code == 200:
                data = res.json()
                work_list = data.get("data", {}).get("workList") or data.get("workList") or []
                if work_list:
                    items = []
                    for w in work_list[:10]:
                        raw = (w.get("workInfo", {}).get("workTitle") or w.get("workTitle") or w.get("title") or "").strip()
                        if not raw:
                            continue
                        cid, ctitle, _ = resolve_with_fallback(raw, normalizer)
                        items.append({
                            "rank": len(items) + 1,
                            "canonical_id": cid,
                            "canonical_title": ctitle,
                            "title": ctitle,
                            "raw_title": clean_title_noise(raw),
                            "is_anime": True,
                            "url": "",
                        })
                    if items:
                        print(f"[OK] dアニメストア (API): {len(items)} items")
                        return items
        except Exception:
            pass

    return fetch_with_playwright(
        page, "dアニメストア", "https://animestore.docomo.ne.jp/animestore/CF/ranking_daily", "a[href*='workId']",
        lambda s: parse_danime_ranking(s, normalizer, unmatched),
        wait_ms=8000, scroll=True,
    )


def parse_generic_top10(soup, selector, normalizer, unmatched, is_all_anime=False, exclude_words=None):
    exclude_words = exclude_words or []
    items = []
    seen = set()
    for el in soup.select(selector):
        raw = clean_title_noise(el.get_text(" ", strip=True))
        if not raw or len(raw) < 2 or len(raw) > 200 or raw in seen:
            continue
        if any(w in raw for w in exclude_words):
            continue
        seen.add(raw)
        cid, ctitle, matched = resolve_with_fallback(raw, normalizer)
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


def parse_hulu_ranking(soup, normalizer, unmatched):
    exclude_exact = {
        "すべて見る", "総合ランキング", "ランキング", "ログイン", "新規登録",
        "Hulu", "ヘルプ", "ご利用", "お知らせ", "お探しのページが見つかりません", "トップ",
        "レンタル", "レンタル／購入", "HBO", "HBO Max", "海外ドラマ", "国内ドラマ",
        "アニメ", "アイドル", "アイドル／アーティスト", "洋画", "邦画", "韓国",
        "韓国／アジア", "バラエティ", "ライブTV", "見逃し・定期配信作品", "特集",
        "キッズ", "コミック", "無料／割引", "少年／青年", "少女／女性", "総合",
        "ドキュメンタリー", "対応機種や視聴方法はこちらから", "アプリ設定",
        "ニュース＆インフォメーション", "会社概要", "特定商取引法に基づく表示",
        "資金決済法に基づく表示", "プライバシーポリシー", "利用規約", "よくある質問",
        "お問い合わせ", "採用", "プレスリリース", "heroImage", "ABJ Mark", "ABJ",
        "検索", "次へ", "前へ", "もっと見る", "デイリー", "ウィークリー", "マンスリー",
        "今日の人気順", "今週の人気順", "今月の人気順", "人気順",
    }
    items = []
    seen = set()

    for el in soup.select("[aria-label], a[href]"):
        raw = clean_title_noise((el.get("aria-label") or el.get_text(" ", strip=True) or "").strip())
        href = el.get("href", "") if el.name == "a" else ""
        if href.startswith("/display/") or href.startswith("#") or href in ("/", "/signup", "/login", "/about/", "/store"):
            continue
        if not raw or len(raw) < 2 or len(raw) > 200 or raw in seen:
            continue
        if raw in exclude_exact:
            continue
        seen.add(raw)
        cid, ctitle, matched = resolve_with_fallback(raw, normalizer)
        if not matched:
            unmatched.append(raw)
        items.append({
            "rank": len(items) + 1,
            "canonical_id": cid,
            "canonical_title": ctitle,
            "title": ctitle,
            "raw_title": raw,
            "is_anime": matched,
            "url": href,
        })
        if len(items) >= 10:
            return items
    return items


def parse_danime_ranking(soup, normalizer, unmatched):
    exclude_words = [
        "ログイン", "新規会員登録", "ポイント", "アプリダウンロード", "メニュー",
        "dアニメストア", "マイページ", "エンタメ", "いちおし", "スゴ得", "さがす",
        "アカウント", "選べる特典", "提供開始", "お知らせ", "キャンペーン",
    ]
    items = parse_generic_top10(
        soup,
        ".itemModule a .title, a[href*='workId'] .title, a[href*='workId'], .textContainer h3, .itemName",
        normalizer,
        unmatched,
        is_all_anime=True,
        exclude_words=exclude_words,
    )
    if items:
        return items
    seen = set()
    for img in soup.select("img[alt]"):
        raw = clean_title_noise(img.get("alt", "").strip())
        if not raw or len(raw) < 2 or len(raw) > 200 or raw in seen:
            continue
        if any(w in raw for w in exclude_words):
            continue
        seen.add(raw)
        cid, ctitle, _ = resolve_with_fallback(raw, normalizer)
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
    return items


def parse_anime_trending(soup, normalizer, unmatched):
    exclude_words = [
        "ANIME TRENDING", "CHARTS", "POLLS", "AWARDS", "NEWS", "HOME",
        "TOP ANIME", "BEST BOY", "BEST GIRL", "COUPLE", "SHIP", "CHARACTER",
        "THEME SONG", "GENRE", "MOST ANTICIPATED", "SEASONAL", "SUPPORTING",
        "ICON", "LOGO", "BANNER",
    ]
    items = []
    seen = set()
    for img in soup.select("img[alt]"):
        raw = img.get("alt", "").strip()
        if not raw or len(raw) < 2 or len(raw) > 200:
            continue
        if any(w in raw.upper() for w in exclude_words):
            continue
        cleaned = re.sub(r"\s+Thumbnail$", "", raw, flags=re.IGNORECASE).strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        cid, ctitle, _ = resolve_with_fallback(cleaned, normalizer)
        items.append({
            "rank": len(items) + 1,
            "canonical_id": cid,
            "canonical_title": ctitle,
            "title": ctitle,
            "raw_title": cleaned,
            "is_anime": True,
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
        raw = clean_title_noise(link.get_text(strip=True))
        if not raw:
            continue
        cid, ctitle, matched = resolve_with_fallback(raw, normalizer)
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

    # 先に works_master.json を自動更新してから normalizer を読み込む
    update_works_master(season)

    normalizer = WorkNormalizer()
    unmatched = []

    update_tv_asahi_works(normalizer, season)

    platforms = {
        "myanimelist": {"name": "MyAnimeList", "type": "anime_only", "items": fetch_myanimelist_top10(season, normalizer)},
        "anilist": {"name": "AniList", "type": "anime_only", "items": fetch_anilist_trending_top10(season, normalizer)},
        "anime_corner": {"name": "Anime Corner", "type": "anime_only", "items": fetch_anime_corner_top10(normalizer)},
        "netflix": {"name": "Netflix", "type": "overall", "items": []},
        "prime_video": {"name": "Prime Video", "type": "overall", "items": []},
        "abema": {"name": "ABEMA", "type": "overall", "items": []},
        "unext": {"name": "U-NEXT", "type": "overall", "items": []},
        "hulu": {"name": "Hulu", "type": "overall", "items": []},
        "danime": {"name": "dアニメストア", "type": "anime_only", "items": []},
        "disney_plus": {"name": "Disney+", "type": "overall", "items": []},
        "anime_trending": {"name": "Anime Trending", "type": "anime_only", "items": []},
    }

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            locale="ja-JP",
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        )
        page = context.new_page()

        platforms["netflix"]["items"] = fetch_with_playwright(
            page, "Netflix", "https://flixpatrol.com/top10/netflix/japan/", "table",
            lambda s: parse_flixpatrol_tv(s, normalizer, unmatched),
            wait_ms=4000, scroll=False,
        )
        platforms["prime_video"]["items"] = fetch_with_playwright(
            page, "Prime Video", "https://flixpatrol.com/top10/amazon-prime/japan/", "table",
            lambda s: parse_flixpatrol_tv(s, normalizer, unmatched),
            wait_ms=4000, scroll=False,
        )
        platforms["disney_plus"]["items"] = fetch_with_playwright(
            page, "Disney+", "https://flixpatrol.com/top10/disney/japan/", "table",
            lambda s: parse_flixpatrol_tv(s, normalizer, unmatched),
            wait_ms=4000, scroll=False,
        )

        platforms["unext"]["items"] = fetch_with_playwright(
            page, "U-NEXT", "https://video.unext.jp/ranking", "a[href*='/title/']",
            lambda s: parse_generic_top10(s, "a[href*='/title/']", normalizer, unmatched),
            wait_ms=5000, scroll=False,
        )
        platforms["abema"]["items"] = fetch_with_playwright(
            page, "ABEMA", "https://abema.tv/video/genre/ranking", "a[href*='/video/title/']",
            lambda s: parse_generic_top10(s, "a[href*='/video/title/'], h3", normalizer, unmatched),
            wait_ms=4000, scroll=False,
        )
        platforms["danime"]["items"] = fetch_danime_via_api_or_page(page, normalizer, unmatched)
        platforms["hulu"]["items"] = fetch_with_playwright(
            page, "Hulu", "https://www.hulu.jp/Ranking/15548?period=daily", "a[href]",
            lambda s: parse_hulu_ranking(s, normalizer, unmatched),
            wait_ms=8000, scroll=True,
        )

        platforms["anime_trending"]["items"] = fetch_with_playwright(
            page, "Anime Trending", "https://www.anitrendz.com/charts/top-anime", "img[alt]",
            lambda s: parse_anime_trending(s, normalizer, unmatched),
            wait_ms=8000, scroll=True,
        )
        browser.close()

    # 各プラットフォームに fetched_date を設定。ローカル補完PFは0件でも前日データを引き継がない
    latest_path = os.path.join(DATA_DIR, "latest.json")
    existing_platforms = {}
    if os.path.exists(latest_path):
        try:
            with open(latest_path, "r", encoding="utf-8") as f:
                existing_platforms = json.load(f).get("platforms", {})
        except Exception as e:
            print(f"[WARN] Could not load existing latest.json: {e}")

    for pk, pdata in platforms.items():
        if len(pdata.get("items", [])) > 0:
            pdata["fetched_date"] = TODAY
        elif pk in LOCAL_ONLY_PFS:
            pdata["fetched_date"] = None
            print(f"[INFO] Local PF '{pk}' is empty today (awaiting update_local.bat)")
        elif existing_platforms.get(pk, {}).get("items"):
            pdata["items"] = existing_platforms[pk]["items"]
            pdata["fetched_date"] = existing_platforms[pk].get("fetched_date")
            print(f"[INFO] Preserved existing items for {pk}")
        else:
            pdata["fetched_date"] = None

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
    with open(latest_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    with open(os.path.join(ARCHIVE_DIR, f"{TODAY}.json"), "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"[DONE] Saved rankings for {TODAY}")


if __name__ == "__main__":
    main()
