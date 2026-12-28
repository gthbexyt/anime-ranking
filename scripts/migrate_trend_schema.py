#!/usr/bin/env python3
"""
trend_metrics を series_id 付き複合主キーへ移行するワンタイムスクリプト
"""
import json
import os
import shutil
import sqlite3
from datetime import datetime, timezone

DB_PATH = "data/anime_tracker.db"
STATUS_OUT = "data/trend_status.json"


def main() -> int:
    if not os.path.exists(DB_PATH):
        print(f"[ERROR] DB not found: {DB_PATH}")
        return 1

    now_iso = datetime.now(timezone.utc).isoformat()
    backup_path = f"{DB_PATH}.bak"
    shutil.copy2(DB_PATH, backup_path)

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = OFF")

    cols = {r[1] for r in conn.execute("PRAGMA table_info(trend_metrics)").fetchall()}
    if "series_id" not in cols:
        conn.executescript(
            """
            BEGIN TRANSACTION;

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

            CREATE TABLE trend_metrics_new (
                date TEXT NOT NULL,
                series_id TEXT NOT NULL,
                work_id TEXT NOT NULL,
                keyword TEXT NOT NULL,
                geo TEXT NOT NULL DEFAULT 'JP',
                interest_score INTEGER,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (date, series_id, geo)
            );

            INSERT OR IGNORE INTO trend_metrics_new (
                date, series_id, work_id, keyword, geo, interest_score, fetched_at
            )
            SELECT
                m.date,
                COALESCE(
                    (SELECT s.series_id FROM trend_series s WHERE s.work_id = m.work_id ORDER BY s.updated_at DESC LIMIT 1),
                    m.work_id || '::legacy'
                ) AS series_id,
                m.work_id,
                m.keyword,
                COALESCE(m.geo, 'JP'),
                m.interest_score,
                m.fetched_at
            FROM trend_metrics m;

            DROP TABLE trend_metrics;
            ALTER TABLE trend_metrics_new RENAME TO trend_metrics;

            CREATE INDEX IF NOT EXISTS idx_trend_series_date
                ON trend_metrics(series_id, date DESC);

            COMMIT;
            """
        )

    cond = """
        (keyword LIKE '%冰剣の魔術師%' AND (keyword LIKE '%Ⅱ%' OR keyword LIKE '%II%' OR keyword LIKE '%I%' OR keyword LIKE '%2%'))
        OR (series_id LIKE '%冰剣の魔術師%' AND (series_id LIKE '%Ⅱ%' OR series_id LIKE '%II%'))
    """
    conn.execute(f"DELETE FROM trend_metrics WHERE {cond}")
    conn.execute(f"DELETE FROM trend_logs WHERE {cond}")
    conn.execute(f"DELETE FROM trend_series WHERE {cond}")
    conn.commit()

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
        "timeframe": "today 12-m",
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

    conn.close()
    print(f"Migrated successfully. Backup saved to {backup_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
