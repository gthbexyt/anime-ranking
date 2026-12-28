#!/usr/bin/env python3
"""
Googleトレンド 自動抽出 & バッチ分割取得スクリプト
- 古い trend_metrics / trend_logs / trend_series の自動マイグレーション（series_id 対応）
- data/trend_overrides.json による表記ゆれ/例外上書き（【リボ払い】等も保持）
- 検索する人が打たない語（アニメ / 第N期 / seasonN / 編名 / 副題 / restart 等）を自動除去
- キーワード変更・表記ゆれの旧データを削除して再取得キューへ戻す
- 同一 keyword で重複している系列は、データ件数の多い正規1件だけ残してゴミデータを自動削除
- 12か月窓（today 12-m）＆ OA前4.5か月(135d)＋OA中＋OA後4.5か月(135d)での自動停止
- 常時放送IPは継続更新
- data/trend_status.json 出力
"""

import argparse
import json
import os
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

try:
    from pytrends.request import TrendReq
except ImportError:
    print("[ERROR] pytrends is not installed. Run: pip install pytrends pandas", file=sys.stderr)
    sys.exit(1)

DB_PATH = "data/anime_tracker.db"
STATUS_OUT = "data/trend_status.json"
OVERRIDES_PATH = "data/trend_overrides.json"
DEFAULT_GEO = "JP"
DEFAULT_TIMEFRAME = "today 12-m"
DEFAULT_MAX_PER_RUN = 15
DEFAULT_SLEEP_MIN = 10.0
DEFAULT_SLEEP_MAX = 16.0

DEFAULT_ALWAYS_ON_KEYWORDS = (
    "コウペンちゃん",
    "しろたん",
    "ドラえもん",
    "クレヨンしんちゃん",
)

DEFAULT_KEYWORD_OVERRIDES: dict[str, str] = {
    "貸した魔力は": "貸した魔力は【リボ払い】で強制徴収",
    "魔法少女育成計画": "魔法少女育成計画",
    "東京リベンジャーズ": "東京リベンジャーズ",
    "追放されたチート付与魔術師は気ままなセカンドライフを謳歌する": "追放されたチート付与魔術師は気ままなセカンドライフを謳歌する。",
    "ツイステッドワンダーランド": "ツイステッドワンダーランド",
    "冰剣の魔術師が世界を統べる": "冰剣の魔術師が世界を統べる",
    "アオのハコ": "アオのハコ",
    "ブラッククローバー": "ブラッククローバー",
    "薬屋のひとりごと": "薬屋のひとりごと",
    "しろたん": "しろたん",
    "ドラえもん": "ドラえもん",
    "コウペンちゃん": "コウペンちゃん",
    "クレヨンしんちゃん": "クレヨンしんちゃん",
}

RE_REMOVE_PATTERNS = [
    # カッコ書きの補足・サブタイトル
    re.compile(r"\s*[\(（\[【].*?[\)】\]\)]\s*"),
    # 期数・シーズン・クール・パート表記
    re.compile(r"\s*第\s*\d+\s*期.*$", re.IGNORECASE),
    re.compile(r"\s*第[一二三四五六七八九十]+期.*$", re.IGNORECASE),
    re.compile(r"\s*\d+(st|nd|rd|th)\s*season.*$", re.IGNORECASE),
    re.compile(r"\s*season\s*\d+.*$", re.IGNORECASE),
    re.compile(r"\s*part\s*\d+.*$", re.IGNORECASE),
    re.compile(r"\s*cour\s*\d+.*$", re.IGNORECASE),
    re.compile(r"\s*s\d+\s*$", re.IGNORECASE),
    re.compile(r"\s*(restart|re:start)\b.*$", re.IGNORECASE),
    # 末尾の「〜編」
    re.compile(r"\s*[^\s]+編\s*$"),
    # 「アニメ」「TVアニメ」など検索時に付けない語
    re.compile(r"\s*TVアニメ\s*", re.IGNORECASE),
    re.compile(r"\s*アニメ\s*$"),
    # 末尾のローマ数字（I / Ⅰ / II / Ⅱ / III / Ⅲ）
    re.compile(r"\s*[IⅠVⅤXⅩ]+$"),
]


def load_overrides_config() -> tuple[dict[str, str], tuple[str, ...]]:
    overrides = dict(DEFAULT_KEYWORD_OVERRIDES)
    always_on = list(DEFAULT_ALWAYS_ON_KEYWORDS)
    if os.path.exists(OVERRIDES_PATH):
        try:
            with open(OVERRIDES_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg.get("overrides"), dict):
                for k, v in cfg["overrides"].items():
                    if k and v:
                        overrides[str(k)] = str(v)
            if isinstance(cfg.get("always_on_keywords"), list):
                always_on = [str(x) for x in cfg["always_on_keywords"] if x]
        except Exception as e:
            print(f"[WARN] Failed to load {OVERRIDES_PATH}: {e}", file=sys.stderr)
    return overrides, tuple(always_on)


KEYWORD_OVERRIDES, ALWAYS_ON_KEYWORDS = load_overrides_config()


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def ensure_trend_schema(conn: sqlite3.Connection, now_utc: datetime) -> None:
    stamp = now_utc.strftime("%Y%m%d%H%M%S")
    now_iso = now_utc.isoformat()
    conn.execute("PRAGMA foreign_keys = OFF")

    if _table_exists(conn, "trend_series") and "series_id" not in _table_columns(conn, "trend_series"):
        legacy_name = f"trend_series_legacy_{stamp}"
        print(f"[MIGRATE] Renaming legacy trend_series -> {legacy_name}")
        conn.execute(f"ALTER TABLE trend_series RENAME TO {legacy_name}")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trend_series (
            series_id TEXT PRIMARY KEY,
            work_id TEXT NOT NULL,
            keyword TEXT NOT NULL,
            geo TEXT NOT NULL DEFAULT 'JP',
            series_slot TEXT NOT NULL DEFAULT 'default',
            is_always_on INTEGER NOT NULL DEFAULT 0,
            oa_start TEXT,
            oa_end TEXT,
            tracking_start TEXT,
            tracking_end TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            updated_at TEXT NOT NULL
        )
        """
    )

    if _table_exists(conn, "trend_metrics") and "series_id" not in _table_columns(conn, "trend_metrics"):
        legacy_name = f"trend_metrics_legacy_{stamp}"
        old_cols = _table_columns(conn, "trend_metrics")
        print(f"[MIGRATE] Migrating legacy trend_metrics -> {legacy_name}")
        conn.execute(f"ALTER TABLE trend_metrics RENAME TO {legacy_name}")
        conn.execute(
            """
            CREATE TABLE trend_metrics (
                date TEXT NOT NULL,
                series_id TEXT NOT NULL,
                work_id TEXT NOT NULL,
                keyword TEXT NOT NULL,
                geo TEXT NOT NULL DEFAULT 'JP',
                interest_score INTEGER,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (date, series_id, geo)
            )
            """
        )
        geo_expr = "COALESCE(geo, 'JP')" if "geo" in old_cols else "'JP'"
        score_expr = "interest_score" if "interest_score" in old_cols else "NULL"
        fetched_expr = "COALESCE(fetched_at, ?)" if "fetched_at" in old_cols else "?"
        conn.execute(
            f"""
            INSERT OR IGNORE INTO trend_metrics
                (date, series_id, work_id, keyword, geo, interest_score, fetched_at)
            SELECT
                date,
                COALESCE(work_id, keyword) || '::legacy',
                COALESCE(work_id, keyword),
                keyword,
                {geo_expr},
                {score_expr},
                {fetched_expr}
            FROM {legacy_name}
            """,
            (now_iso,),
        )

    if _table_exists(conn, "trend_logs") and "series_id" not in _table_columns(conn, "trend_logs"):
        legacy_name = f"trend_logs_legacy_{stamp}"
        old_cols = _table_columns(conn, "trend_logs")
        print(f"[MIGRATE] Migrating legacy trend_logs -> {legacy_name}")
        conn.execute(f"ALTER TABLE trend_logs RENAME TO {legacy_name}")
        conn.execute(
            """
            CREATE TABLE trend_logs (
                date TEXT NOT NULL,
                series_id TEXT NOT NULL,
                work_id TEXT NOT NULL,
                keyword TEXT NOT NULL,
                geo TEXT NOT NULL,
                status TEXT NOT NULL,
                error_message TEXT,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (date, series_id, geo)
            )
            """
        )
        geo_expr = "COALESCE(geo, 'JP')" if "geo" in old_cols else "'JP'"
        err_expr = "error_message" if "error_message" in old_cols else "NULL"
        fetched_expr = "COALESCE(fetched_at, ?)" if "fetched_at" in old_cols else "?"
        conn.execute(
            f"""
            INSERT OR IGNORE INTO trend_logs
                (date, series_id, work_id, keyword, geo, status, error_message, fetched_at)
            SELECT
                date,
                COALESCE(work_id, keyword) || '::legacy',
                COALESCE(work_id, keyword),
                keyword,
                {geo_expr},
                status,
                {err_expr},
                {fetched_expr}
            FROM {legacy_name}
            """,
            (now_iso,),
        )

    conn.commit()


def init_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS trend_series (
            series_id TEXT PRIMARY KEY,
            work_id TEXT NOT NULL,
            keyword TEXT NOT NULL,
            geo TEXT NOT NULL DEFAULT 'JP',
            series_slot TEXT NOT NULL DEFAULT 'default',
            is_always_on INTEGER NOT NULL DEFAULT 0,
            oa_start TEXT,
            oa_end TEXT,
            tracking_start TEXT,
            tracking_end TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS trend_metrics (
            date TEXT NOT NULL,
            series_id TEXT NOT NULL,
            work_id TEXT NOT NULL,
            keyword TEXT NOT NULL,
            geo TEXT NOT NULL DEFAULT 'JP',
            interest_score INTEGER,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (date, series_id, geo)
        );

        CREATE TABLE IF NOT EXISTS trend_logs (
            date TEXT NOT NULL,
            series_id TEXT NOT NULL,
            work_id TEXT NOT NULL,
            keyword TEXT NOT NULL,
            geo TEXT NOT NULL,
            status TEXT NOT NULL,
            error_message TEXT,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (date, series_id, geo)
        );

        CREATE INDEX IF NOT EXISTS idx_trend_series_date
            ON trend_metrics(series_id, date DESC);
        """
    )


def require_schema(conn: sqlite3.Connection) -> None:
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    missing = {"trend_series", "trend_metrics", "trend_logs"} - tables
    if missing:
        raise RuntimeError(f"Schema mismatch: missing tables {sorted(missing)}")
    if "series_id" not in _table_columns(conn, "trend_metrics"):
        raise RuntimeError("Schema mismatch: trend_metrics is missing series_id.")


def normalize_keyword(work_id: str, title: str) -> str:
    raw = str(title or "").strip()
    # 1. 最優先：個別オーバーライド辞書（work_id / タイトル部分一致）
    for key, override in KEYWORD_OVERRIDES.items():
        if key in work_id or key in raw:
            return override

    # 2. 波ダッシュ以降の副題・長文の感嘆符以降を削除
    clean = re.sub(r"[〜～].*$", "", raw)
    if len(clean) > 28:
        clean = re.sub(r"[！!？?]+.*$", "", clean)

    # 3. 検索時に打たない語をすべて除去
    for pat in RE_REMOVE_PATTERNS:
        clean = pat.sub(" ", clean)

    clean = re.sub(r"\s+", " ", clean).strip("  -–—:：#")

    # 4. それでも長いタイトルは句読点等で自然に切る
    if len(clean) > 36:
        m = re.match(r"^(.{12,36}?[。、・])", clean)
        if m:
            clean = m.group(1).rstrip("、・")
        else:
            clean = clean[:36].strip()

    # 5. 仕上げに再チェック
    for key, override in KEYWORD_OVERRIDES.items():
        if key in clean:
            return override

    return clean or raw


def parse_date(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.strptime(val[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def is_always_on_keyword(keyword: str) -> bool:
    return any(k in keyword for k in ALWAYS_ON_KEYWORDS)


def resolve_series_records(conn: sqlite3.Connection, now_utc: datetime) -> list[dict]:
    has_oa_cols = _table_columns(conn, "works")
    select_cols = ["w.work_id", "w.official_title", "w.is_tv_asahi"]
    if "oa_start" in has_oa_cols:
        select_cols.append("w.oa_start")
    if "oa_end" in has_oa_cols:
        select_cols.append("w.oa_end")

    rows = conn.execute(
        f"""
        SELECT DISTINCT {", ".join(select_cols)}
        FROM works w
        LEFT JOIN daily_rankings r ON w.work_id = r.work_id AND r.is_anime = 1
        WHERE w.is_tv_asahi = 1 OR r.work_id IS NOT NULL
        """
    ).fetchall()

    now_iso = now_utc.isoformat()
    resolved = []

    for row in rows:
        work_id = str(row[0] or "").strip()
        title = str(row[1] or "").strip()
        if not work_id or not title:
            continue

        oa_start_str = row[3] if len(row) > 3 else None
        oa_end_str = row[4] if len(row) > 4 else None
        keyword = normalize_keyword(work_id, title)
        always_on = 1 if is_always_on_keyword(keyword) else 0

        oa_start_dt = parse_date(oa_start_str)
        oa_end_dt = parse_date(oa_end_str) or (oa_start_dt + timedelta(days=90) if oa_start_dt else None)

        if always_on:
            series_id = f"{work_id}::always"
            slot = "always"
            t_start = None
            t_end = None
            status = "active"
        elif oa_start_dt and oa_end_dt:
            t_start_dt = oa_start_dt - timedelta(days=135)
            t_end_dt = oa_end_dt + timedelta(days=135)
            slot = f"oa_{oa_start_dt.strftime('%Y-%m')}"
            series_id = f"{work_id}::{slot}"
            t_start = t_start_dt.strftime("%Y-%m-%d")
            t_end = t_end_dt.strftime("%Y-%m-%d")
            status = "completed" if now_utc > t_end_dt else "active"
        else:
            existing = conn.execute(
                "SELECT series_id, tracking_start, tracking_end FROM trend_series WHERE work_id = ? ORDER BY updated_at DESC LIMIT 1",
                (work_id,),
            ).fetchone()
            if existing:
                series_id, t_start, t_end = existing
                t_end_dt = parse_date(t_end)
                status = "completed" if (t_end_dt and now_utc > t_end_dt) else "active"
                slot = series_id.split("::")[-1] if "::" in series_id else "default"
            else:
                slot = f"win_{now_utc.strftime('%Y-%m')}"
                series_id = f"{work_id}::{slot}"
                t_start = (now_utc - timedelta(days=135)).strftime("%Y-%m-%d")
                t_end = (now_utc + timedelta(days=230)).strftime("%Y-%m-%d")
                status = "active"

        conn.execute(
            """
            INSERT INTO trend_series (
                series_id, work_id, keyword, geo, series_slot, is_always_on,
                oa_start, oa_end, tracking_start, tracking_end, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(series_id) DO UPDATE SET
                keyword = excluded.keyword,
                is_always_on = excluded.is_always_on,
                oa_start = COALESCE(excluded.oa_start, trend_series.oa_start),
                oa_end = COALESCE(excluded.oa_end, trend_series.oa_end),
                tracking_start = COALESCE(excluded.tracking_start, trend_series.tracking_start),
                tracking_end = COALESCE(excluded.tracking_end, trend_series.tracking_end),
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (
                series_id, work_id, keyword, DEFAULT_GEO, slot, always_on,
                oa_start_str, oa_end_str, t_start, t_end, status, now_iso,
            ),
        )
        resolved.append({
            "series_id": series_id,
            "work_id": work_id,
            "keyword": keyword,
            "status": status,
            "is_always_on": always_on,
        })

    conn.commit()
    return resolved


def purge_stale_keyword_data(conn: sqlite3.Connection, all_series: list[dict]) -> int:
    """
    正規化後の keyword と DB（trend_metrics / trend_logs）に残っている keyword が
    一致しない系列をすべて削除し、再取得対象（pending）に戻す。
    """
    purged_series = set()
    target_kw_by_series = {s["series_id"]: s["keyword"] for s in all_series}

    for sid, wid, old_kw in conn.execute(
        "SELECT DISTINCT series_id, work_id, keyword FROM trend_metrics"
    ).fetchall():
        expected_kw = target_kw_by_series.get(sid) or normalize_keyword(wid, old_kw)
        if old_kw != expected_kw:
            conn.execute("DELETE FROM trend_metrics WHERE series_id = ?", (sid,))
            conn.execute("DELETE FROM trend_logs WHERE series_id = ?", (sid,))
            purged_series.add(sid)
            print(f"[PURGE] {sid}: '{old_kw}' != '{expected_kw}' -> deleted for re-fetch")

    for sid, wid, old_kw in conn.execute(
        "SELECT DISTINCT series_id, work_id, keyword FROM trend_logs"
    ).fetchall():
        if sid in purged_series:
            continue
        expected_kw = target_kw_by_series.get(sid) or normalize_keyword(wid, old_kw)
        if old_kw != expected_kw:
            conn.execute("DELETE FROM trend_logs WHERE series_id = ?", (sid,))
            purged_series.add(sid)
            print(f"[PURGE LOG] {sid}: '{old_kw}' != '{expected_kw}' -> cleared for re-fetch")

    if purged_series:
        conn.commit()
    return len(purged_series)


def dedupe_duplicate_series(conn: sqlite3.Connection) -> int:
    """
    同一 keyword で複数の series_id（::legacy や旧 work_id 由来など）が重複している場合、
    trend_metrics の件数が最も多い正規の1件（非 legacy 優先）だけを残し、
    残りのゴミデータ（trend_metrics / trend_logs / trend_series）を削除する。
    """
    rows = conn.execute(
        """
        SELECT s.series_id, s.keyword,
               (SELECT COUNT(*) FROM trend_metrics m WHERE m.series_id = s.series_id) AS cnt,
               CASE WHEN s.series_id LIKE '%::legacy' THEN 1 ELSE 0 END AS is_legacy,
               s.updated_at
        FROM trend_series s
        ORDER BY s.keyword, is_legacy ASC, cnt DESC, s.updated_at DESC
        """
    ).fetchall()

    seen_keywords = set()
    removed = 0
    for sid, kw, cnt, is_legacy, _ in rows:
        if kw in seen_keywords:
            conn.execute("DELETE FROM trend_metrics WHERE series_id = ?", (sid,))
            conn.execute("DELETE FROM trend_logs WHERE series_id = ?", (sid,))
            conn.execute("DELETE FROM trend_series WHERE series_id = ?", (sid,))
            removed += 1
            print(f"[DEDUPE] Removed duplicate series: {sid} ({kw}, rows={cnt}, legacy={is_legacy})")
        else:
            seen_keywords.add(kw)

    # trend_series に存在しない孤立した trend_metrics / trend_logs も削除
    conn.execute(
        "DELETE FROM trend_metrics WHERE series_id NOT IN (SELECT series_id FROM trend_series)"
    )
    conn.execute(
        "DELETE FROM trend_logs WHERE series_id NOT IN (SELECT series_id FROM trend_series)"
    )

    if removed:
        conn.commit()
    return removed


def export_status_json(conn: sqlite3.Connection, timeframe: str, now_iso: str) -> None:
    series_rows = conn.execute(
        """
        SELECT series_id, work_id, keyword, geo, series_slot, is_always_on,
               oa_start, oa_end, tracking_start, tracking_end, status
        FROM trend_series
        ORDER BY is_always_on DESC, work_id, series_slot
        """
    ).fetchall()

    metric_rows = conn.execute(
        """
        SELECT date, series_id, work_id, keyword, geo, interest_score
        FROM trend_metrics
        ORDER BY date DESC, series_id
        LIMIT 100000
        """
    ).fetchall()

    payload = {
        "generated_at": now_iso,
        "timeframe": timeframe,
        "granularity": "weekly_or_window",
        "series": [
            {
                "series_id": r[0], "work_id": r[1], "keyword": r[2], "geo": r[3],
                "series_slot": r[4], "is_always_on": bool(r[5]),
                "oa_start": r[6], "oa_end": r[7],
                "tracking_start": r[8], "tracking_end": r[9], "status": r[10],
            }
            for r in series_rows
        ],
        "items": [
            {
                "date": r[0], "series_id": r[1], "work_id": r[2],
                "keyword": r[3], "geo": r[4], "interest_score": r[5],
            }
            for r in metric_rows
        ],
    }
    os.makedirs(os.path.dirname(STATUS_OUT), exist_ok=True)
    with open(STATUS_OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-per-run", type=int, default=DEFAULT_MAX_PER_RUN)
    parser.add_argument("--geo", type=str, default=DEFAULT_GEO)
    parser.add_argument("--timeframe", type=str, default=DEFAULT_TIMEFRAME)
    args = parser.parse_args()

    if not os.path.exists(DB_PATH):
        print(f"[ERROR] DB not found: {DB_PATH}", file=sys.stderr)
        return 1

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    today_str = now_utc.strftime("%Y-%m-%d")

    conn = sqlite3.connect(DB_PATH)
    ensure_trend_schema(conn, now_utc)
    init_tables(conn)
    require_schema(conn)

    all_series = resolve_series_records(conn, now_utc)

    # 1. 旧キーワードのまま取得された古い数値・ログを削除し、再取得対象に戻す
    purged_count = purge_stale_keyword_data(conn, all_series)
    if purged_count:
        print(f"[PURGE DONE] Cleared {purged_count} series with stale keywords.")

    # 2. 同一キーワードの重複・legacy ゴミデータを削除する
    deduped_count = dedupe_duplicate_series(conn)
    if deduped_count:
        print(f"[DEDUPE DONE] Removed {deduped_count} duplicate series.")

    # dedupe 後の最新 active 系列を取得し直す
    remaining_ids = {
        r[0] for r in conn.execute("SELECT series_id FROM trend_series").fetchall()
    }
    all_series = [s for s in all_series if s["series_id"] in remaining_ids]
    active_series = [s for s in all_series if s["status"] == "active"]

    for s in all_series:
        if s["status"] == "completed":
            conn.execute(
                """
                INSERT OR IGNORE INTO trend_logs
                    (date, series_id, work_id, keyword, geo, status, error_message, fetched_at)
                VALUES (?, ?, ?, ?, ?, 'skipped_completed', NULL, ?)
                """,
                (today_str, s["series_id"], s["work_id"], s["keyword"], args.geo, now_iso),
            )

    done_today = {
        r[0]
        for r in conn.execute(
            "SELECT series_id FROM trend_logs WHERE date = ? AND geo = ? AND status = 'ok'",
            (today_str, args.geo),
        ).fetchall()
    }

    pending = [s for s in active_series if s["series_id"] not in done_today]
    batch = pending[: args.max_per_run]

    print(
        f"[TRENDS 12M] total={len(all_series)} | active={len(active_series)} | "
        f"done_today={len(done_today)} | batch={len(batch)}"
    )

    pytrends = TrendReq(hl="ja-JP", tz=540, timeout=(10, 25))
    ok_count = err_count = consecutive_429 = 0

    for idx, s in enumerate(batch):
        kw = s["keyword"]
        sid = s["series_id"]
        wid = s["work_id"]
        try:
            pytrends.build_payload([kw], cat=0, timeframe=args.timeframe, geo=args.geo, gprop="")
            df = pytrends.interest_over_time()
            if df is None or df.empty or kw not in df.columns:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO trend_logs
                        (date, series_id, work_id, keyword, geo, status, error_message, fetched_at)
                    VALUES (?, ?, ?, ?, ?, 'empty', 'no data returned', ?)
                    """,
                    (today_str, sid, wid, kw, args.geo, now_iso),
                )
                print(f"  [EMPTY] {sid} ({kw})")
                consecutive_429 = 0
            else:
                for ts, val in df[kw].items():
                    d_str = ts.strftime("%Y-%m-%d")
                    score = int(round(float(val)))
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO trend_metrics
                            (date, series_id, work_id, keyword, geo, interest_score, fetched_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (d_str, sid, wid, kw, args.geo, score, now_iso),
                    )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO trend_logs
                        (date, series_id, work_id, keyword, geo, status, error_message, fetched_at)
                    VALUES (?, ?, ?, ?, ?, 'ok', NULL, ?)
                    """,
                    (today_str, sid, wid, kw, args.geo, now_iso),
                )
                print(f"  [OK] ({idx+1}/{len(batch)}) {sid} ({kw})")
                ok_count += 1
                consecutive_429 = 0
        except Exception as e:
            err_msg = str(e)[:300]
            conn.execute(
                """
                INSERT OR REPLACE INTO trend_logs
                    (date, series_id, work_id, keyword, geo, status, error_message, fetched_at)
                VALUES (?, ?, ?, ?, ?, 'error', ?, ?)
                """,
                (today_str, sid, wid, kw, args.geo, err_msg, now_iso),
            )
            print(f"  [ERROR] {sid} ({kw}) -> {err_msg}", file=sys.stderr)
            err_count += 1
            if "429" in err_msg:
                consecutive_429 += 1
                if consecutive_429 >= 2:
                    break

        if idx < len(batch) - 1:
            time.sleep(random.uniform(DEFAULT_SLEEP_MIN, DEFAULT_SLEEP_MAX))

    conn.commit()
    export_status_json(conn, args.timeframe, now_iso)
    conn.close()
    print(f"\n[TRENDS DONE] ok={ok_count} | error={err_count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
