import datetime
import json
import os
import re
import time
from pytrends.request import TrendReq

JST = datetime.timezone(datetime.timedelta(hours=9))
NOW = datetime.datetime.now(JST)
DATA_DIR = "data"
LATEST_PATH = os.path.join(DATA_DIR, "latest.json")
TV_ASAHI_PATH = os.path.join(DATA_DIR, "tv_asahi_works.json")
TREND_STATUS_PATH = os.path.join(DATA_DIR, "trend_status.json")

# 1回の実行で取得する最大新規・更新件数（Google Trendsのレート制限対策）
MAX_FETCH_PER_RUN = 40
SLEEP_SEC_BETWEEN_REQUESTS = 4.0

# 検索ワードが長くなりやすい作品の個別短縮マッピング（部分一致で優先適用）
KEYWORD_OVERRIDES = [
    ("狼と香辛料", "狼と香辛料"),
    ("Spice and Wolf", "狼と香辛料"),
    ("ツイステッドワンダーランド", "ツイステ"),
    ("魔法騎士レイアース", "魔法騎士レイアース"),
    ("薬屋のひとりごと", "薬屋のひとりごと"),
    ("名探偵コナン", "名探偵コナン"),
    ("ダイヤのA", "ダイヤのA"),
    ("東京リベンジャーズ", "東京リベンジャーズ"),
    ("らんま1/2", "らんま1/2"),
]


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] Could not load {path}: {e}")
        return default


def clean_keyword(title: str) -> str:
    """
    Google Trends で検索されやすい短い代表タイトルに整形する。
    """
    t = re.sub(r"[\s\u3000]+", " ", str(title or "")).strip()
    if not t:
        return ""

    # 1. 個別オーバーライド（最優先）
    low = t.lower()
    for match_str, short_kw in KEYWORD_OVERRIDES:
        if match_str.lower() in low:
            return short_kw

    # 2. 先頭の「総集編」「TVアニメ」などの接頭辞を除去
    t = re.sub(r"^(?:TVアニメ|アニメ|映画|劇場版|総集編|特別総集編|ダイジェスト)[\s・:：]*", "", t, flags=re.IGNORECASE)

    # 3. 括弧内の補足（例: (2026), （第2期）, 【...】）を除去
    t = re.sub(r"\s*[\(（\[【].*?[\)）\]】]\s*", " ", t).strip()

    # 4. サブタイトル区切り（〜...〜 / ： / : / - ...）以降を除去（先頭が長めの日本語・英題の場合）
    parts = re.split(r"\s*(?:[〜～].*?[〜～]|[:：]|[\s\-‐–—]+(?:Season|Part|Cour|S\d))\s*", t, maxsplit=1, flags=re.IGNORECASE)
    if parts and len(parts[0].strip()) >= 2:
        t = parts[0].strip()

    # 5. 末尾の期数・クール表記を除去
    t = re.sub(r"\s*(?:第\d+期|第\d+クール|Season\s*\d+|S\d+|Part\s*\d+|Cour\s*\d+|II|III|IV)\s*$", "", t, flags=re.IGNORECASE).strip()

    # 6. 日本語タイトルの後ろに長い英語サブタイトルが続く場合（例: 狼と香辛料 MERCHANT MEETS THE WISE WOLF）を除去
    if re.search(r"[ぁ-んァ-ヶ一-龥]", t):
        t = re.sub(r"\s+[A-Za-z][A-Za-z0-9\s'’!?:&\-]{6,}$", "", t).strip()

    # 7. 余分な空白を整理
    t = re.sub(r"\s+", " ", t).strip()
    return t


def make_series_id(work_id: str, keyword: str) -> str:
    if work_id:
        return work_id
    slug = re.sub(r"[^\wぁ-んァ-ヶ一-龥]", "_", keyword.lower()).strip("_")
    return f"kw_{slug}"


def collect_targets():
    """
    data/latest.json（ランクイン作品）と
    data/tv_asahi_works.json（今期クールのテレビ朝日番組：未ランクイン含む）
    から取得対象を自動収集する。
    """
    targets = {}  # key: cleaned_keyword -> {"work_id": str, "keyword": str, "priority": int}

    # 1. data/latest.json から今期の季節とランクイン作品を取得
    latest = load_json(LATEST_PATH, {})
    season = latest.get("season", "")
    platforms = latest.get("platforms", {})
    for pf in platforms.values():
        for it in pf.get("items", []):
            if not it.get("is_anime"):
                continue
            title = (it.get("title") or "").strip()
            work_id = (it.get("canonical_id") or "").strip()
            if not title:
                continue
            kw = clean_keyword(title)
            if not kw:
                continue
            if kw not in targets:
                targets[kw] = {"work_id": work_id, "keyword": kw, "priority": 2}

    # 2. data/tv_asahi_works.json の今期クール（by_season[season]）を最優先で追加
    tv = load_json(TV_ASAHI_PATH, {})
    by_season = tv.get("by_season", {})
    season_list = by_season.get(season) or tv.get("display_order") or []
    for raw_title in season_list:
        kw = clean_keyword(raw_title)
        if not kw:
            continue
        if kw in targets:
            targets[kw]["priority"] = 1
        else:
            targets[kw] = {"work_id": "", "keyword": kw, "priority": 1}

    return list(targets.values())


def fetch_keyword_series(pytrends: TrendReq, keyword: str):
    """過去12か月（週次・日本）のGoogle Trends相対値を取得する。"""
    pytrends.build_payload([keyword], cat=0, timeframe="today 12-m", geo="JP", gprop="")
    df = pytrends.interest_over_time()
    if df is None or df.empty or keyword not in df.columns:
        return []
    rows = []
    for ts, row in df.iterrows():
        date_str = ts.strftime("%Y-%m-%d")
        score = int(row[keyword])
        rows.append((date_str, score))
    return rows


def main():
    existing_data = load_json(TREND_STATUS_PATH, {"generated_at": "", "items": []})
    existing_items = existing_data.get("items", [])

    # 既存の series_id ごとに最新日付を把握
    existing_by_series = {}
    for it in existing_items:
        sid = it.get("series_id") or it.get("work_id") or it.get("keyword")
        if not sid:
            continue
        existing_by_series.setdefault(sid, []).append(it)

    targets = collect_targets()
    print(f"[INFO] Collected {len(targets)} target keywords")

    # 優先順位：
    # 1. まだ trend_status.json に存在しない新規キーワード（じょせまる等）
    # 2. 既存キーワードが長すぎたため短縮されたもの
    # 3. テレ朝番組（priority=1）でデータが古いもの
    # 4. その他のランクイン作品（priority=2）
    def sort_key(t):
        sid = make_series_id(t["work_id"], t["keyword"])
        if sid not in existing_by_series:
            return (0, t["priority"], "", t["keyword"])
        rows = existing_by_series[sid]
        old_kw = rows[0].get("keyword", "")
        kw_changed = 0 if old_kw != t["keyword"] else 1
        last_date = max(x.get("date", "") for x in rows)
        return (1, kw_changed, t["priority"], last_date, t["keyword"])

    targets.sort(key=sort_key)
    to_fetch = targets[:MAX_FETCH_PER_RUN]

    pytrends = TrendReq(hl="ja-JP", tz=540)
    updated_count = 0

    for t in to_fetch:
        kw = t["keyword"]
        work_id = t["work_id"]
        sid = make_series_id(work_id, kw)
        print(f"[FETCH] {kw} (series_id={sid})")

        try:
            rows = fetch_keyword_series(pytrends, kw)
            if not rows:
                print(f"[INFO] No trend data returned for: {kw}")
                time.sleep(SLEEP_SEC_BETWEEN_REQUESTS)
                continue

            new_entries = [
                {
                    "series_id": sid,
                    "work_id": work_id,
                    "keyword": kw,
                    "date": d,
                    "interest_score": s,
                }
                for d, s in rows
            ]
            existing_by_series[sid] = new_entries
            updated_count += 1
        except Exception as e:
            print(f"[WARN] Failed to fetch '{kw}': {e}")

        time.sleep(SLEEP_SEC_BETWEEN_REQUESTS)

    # すべての series_id のデータを統合して保存
    merged_items = []
    for sid in sorted(existing_by_series.keys()):
        rows = sorted(existing_by_series[sid], key=lambda x: x.get("date", ""))
        merged_items.extend(rows)

    output = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "items": merged_items,
    }
    with open(TREND_STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"[DONE] Updated {updated_count} series. Total records: {len(merged_items)}")


if __name__ == "__main__":
    main()
