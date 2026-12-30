import datetime
import json
import os
import re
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
    cleaned = clean_title_noise(raw)
    norm_raw = normalize_for_fuzzy(cleaned)

    # 1. 最優先で定番アニメ・表記揺れ補完リストをチェック（英語名で辞書ヒットするのを防ぐ）
    for keyword, fb_cid, fb_title in KNOWN_ANIME_FALLBACK:
        if keyword.lower() in cleaned.lower() or normalize_for_fuzzy(keyword) in norm_raw:
            return fb_cid, fb_title, True

    # 2. 通常の辞書一致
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

    recap_match = re.match(r"^(総集編|特別総集編|ダイジェスト)[\s ]*(.+)$", cleaned)
    if recap_match:
        prefix = recap_match.group(1)
        base_raw = recap_match.group(2).strip()
        base_cid, base_title, base_matched = resolve_with_fallback(base_raw, normalizer)
        if base_matched:
            return f"{base_cid}_recap", f"{prefix} {base_title}", True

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


def _scroll_slowly(page, steps=10, px=600, wait_ms=800):
    for i in range(1, steps + 1):
        try:
            page.evaluate(f"window.scrollTo(0, {px * i})")
            page.wait_for_timeout(wait_ms)
        except Exception:
            break


def _extract_top10_from_js(page, keywords):
    """ブラウザ上で見出し要素を探し、その直後のカルーセル/セクション内のタイトルを抽出"""
    js_code = """
    (keywords) => {
      const normalize = s => (s || '').replace(/[\\s\\u3000]+/g, '').toLowerCase();
      const normKws = keywords.map(normalize);
      const all = Array.from(document.querySelectorAll('h1, h2, h3, h4, span, div, p, a'));
      let matchedHeading = null;
      for (const nkw of normKws) {
        for (const el of all) {
          const text = (el.innerText || '').trim();
          if (text && text.length <= 50 && normalize(text).includes(nkw)) {
            const childHas = Array.from(el.children).some(c => normalize(c.innerText || '').includes(nkw));
            if (!childHas) {
              matchedHeading = el;
              break;
            }
          }
        }
        if (matchedHeading) break;
      }
      if (!matchedHeading) {
        const headings = Array.from(document.querySelectorAll('h1, h2, h3, h4'))
          .map(h => (h.innerText || '').replace(/\\s+/g, ' ').trim())
          .filter(t => t.length > 0 && t.length <= 40);
        return { found: false, heading: '', titles: [], sample_headings: headings.slice(0, 15) };
      }

      let section = matchedHeading;
      for (let i = 0; i < 10; i++) {
        if (!section.parentElement) break;
        section = section.parentElement;
        const count = section.querySelectorAll('img, a[href]').length;
        if (count >= 8) break;
      }

      const candidates = [];
      const seen = new Set();
      section.querySelectorAll('a[aria-label], img[alt], a[href]').forEach(el => {
        const val = (
          el.getAttribute('aria-label') ||
          el.getAttribute('alt') ||
          el.getAttribute('title') ||
          el.innerText ||
          ''
        ).replace(/\\s+/g, ' ').trim();
        if (val && val.length >= 2 && val.length <= 200 && !seen.has(val)) {
          seen.add(val);
          candidates.push(val);
        }
      });

      return {
        found: true,
        heading: (matchedHeading.innerText || '').trim(),
        titles: candidates.slice(0, 40),
        sample_headings: []
      };
    }
    """
    return page.evaluate(js_code, keywords)


def _clean_disney_candidates(raw_list):
    """Disney+の長いaria-label説明文やバッジ付き重複を除去し、純粋な作品名だけを抽出"""
    rating_pat = re.compile(r"^(G|PG|PG-12|R15\+|R18\+|\d+\+|年齢制限.*)$", re.IGNORECASE)
    badge_prefix_pat = re.compile(
        r"^(?:[^\s]+?のバッジ|新エピソードのバッジ|シーズン最終話のバッジ|新シーズンのバッジ|新シリーズのバッジ|新着のバッジ|新エピソード|新シーズン|新シリーズ|最新話配信中|配信中|独占配信|新着)\s+"
    )
    exclude = {"お気に入り", "映画", "シリーズ", "オリジナル", "おすすめ", "スター", "ディズニー", "ピクサー", "マーベル", "スター・ウォーズ", "ナショナル ジオグラフィック", "ホーム", "検索", "ウォッチリスト", "プロフィール", "Disney+"}
    cleaned = []
    seen = set()
    for t in raw_list:
        t = re.sub(r"\s+", " ", t).strip()
        if not t or t in exclude or t.isdigit() or rating_pat.match(t):
            continue
        if "年齢制限" in t:
            m = re.search(r"^\d+位\s+(?:.+?(?:バッジ|Original)\s+)?(.+?)\s+年齢制限", t)
            if m:
                title = badge_prefix_pat.sub("", m.group(1).strip()).strip()
                if title and title not in seen:
                    seen.add(title)
                    cleaned.append(title)
            continue
        if len(t) <= 150 and "この作品の作品詳細" not in t:
            title = badge_prefix_pat.sub("", t).strip()
            if title and title not in exclude and title not in seen:
                seen.add(title)
                cleaned.append(title)
    return cleaned[:10]


def fetch_netflix_home(page, normalizer):
    url = "https://www.netflix.com/browse"
    exclude = {"Netflix", "企業ロゴ", "プロフィール", "ホーム", "番組", "映画", "マイリスト", "再生", "詳細情報", "TOP10", "今日のシリーズTOP10", "すべて見る"}
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=40000)
        page.wait_for_timeout(5000)
        if "login" in page.url.lower():
            print("[WARN] Netflix: 未ログイン状態です。login_setup.bat でログインしてください。")
            return []

        body_text = page.locator("body").inner_text()
        if "どなたが観ますか" in body_text or "Who's watching" in body_text:
            print("  [INFO] Netflix: プロフィール選択画面を検知 -> 最初のプロフィールを自動選択します")
            try:
                page.locator("button:has-text('同意'), button:has-text('Accept')").first.click(timeout=2000)
                page.wait_for_timeout(1000)
            except Exception:
                pass
            clicked = page.evaluate("""() => {
                const candidates = Array.from(document.querySelectorAll('a, button, li, div[role="button"]')).filter(el => {
                    const txt = (el.innerText || '').trim();
                    const rect = el.getBoundingClientRect();
                    return rect.width >= 60 && rect.height >= 60
                        && !txt.includes('管理')
                        && !txt.includes('Cookie')
                        && !txt.includes('プライバシー')
                        && !txt.includes('同意')
                        && !txt.includes('追加');
                });
                const imgTarget = candidates.find(el => el.querySelector('img') || el.style.backgroundImage);
                if (imgTarget) { imgTarget.click(); return 'img_target:' + (imgTarget.innerText || '').trim().slice(0, 20); }
                if (candidates.length > 0) { candidates[0].click(); return 'first_candidate:' + (candidates[0].innerText || '').trim().slice(0, 20); }
                return 'none';
            }""")
            print(f"  [DEBUG] Netflix profile click result={clicked}")
            page.wait_for_timeout(7000)

        _scroll_slowly(page, steps=10, px=600, wait_ms=800)

        res = _extract_top10_from_js(page, ["今日のシリーズTOP10（日本）", "今日のシリーズTOP10", "シリーズTOP10", "今日のTOP10", "TOP10（日本）", "TOP10"])
        if not res["found"]:
            print(f"  [DEBUG] Netflix url={page.url} headings={res['sample_headings']}")
        else:
            print(f"  [DEBUG] Netflix heading='{res['heading']}' raw_candidates={res['titles'][:12]}")

        titles = [t for t in res["titles"] if t not in exclude and not t.isdigit()][:10]
        items = [_make_item(i + 1, t, normalizer) for i, t in enumerate(titles)]
        print(f"[OK] Netflix: {len(items)} items")
        return items
    except Exception as e:
        print(f"[ERROR] Netflix: {e}")
        return []


def fetch_disney_home(page, normalizer):
    url = "https://www.disneyplus.com/ja-jp/home"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=40000)
        page.wait_for_timeout(6000)
        if "login" in page.url.lower() or "identity" in page.url.lower():
            print("[WARN] Disney+: 未ログイン状態です。login_setup.bat でログインしてください。")
            return []

        if "select-profile" in page.url.lower():
            profile_btn = page.locator("div[data-testid='profile-avatar'], li[data-testid*='profile']").first
            if profile_btn.count() > 0:
                print("  [INFO] Disney+: プロフィール選択画面を検知 -> 最初のプロフィールを自動選択します")
                profile_btn.click()
                page.wait_for_timeout(6000)

        _scroll_slowly(page, steps=10, px=600, wait_ms=900)

        res = _extract_top10_from_js(page, ["今日のシリーズ TOP 10（日本）", "今日のシリーズ TOP 10", "今日のシリーズTOP10", "シリーズTOP10", "TOP 10（日本）", "トップ10"])
        if not res["found"]:
            print(f"  [DEBUG] Disney+ url={page.url} headings={res['sample_headings']}")
            return []

        titles = _clean_disney_candidates(res["titles"])
        print(f"  [DEBUG] Disney+ cleaned={titles}")
        items = [_make_item(i + 1, t, normalizer) for i, t in enumerate(titles)]
        print(f"[OK] Disney+: {len(items)} items")
        return items
    except Exception as e:
        print(f"[ERROR] Disney+: {e}")
        return []


def fetch_prime_home(page, normalizer):
    url = "https://www.amazon.co.jp/gp/video/storefront?tr=jp"
    exclude_exact = {"Prime Video", "Amazon", "すべて見る", "トップ10", "トップ10（日本）"}
    exclude_contains = ["続けて観る", "今すぐ観る", "の詳細", "エピソード", "すべて見る"]
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=40000)
        page.wait_for_timeout(5000)
        if "signin" in page.url.lower() or "ap/signin" in page.url.lower():
            print("[WARN] Prime Video: 未ログイン状態です。login_setup.bat でログインしてください。")
            return []
        _scroll_slowly(page, steps=10, px=600, wait_ms=800)

        res = _extract_top10_from_js(page, ["トップ10（日本）", "TOP10（日本）", "TOP10(日本)", "日本のトップ10", "トップ10"])
        print(f"  [DEBUG] Prime heading found={res['found']} heading='{res['heading']}' raw_candidates={res['titles'][:12]}")

        titles = [
            t for t in res["titles"]
            if t not in exclude_exact and not any(w in t for w in exclude_contains) and not t.isdigit()
        ][:10]
        items = [_make_item(i + 1, t, normalizer) for i, t in enumerate(titles)]
        print(f"[OK] Prime Video: {len(items)} items")
        return items
    except Exception as e:
        print(f"[ERROR] Prime Video: {e}")
        return []


def fetch_abema_ranking(page, normalizer):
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
            if not raw or len(raw) < 2 or len(raw) > 200 or raw in seen:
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
            if not raw or len(raw) < 2 or len(raw) > 200 or raw in seen:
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
                if not raw or len(raw) < 2 or len(raw) > 200 or raw in seen:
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
            platforms["netflix"] = {"name": "Netflix", "type": "overall", "fetched_date": TODAY, "items": netflix_items}

        disney_items = fetch_disney_home(page, normalizer)
        if disney_items:
            platforms["disney_plus"] = {"name": "Disney+", "type": "overall", "fetched_date": TODAY, "items": disney_items}

        prime_items = fetch_prime_home(page, normalizer)
        if prime_items:
            platforms["prime_video"] = {"name": "Prime Video", "type": "overall", "fetched_date": TODAY, "items": prime_items}

        abema_items = fetch_abema_ranking(page, normalizer)
        if abema_items:
            platforms["abema"] = {"name": "ABEMA", "type": "overall", "fetched_date": TODAY, "items": abema_items}

        danime_items = fetch_danime_ranking(page, normalizer)
        if danime_items:
            platforms["danime"] = {"name": "dアニメストア", "type": "anime_only", "fetched_date": TODAY, "items": danime_items}

        context.close()

    # 既存データ（Anime TrendingなどGitHub Actions取得分）にも名寄せを再適用
    for pk, pdata in platforms.items():
        if pk in ("netflix", "disney_plus", "prime_video", "abema", "danime"):
            continue
        for item in pdata.get("items", []):
            raw = item.get("raw_title") or item.get("title") or ""
            cid, ctitle, matched = resolve_with_fallback(raw, normalizer)
            if matched:
                item["canonical_id"] = cid
                item["canonical_title"] = ctitle
                item["title"] = ctitle
                item["is_anime"] = True

    # 前日アーカイブと比較して ▲ / ▼ / NEW / → を付与
    prev_platforms = load_previous_data()
    for pk in ("netflix", "disney_plus", "prime_video", "abema", "danime"):
        if pk in platforms and platforms[pk].get("items"):
            platforms[pk]["items"] = apply_diff_marks(
                platforms[pk]["items"],
                prev_platforms.get(pk, {}).get("items", []),
            )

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


if __name__ == "__main__":
    main()
