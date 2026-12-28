#!/usr/bin/env python3
"""
Googleトレンド 自動抽出 & バッチ分割取得スクリプト
- data/trend_overrides.json による外部オーバーライド対応
- キーワード変更・修正時の自動差し替え（旧 trend_metrics / trend_logs を削除して再取得）
- data/trend_keyword_candidates.json への正規化結果出力
- 12か月窓（today 12-m）＆ OA前4.5か月＋OA中3か月＋OA後4.5か月での自動停止
- 常時放送IPは継続更新
- 取得期間中の第2期等は同一keywordのまま series_slot を分けてDB保存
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
CANDIDATES_OUT = "data/trend_keyword_candidates.json"
DEFAULT_GEO = "JP"
DEFAULT_TIMEFRAME = "today 12-m"
DEFAULT_MAX_PER_RUN = 15
DEFAULT_SLEEP_MIN = 10.0
DEFAULT_SLEEP_MAX = 16.0

ALWAYS_ON_KEYWORDS = (
    "コウペンちゃん",
    "しろたん",
    "ドラえもん",
    "クレヨンしんちゃん",
)

# コード側の基本オーバーライド（外部 JSON があればそちらが優先・マージされる）
DEFAULT_KEYWORD_OVERRIDES: dict[str, str] = {
    "魔法少女育成計画": "魔法少女育成計画",
    "東京リベンジャーズ": "東京リベンジャーズ",
    "追放されたチート付与魔術師は気ままなセカンドライフを謳歌する": "追放されたチート付与魔術師は気ままなセカンドライフを謳歌する。",
    "ツイステッドワンダーランド": "ツイステッドワンダーランド",
    "冰剣の魔術師": "冰剣の魔術師が世界を統べる",
}

RE_REMOVE_PATTERNS = [
    re.compile(r"\s*[\(（\[【].*?[\)】\]\)]\s*"),
    re.compile(r"\s*第\s*\d+\s*期.*$", re.IGNORECASE),
    re.compile(r"\s*第[一二三四五六七八九十]+期.*$", re.IGNORECASE),
    re.compile(r"\s*\d+(st|nd|rd|th)\s*season.*$", re.IGNORECASE),
    re.compile(r"\s*season\s*\d+.*$", re.IGNORECASE),
    re.compile(r"\s*part\s*\d+.*$", re.IGNORECASE),
    re.compile(r"\s*cour\s*\d+.*$", re.IGNORECASE),
    re.compile(r"\s*s\d+\s*$", re.IGNORECASE),
    re.compile(r"\s*[^s\s]+編\s*$"),
    re.compile(r"\s*[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+\s*$"),
    re.compile(r"\s*(?:I{1,3}|IV|VI{0,3}|IX|X)\s*$", re.IGNORECASE),
    re.compile(r"\s*TVアニメ\s*", re.IGNORECASE),
    re.compile(r"\s+アニメ\s*$"),
]


def load_overrides() -> dict[str, str]:
    merged = dict(DEFAULT_KEYWORD_OVERRIDES)
    if os.path.exists(OVERRIDES_PATH):
        try:
            with open(OVERRIDES_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(k, str) and isinstance(v, str) and v.strip():
                        merged[k.strip()] = v.strip()
        except Exception as e:
            print(f"[WARN] Failed to load {OVERRIDES_PATH}: {e}", file=sys.stderr)
    return merged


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
            status TEXT NOT NULL DEFAULT 'active', -- 'active' | 'completed'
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
            status TEXT NOT NULL, -- 'ok' | 'empty' | 'error' | 'skipped_completed'
            error_message TEXT,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (date, series_id, geo)
        );

        CREATE INDEX IF NOT EXISTS idx_trend_series_date
            ON trend_metrics(series_id, date DESC);
        """
    )


def normalize_keyword(work_id: str, title: str, overrides: dict[str, str]) -> str:
    raw = str(title or "").strip()
    for key, override in overrides.items():
        if key in work_id or key in raw:
            return override

    clean = re.sub(r"[〜～].*$", "", raw)
    clean = re.sub(r"[！!？?]+.*$", "", clean) if len(clean) > 28 else clean
    for pat in RE_REMOVE_PATTERNS:
        clean = pat.sub(" ", clean)

    clean = re.sub(r"\s+", " ", clean).strip("  -–—:：#")
    if len(clean) > 36:
        m = re.match(r"^(.{12,36}?[。、・])", clean)
        if m:
            clean = m.group(1).rstrip("、・")
        else:
            clean = clean[:36].strip()

    if "魔法少女育成計画" in clean:
        return "魔法少女育成計画"
    if "東京リベンジャーズ" in clean:
        return "東京リベンジャーズ"
    if "ツイステッドワンダーランド" in clean:
        return "ツイステッドワンダーランド"
    if "追放されたチート付与魔術師" in clean:
        return "追放されたチート付与魔術師は気ままなセカンドライフを謳歌する。"
    if "冰剣の魔術師" in clean:
        return "冰剣の魔術師が世界を統べる"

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


def resolve_series_records(
    conn: sqlite3.Connection, now_utc: datetime, overrides: dict[str, str]
) -> tuple[list[dict], list[dict]]:
    has_oa_cols = {r[1] for r in conn.execute("PRAGMA table_info(works)").fetchall()}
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
    candidates = []
    replaced_count = 0

    for row in rows:
        work_id = str(row[0] or "").strip()
        title = str(row[1] or "").strip()
        if not work_id or not title:
            continue

        oa_start_str = row[3] if len(row) > 3 else None
        oa_end_str = row[4] if len(row) > 4 else None
        keyword = normalize_keyword(work_id, title, overrides)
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

        # 既存キーワードが変わっていたら、古い metrics / logs を自動削除して再取得対象に戻す
        prev = conn.execute(
            "SELECT keyword FROM trend_series WHERE series_id = ?",
            (series_id,),
        ).fetchone()
        changed = bool(prev and prev[0] != keyword)
        if changed:
            conn.execute("DELETE FROM trend_metrics WHERE series_id = ?", (series_id,))
            conn.execute("DELETE FROM trend_logs WHERE series_id = ?", (series_id,))
            replaced_count += 1
            print(f"  [AUTO-REPLACE] {series_id}: '{prev[0]}' -> '{keyword}'")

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
        candidates.append({
            "series_id": series_id,
            "work_id": work_id,
            "official_title": title,
            "keyword": keyword,
            "previous_keyword": prev[0] if prev else None,
            "changed": changed,
            "status": status,
        })

    conn.commit()
    with open(CANDIDATES_OUT, "w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_at": now_iso,
                "total": len(candidates),
                "replaced_this_run": replaced_count,
                "items": candidates,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    return resolved, candidates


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
    with open(STATUS_OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-per-run", type=int, default=DEFAULT_MAX_PER_RUN)
    parser.add_argument("--geo", type=str, default=DEFAULT_GEO)
    parser.add_argument("--timeframe", type=str, default=DEFAULT_TIMEFRAME)
    parser.add_argument("--dry-run", action="store_true", help="Export keyword candidates without calling pytrends")
    args = parser.parse_args()

    if not os.path.exists(DB_PATH):
        print(f"[ERROR] DB not found: {DB_PATH}", file=sys.stderr)
        return 1

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    today_str = now_utc.strftime("%Y-%m-%d")

    overrides = load_overrides()
    conn = sqlite3.connect(DB_PATH)
    init_tables(conn)

    all_series, candidates = resolve_series_records(conn, now_utc, overrides)
    changed_items = [c for c in candidates if c["changed"]]
    print(f"[KEYWORDS] total={len(candidates)} | changed_and_reset={len(changed_items)}")

    if args.dry_run:
        export_status_json(conn, args.timeframe, now_iso)
        conn.close()
        return 0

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
                        INSERT OR IGNORE INTO trend_metrics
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
