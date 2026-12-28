#!/usr/bin/env python3
"""
Googleトレンド（検索ボリューム推移）取得 & SQLite DB保存スクリプト

機能:
1. data/trend_targets.json に登録された作品の Googleトレンド (0〜100) を取得
2. レート制限 (429 Too Many Requests) 対策として、1件ずつスリープを挟んで取得
3. 取得失敗した日はゼロで埋めず、status='error' としてログを残す
4. data/anime_tracker.db の trend_metrics / trend_logs テーブルに保存
5. 確認用JSON (data/trend_status.json) を出力
"""

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone

try:
    from pytrends.request import TrendReq
except ImportError:
    print("[ERROR] pytrends is not installed. Run: pip install pytrends pandas", file=sys.stderr)
    sys.exit(1)

DB_PATH = "data/anime_tracker.db"
TARGETS_PATH = "data/trend_targets.json"
STATUS_OUT = "data/trend_status.json"


def init_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS trend_metrics (
            date TEXT NOT NULL,
            work_id TEXT NOT NULL,
            keyword TEXT NOT NULL,
            geo TEXT NOT NULL DEFAULT 'JP',
            interest_score INTEGER,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (date, work_id, geo)
        );

        CREATE TABLE IF NOT EXISTS trend_logs (
            date TEXT NOT NULL,
            work_id TEXT NOT NULL,
            keyword TEXT NOT NULL,
            geo TEXT NOT NULL,
            status TEXT NOT NULL,   -- 'ok' | 'empty' | 'error'
            error_message TEXT,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (date, work_id, geo)
        );

        CREATE INDEX IF NOT EXISTS idx_trend_work_date
            ON trend_metrics(work_id, date DESC);
        """
    )


def load_targets(path: str) -> dict:
    if not os.path.exists(path):
        print(f"[ERROR] Targets file not found: {path}", file=sys.stderr)
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def export_status_json(conn: sqlite3.Connection, now_iso: str) -> None:
    rows = conn.execute(
        """
        SELECT date, work_id, keyword, geo, interest_score
        FROM trend_metrics
        ORDER BY date DESC, work_id
        LIMIT 500
        """
    ).fetchall()

    items = [
        {
            "date": r[0],
            "work_id": r[1],
            "keyword": r[2],
            "geo": r[3],
            "interest_score": r[4],
        }
        for r in rows
    ]

    with open(STATUS_OUT, "w", encoding="utf-8") as f:
        json.dump({"generated_at": now_iso, "items": items}, f, ensure_ascii=False, indent=2)


def main() -> int:
    cfg = load_targets(TARGETS_PATH)
    geo = cfg.get("geo", "JP")
    timeframe = cfg.get("timeframe", "now 7-d")
    sleep_sec = float(cfg.get("sleep_seconds", 8))
    targets = cfg.get("targets", [])

    if not targets:
        print("[WARN] No targets configured in data/trend_targets.json")
        return 0

    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    today_str = now_utc.strftime("%Y-%m-%d")

    conn = sqlite3.connect(DB_PATH)
    init_tables(conn)

    pytrends = TrendReq(hl="ja-JP", tz=540, timeout=(10, 25))

    ok_count = 0
    err_count = 0

    for idx, t in enumerate(targets):
        work_id = str(t.get("work_id", "")).strip()
        keyword = str(t.get("keyword", "")).strip()
        if not work_id or not keyword:
            continue

        try:
            pytrends.build_payload([keyword], cat=0, timeframe=timeframe, geo=geo, gprop="")
            df = pytrends.interest_over_time()

            if df is None or df.empty or keyword not in df.columns:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO trend_logs (date, work_id, keyword, geo, status, error_message, fetched_at)
                    VALUES (?, ?, ?, ?, 'empty', 'no data returned', ?)
                    """,
                    (today_str, work_id, keyword, geo, now_iso),
                )
                print(f"  [EMPTY] {keyword}")
            else:
                # 日別平均を保存（直近7日分）
                series = df[keyword].copy()
                series.index = series.index.strftime("%Y-%m-%d")
                daily_avg = series.groupby(series.index).mean().round().astype(int)

                for d_str, score in daily_avg.items():
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO trend_metrics (date, work_id, keyword, geo, interest_score, fetched_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (d_str, work_id, keyword, geo, int(score), now_iso),
                    )

                latest_date = daily_avg.index.max()
                latest_score = int(daily_avg[latest_date])
                conn.execute(
                    """
                    INSERT OR REPLACE INTO trend_logs (date, work_id, keyword, geo, status, error_message, fetched_at)
                    VALUES (?, ?, ?, ?, 'ok', NULL, ?)
                    """,
                    (today_str, work_id, keyword, geo, now_iso),
                )
                print(f"  [OK] {keyword} -> {latest_date}: {latest_score}")
                ok_count += 1

        except Exception as e:
            err_msg = str(e)[:300]
            conn.execute(
                """
                INSERT OR REPLACE INTO trend_logs (date, work_id, keyword, geo, status, error_message, fetched_at)
                VALUES (?, ?, ?, ?, 'error', ?, ?)
                """,
                (today_str, work_id, keyword, geo, err_msg, now_iso),
            )
            print(f"  [ERROR] {keyword} -> {err_msg}", file=sys.stderr)
            err_count += 1

        if idx < len(targets) - 1:
            time.sleep(sleep_sec)

    conn.commit()
    export_status_json(conn, now_iso)
    conn.close()

    print(f"\n[TRENDS DONE] ok={ok_count} | error={err_count} | exported={STATUS_OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
