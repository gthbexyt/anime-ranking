#!/usr/bin/env python3
"""
アニメ総合ランキング・トラッカー用 DB構築 & 品質監査スクリプト

機能:
1. data/archive/*.json と data/tv_asahi_works.json を読み込み SQLite DB (data/anime_tracker.db) を構築
2. バックエンド主導の名寄せ（正式タイトルを日本語優先・公式リスト優先で一意化しつつ raw_title を完全保持）
3. 厳格なバリデーション:
  - 全PF最低取得件数は「アニメ以外」も含めて 10件 (MIN_ITEMS_PER_PF = 10)
  - 0件 -> missing / 1〜9件 -> partial / 前日使い回し -> stale / ノイズ混入 -> error
  - 日付基準は UTC 0:00（＝日本時間 JST 午前9:00）切り替えで統一
4. 英語のみ・未名寄せの新規タイトルを needs_review として抽出
5. Web検索用JSON (data/search_index.json ※非アニメも含む全件), 健康診断JSON (data/health_status.json),
   要確認リストJSON (data/needs_review.json) を自動出力
"""

import argparse
import glob
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

DB_PATH = "data/anime_tracker.db"
ARCHIVE_GLOB = "data/archive/*.json"
LATEST_PATH = "data/latest.json"
TV_ASAHI_PATH = "data/tv_asahi_works.json"

SEARCH_INDEX_OUT = "data/search_index.json"
HEALTH_STATUS_OUT = "data/health_status.json"
NEEDS_REVIEW_OUT = "data/needs_review.json"

ALL_PLATFORMS = [
    "netflix",
    "prime_video",
    "disney_plus",
    "hulu",
    "unext",
    "abema",
    "danime",
    "myanimelist",
    "anilist",
    "anime_trending",
    "anime_corner",
]

# 全PF共通の最低取得件数（「アニメ以外」も含む）
MIN_ITEMS_PER_PF = 10

NOISE_TITLES = {
    "functional cookies",
    "performance cookies",
    "strictly necessary cookies",
    "targeting cookies",
    "access denied",
    "error",
    "loading",
}

RE_HAS_JP = re.compile(r"[\u3040-\u30FF\u3400-\u9FFF]")


def current_utc_date_str() -> str:
    """UTC 0:00（＝JST 午前9:00）切り替えの当日日付文字列を返す。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def has_japanese(text: str) -> bool:
    return bool(RE_HAS_JP.search(str(text or "")))


def normalize_alias(text: str) -> str:
    s = str(text or "").strip().lower()
    s = s.replace("〜", "~").replace("～", "~")
    s = re.sub(r"[#＃]", "", s)
    s = re.sub(r"[\s ・：:！!？?「」『』（）()\-_]", "", s)
    return s


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA foreign_keys = ON;

        CREATE TABLE IF NOT EXISTS works (
            work_id TEXT PRIMARY KEY,
            official_title TEXT NOT NULL,
            season TEXT,
            is_tv_asahi INTEGER NOT NULL DEFAULT 0,
            tv_slot TEXT,
            cover_url TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS work_aliases (
            alias_norm TEXT PRIMARY KEY,
            alias_raw TEXT NOT NULL,
            work_id TEXT NOT NULL,
            source TEXT,
            FOREIGN KEY (work_id) REFERENCES works(work_id)
        );

        CREATE TABLE IF NOT EXISTS daily_rankings (
            date TEXT NOT NULL,
            platform TEXT NOT NULL,
            rank INTEGER NOT NULL,
            work_id TEXT NOT NULL,
            raw_title TEXT,
            display_title TEXT,
            is_anime INTEGER NOT NULL DEFAULT 1,
            status TEXT,
            diff INTEGER,
            fetched_date TEXT,
            PRIMARY KEY (date, platform, rank),
            FOREIGN KEY (work_id) REFERENCES works(work_id)
        );

        CREATE TABLE IF NOT EXISTS fetch_logs (
            date TEXT NOT NULL,
            platform TEXT NOT NULL,
            status TEXT NOT NULL,          -- 'ok' | 'partial' | 'missing' | 'stale' | 'error'
            item_count INTEGER NOT NULL,   -- アニメ以外も含む総件数
            anime_count INTEGER NOT NULL,  -- is_anime=1 の件数
            fetched_date TEXT,
            error_message TEXT,
            checked_at TEXT NOT NULL,
            PRIMARY KEY (date, platform)
        );

        CREATE INDEX IF NOT EXISTS idx_rankings_work_date
            ON daily_rankings(work_id, date DESC);
        CREATE INDEX IF NOT EXISTS idx_rankings_date_pf
            ON daily_rankings(date, platform);
        CREATE INDEX IF NOT EXISTS idx_fetch_logs_status
            ON fetch_logs(status, date DESC);
        """
    )


def load_tv_asahi_config(path: str) -> dict:
    if not os.path.exists(path):
        return {"keywords": [], "by_season": {}, "display_order": [], "slot_map": {}, "exclude_keywords": []}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def is_tv_asahi_title(title: str, raw_title: str, tv_cfg: dict) -> bool:
    target = f"{title or ''} {raw_title or ''}".lower()
    for ex in tv_cfg.get("exclude_keywords", []):
        if ex and str(ex).lower() in target:
            return False
    for kw in tv_cfg.get("keywords", []):
        k = str(kw or "").strip().lower()
        if k and k in target:
            return True
    return False


def upsert_work_and_alias(
    conn: sqlite3.Connection,
    work_id: str,
    title: str,
    raw_title: str,
    season: str,
    is_tv: bool,
    tv_slot: str,
    cover_url: str,
    source: str,
    now_iso: str,
) -> None:
    row = conn.execute(
        "SELECT official_title, season, is_tv_asahi, tv_slot, cover_url FROM works WHERE work_id = ?",
        (work_id,),
    ).fetchone()

    if row is None:
        conn.execute(
            """
            INSERT INTO works (work_id, official_title, season, is_tv_asahi, tv_slot, cover_url, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (work_id, title, season, int(is_tv), tv_slot or None, cover_url or None, now_iso),
        )
    else:
        cur_title, cur_season, cur_tv, cur_slot, cur_cover = row
        # 優先度: 既に日本語なら維持、英語→日本語なら昇格
        best_title = cur_title
        if not has_japanese(cur_title) and has_japanese(title):
            best_title = title
        best_season = cur_season or season
        best_tv = 1 if (cur_tv or is_tv) else 0
        best_slot = cur_slot or tv_slot or None
        best_cover = cur_cover or cover_url or None
        conn.execute(
            """
            UPDATE works
            SET official_title = ?, season = ?, is_tv_asahi = ?, tv_slot = ?, cover_url = ?, updated_at = ?
            WHERE work_id = ?
            """,
            (best_title, best_season, best_tv, best_slot, best_cover, now_iso, work_id),
        )

    for candidate in (title, raw_title):
        norm = normalize_alias(candidate)
        if not norm:
            continue
        conn.execute(
            """
            INSERT OR IGNORE INTO work_aliases (alias_norm, alias_raw, work_id, source)
            VALUES (?, ?, ?, ?)
            """,
            (norm, str(candidate).strip(), work_id, source),
        )


def resolve_work_id(conn: sqlite3.Connection, canonical_id: str, title: str, raw_title: str) -> str:
    # 1. canonical_id が既にあればそのまま利用
    if canonical_id:
        row = conn.execute("SELECT work_id FROM works WHERE work_id = ?", (canonical_id,)).fetchone()
        if row:
            return row[0]

    # 2. 別名辞書（正規化済み）に一致する既存作品があれば名寄せ
    for candidate in (title, raw_title):
        norm = normalize_alias(candidate)
        if not norm:
            continue
        row = conn.execute("SELECT work_id FROM work_aliases WHERE alias_norm = ?", (norm,)).fetchone()
        if row:
            return row[0]

    # 3. なければ canonical_id または title を新規IDとして採用
    return (canonical_id or title).strip()


def seed_tv_asahi_official_works(conn: sqlite3.Connection, tv_cfg: dict, now_iso: str) -> None:
    slot_map = tv_cfg.get("slot_map", {}) or {}
    by_season = tv_cfg.get("by_season", {}) or {}

    for season, titles in by_season.items():
        if not isinstance(titles, list):
            continue
        for t in titles:
            clean = str(t or "").strip()
            if not clean:
                continue
            work_id = f"tv_asahi:{normalize_alias(clean)}"
            upsert_work_and_alias(
                conn=conn,
                work_id=work_id,
                title=clean,
                raw_title=clean,
                season=season,
                is_tv=True,
                tv_slot=slot_map.get(clean, ""),
                cover_url="",
                source="tv_asahi_by_season",
                now_iso=now_iso,
            )


def process_snapshot(conn: sqlite3.Connection, snap: dict, tv_cfg: dict, now_iso: str) -> list[tuple]:
    date_str = snap.get("date", "")
    season = snap.get("season", "")
    platforms = snap.get("platforms", {}) or {}
    slot_map = tv_cfg.get("slot_map", {}) or {}
    issues = []

    for pf_key in ALL_PLATFORMS:
        pf = platforms.get(pf_key)
        if not pf:
            conn.execute(
                """
                INSERT OR REPLACE INTO fetch_logs
                    (date, platform, status, item_count, anime_count, fetched_date, error_message, checked_at)
                VALUES (?, ?, 'missing', 0, 0, NULL, 'platform key not found in snapshot', ?)
                """,
                (date_str, pf_key, now_iso),
            )
            issues.append((date_str, pf_key, "missing", 0, "platform key not found"))
            continue

        fetched_date = pf.get("fetched_date")
        items = pf.get("items") or []
        total_count = len(items)  # アニメ以外も含む総件数
        anime_count = sum(1 for it in items if it.get("is_anime"))

        # 前日データの使い回し（stale）チェック
        if fetched_date is not None and fetched_date != date_str:
            msg = f"stale data (fetched_date={fetched_date}, expected={date_str})"
            conn.execute(
                """
                INSERT OR REPLACE INTO fetch_logs
                    (date, platform, status, item_count, anime_count, fetched_date, error_message, checked_at)
                VALUES (?, ?, 'stale', ?, ?, ?, ?, ?)
                """,
                (date_str, pf_key, total_count, anime_count, fetched_date, msg, now_iso),
            )
            issues.append((date_str, pf_key, "stale", total_count, msg))
            continue

        # ノイズ混入チェック
        noise_hits = [
            it.get("title", "")
            for it in items
            if str(it.get("title", "")).strip().lower() in NOISE_TITLES
            or str(it.get("raw_title", "")).strip().lower() in NOISE_TITLES
        ]

        # ステータス判定（アニメ以外も含めて 10件未満は partial）
        errors = []
        if total_count == 0:
            status = "missing"
            errors.append("0 items fetched")
        elif noise_hits:
            status = "error"
            errors.append(f"noise titles detected: {', '.join(sorted(set(noise_hits)))}")
        elif total_count < MIN_ITEMS_PER_PF:
            status = "partial"
            errors.append(f"only {total_count} items (min required: {MIN_ITEMS_PER_PF})")
        else:
            status = "ok"

        err_msg = "; ".join(errors) if errors else None
        conn.execute(
            """
            INSERT OR REPLACE INTO fetch_logs
                (date, platform, status, item_count, anime_count, fetched_date, error_message, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (date_str, pf_key, status, total_count, anime_count, fetched_date, err_msg, now_iso),
        )
        if status != "ok":
            issues.append((date_str, pf_key, status, total_count, err_msg or ""))

        # daily_rankings へ全件登録（アニメ以外も含む）
        for it in items:
            rank = it.get("rank")
            if rank is None:
                continue
            title = str(it.get("title") or it.get("raw_title") or "").strip()
            raw_title = str(it.get("raw_title") or "").strip()
            if not title:
                continue

            canonical_id = str(it.get("canonical_id") or "").strip()
            work_id = resolve_work_id(conn, canonical_id, title, raw_title)

            # 総集編・特別総集編・ダイジェストは過去データも含めて別番組として分離
            if re.match(r"^(総集編|特別総集編|ダイジェスト)", raw_title) and not work_id.endswith("_recap"):
                work_id = f"{work_id}_recap"
                if not re.match(r"^(総集編|特別総集編|ダイジェスト)", title):
                    title = f"総集編 {title}"

            is_anime = 1 if it.get("is_anime") else 0
            is_tv = is_anime == 1 and is_tv_asahi_title(title, raw_title, tv_cfg)
            tv_slot = slot_map.get(title, "") if is_tv else ""
            cover_url = str(it.get("image_url") or it.get("cover_image") or "").strip()

            upsert_work_and_alias(
                conn=conn,
                work_id=work_id,
                title=title,
                raw_title=raw_title,
                season=season,
                is_tv=is_tv,
                tv_slot=tv_slot,
                cover_url=cover_url,
                source=pf_key,
                now_iso=now_iso,
            )

            conn.execute(
                """
                INSERT OR REPLACE INTO daily_rankings
                    (date, platform, rank, work_id, raw_title, display_title, is_anime, status, diff, fetched_date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    date_str,
                    pf_key,
                    int(rank),
                    work_id,
                    raw_title or None,
                    title,
                    is_anime,
                    it.get("status"),
                    it.get("diff"),
                    fetched_date,
                ),
            )

    return issues


def export_web_json(conn: sqlite3.Connection, now_iso: str, today_utc: str) -> None:
    # 1. 健康診断JSON (data/health_status.json)
    dates = [r[0] for r in conn.execute("SELECT DISTINCT date FROM fetch_logs ORDER BY date DESC LIMIT 14").fetchall()]
    dates_asc = sorted(dates)
    matrix = {}
    for d, pf, st, cnt, acnt, err in conn.execute(
        f"SELECT date, platform, status, item_count, anime_count, error_message FROM fetch_logs WHERE date IN ({','.join(['?']*len(dates_asc))})",
        dates_asc,
    ).fetchall() if dates_asc else []:
        matrix.setdefault(d, {})[pf] = {
            "status": st,
            "count": cnt,
            "anime_count": acnt,
            "error": err or "",
        }

    health = {
        "generated_at": now_iso,
        "day_boundary": "UTC 00:00 (JST 09:00)",
        "current_date_utc": today_utc,
        "min_items_rule": MIN_ITEMS_PER_PF,
        "platforms": ALL_PLATFORMS,
        "dates": dates_asc,
        "matrix": matrix,
    }
    with open(HEALTH_STATUS_OUT, "w", encoding="utf-8") as f:
        json.dump(health, f, ensure_ascii=False, indent=2)

    # 2. 要確認リストJSON (data/needs_review.json)
    review_rows = conn.execute(
        """
        SELECT w.work_id, w.official_title, w.season, COUNT(r.date) AS seen_count,
               GROUP_CONCAT(DISTINCT r.platform) AS platforms
        FROM works w
        JOIN daily_rankings r ON w.work_id = r.work_id
        WHERE r.is_anime = 1
        GROUP BY w.work_id
        ORDER BY seen_count DESC
        """
    ).fetchall()

    needs_review = []
    for wid, title, season, seen, pfs in review_rows:
        if not has_japanese(title):
            needs_review.append({
                "work_id": wid,
                "official_title": title,
                "season": season or "",
                "seen_count": seen,
                "platforms": (pfs or "").split(",") if pfs else [],
                "reason": "英語タイトルのみ（日本語名未紐づけ）",
            })

    with open(NEEDS_REVIEW_OUT, "w", encoding="utf-8") as f:
        json.dump({"generated_at": now_iso, "items": needs_review}, f, ensure_ascii=False, indent=2)

    # 3. Web検索用JSON (data/search_index.json) ※非アニメも含めて全件出力
    alias_map = {}
    for wid, a_raw in conn.execute("SELECT work_id, alias_raw FROM work_aliases").fetchall():
        alias_map.setdefault(wid, set()).add(a_raw)

    works_dict = {}
    for wid, title, season, is_tv, tv_slot in conn.execute(
        "SELECT work_id, official_title, season, is_tv_asahi, tv_slot FROM works"
    ).fetchall():
        works_dict[wid] = {
            "id": wid,
            "title": title,
            "season": season or "",
            "is_tv": bool(is_tv),
            "slot": tv_slot or "",
            "aliases": sorted(alias_map.get(wid, set())),
        }

    records = []
    for d, pf, rk, wid, raw, is_an, st, df in conn.execute(
        """
        SELECT date, platform, rank, work_id, raw_title, is_anime, status, diff
        FROM daily_rankings
        ORDER BY date DESC, platform, rank
        """
    ).fetchall():
        w = works_dict.get(wid, {"title": raw or wid, "season": "", "is_tv": False, "slot": "", "aliases": []})
        records.append([
            d,                           # 0: date
            pf,                          # 1: platform
            rk,                          # 2: rank
            wid,                         # 3: work_id
            w["title"],                  # 4: official_title
            raw or "",                   # 5: raw_title
            w["season"],                 # 6: season
            1 if w["is_tv"] else 0,      # 7: is_tv_asahi
            w["slot"],                   # 8: tv_slot
            st or "",                    # 9: status
            df if df is not None else 0, # 10: diff
            1 if is_an else 0,           # 11: is_anime
        ])

    search_index = {
        "generated_at": now_iso,
        "platforms": ALL_PLATFORMS,
        "records": records,
    }
    with open(SEARCH_INDEX_OUT, "w", encoding="utf-8") as f:
        json.dump(search_index, f, ensure_ascii=False, separators=(",", ":"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Build/update SQLite DB for Anime Ranking Tracker")
    parser.add_argument("--strict", action="store_true", help="Exit with code 1 if any issue exists on latest date")
    args = parser.parse_args()

    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()
    today_utc = current_utc_date_str()
    tv_cfg = load_tv_asahi_config(TV_ASAHI_PATH)

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    seed_tv_asahi_official_works(conn, tv_cfg, now_iso)

    archive_files = sorted(glob.glob(ARCHIVE_GLOB))
    if not archive_files and os.path.exists(LATEST_PATH):
        archive_files = [LATEST_PATH]

    all_issues = []
    latest_date = ""
    for path in archive_files:
        with open(path, "r", encoding="utf-8") as f:
            snap = json.load(f)
        d = snap.get("date", "")
        if d > latest_date:
            latest_date = d
        all_issues.extend(process_snapshot(conn, snap, tv_cfg, now_iso))

    conn.commit()
    export_web_json(conn, now_iso, today_utc)

    work_count = conn.execute("SELECT COUNT(*) FROM works").fetchone()[0]
    rank_count = conn.execute("SELECT COUNT(*) FROM daily_rankings").fetchone()[0]
    log_count = conn.execute("SELECT COUNT(*) FROM fetch_logs").fetchone()[0]
    conn.close()

    print(f"[DB UPDATED] {DB_PATH} (day boundary: UTC 00:00 / JST 09:00, today_utc={today_utc})")
    print(f"  works: {work_count} | daily_rankings: {rank_count} | fetch_logs: {log_count}")
    print(f"  exported: {SEARCH_INDEX_OUT}, {HEALTH_STATUS_OUT}, {NEEDS_REVIEW_OUT}")
    print(f"  min items rule: {MIN_ITEMS_PER_PF} items/PF (including non-anime)")

    if all_issues:
        print(f"\n[VALIDATION ISSUES DETECTED] ({len(all_issues)} records)")
        for d, pf, st, cnt, msg in all_issues[-20:]:
            print(f"  - {d} | {pf:14s} | {st:7s} | count={cnt:2d} | {msg}")
    else:
        print("\n[OK] All platforms across all archived dates passed validation (>= 10 items, no noise).")

    if args.strict and any(d == latest_date for d, *_ in all_issues):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
