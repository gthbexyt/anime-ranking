#!/usr/bin/env python3
"""
Googleトレンド 自動抽出 & バッチ分割取得スクリプト

機能:
1. data/anime_tracker.db から以下を自動で取得対象としてリストアップ:
   - テレ朝作品すべて (works.is_tv_asahi = 1)
   - 直近7日間にランキングへ登場したアニメ作品すべて (daily_rankings.is_anime = 1)
2. 1回の実行で取得する件数を上限 MAX_PER_RUN (デフォルト15件) に制限
3. 本日まだ取得成功 (status='ok') していない作品を優先的に取得
4. 1件ごとにランダムゆらぎ付きスリープを挟み 429 エラーを回避
5. data/trend_status.json に全作品の最新履歴を出力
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
DEFAULT_GEO = "JP"
DEFAULT_TIMEFRAME = "now 7-d"
DEFAULT_MAX_PER_RUN = 15
DEFAULT_SLEEP_MIN = 10.0
DEFAULT_SLEEP_MAX = 16.0

RE_HAS_JP = re.compile(r"[\u3040-\u30FF\u3400-\u9FFF]")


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


def build_keyword(title: str) -> str:
    clean = str(title or "").strip()
    # 短すぎるタイトルや一般名詞と被りやすいタイトルは「アニメ」を付与
    if len(clean) <= 5 and RE_HAS_JP.search(clean) and "アニメ" not in clean:
        return f"{clean} アニメ"
    return clean


def collect_target_works(conn: sqlite3.Connection, lookback_days: int = 7) -> list[tuple[str, str]]:
    """
    テレ朝作品すべて ＋ 直近 lookback_days 日間にランキング登場したアニメ作品すべて を返す
    優先順: テレ朝作品 -> 登場回数が多い作品
    """
    since_date = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    rows = conn.execute(
        """
        SELECT
            w.work_id,
            w.official_title,
            w.is_tv_asahi,
            COUNT(r.date) AS rank_cnt
        FROM works w
        LEFT JOIN daily_rankings r
            ON w.work_id = r.work_id
            AND r.is_anime = 1
            AND r.date >= ?
        WHERE w.is_tv_asahi = 1
           OR r.date IS NOT NULL
        GROUP BY w.work_id
        ORDER BY w.is_tv_asahi DESC, rank_cnt DESC, w.official_title ASC
        """,
        (since_date,),
    ).fetchall()

    targets = []
    seen = set()
    for wid, title, _is_tv, _cnt in rows:
        if not wid or not title or wid in seen:
            continue
        seen.add(wid)
        targets.append((wid, build_keyword(title)))
    return targets


def export_status_json(conn: sqlite3.Connection, now_iso: str) -> None:
    rows = conn.execute(
        """
        SELECT date, work_id, keyword, geo, interest_score
        FROM trend_metrics
        ORDER BY date DESC, work_id
        LIMIT 3000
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
    parser = argparse.ArgumentParser(description="Fetch Google Trends in batches from SQLite DB")
    parser.add_argument("--max-per-run", type=int, default=DEFAULT_MAX_PER_RUN)
    parser.add_argument("--geo", type=str, default=DEFAULT_GEO)
    parser.add_argument("--timeframe", type=str, default=DEFAULT_TIMEFRAME)
    args = parser.parse_args()

    if not os.path.exists(DB_PATH):
        print(f"[ERROR] DB not found: {DB_PATH}. Run scripts/build_db.py first.", file=sys.stderr)
        return 1

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    today_str = now_utc.strftime("%Y-%m-%d")

    conn = sqlite3.connect(DB_PATH)
    init_tables(conn)

    all_targets = collect_target_works(conn, lookback_days=7)

    # 本日すでに取得成功 (ok / empty) 済みの work_id を除外
    done_today = {
        r[0]
        for r in conn.execute(
            "SELECT work_id FROM trend_logs WHERE date = ? AND geo = ? AND status IN ('ok', 'empty')",
            (today_str, args.geo),
        ).fetchall()
    }

    pending = [(wid, kw) for wid, kw in all_targets if wid not in done_today]
    batch = pending[: args.max_per_run]

    print(f"[TRENDS BATCH] total_targets={len(all_targets)} | done_today={len(done_today)} | pending={len(pending)} | this_run={len(batch)}")

    if not batch:
        export_status_json(conn, now_iso)
        conn.close()
        print("[TRENDS DONE] All targets already fetched today.")
        return 0

    pytrends = TrendReq(hl="ja-JP", tz=540, timeout=(10, 25))
    ok_count = 0
    err_count = 0
    consecutive_429 = 0

    for idx, (work_id, keyword) in enumerate(batch):
        try:
            pytrends.build_payload([keyword], cat=0, timeframe=args.timeframe, geo=args.geo, gprop="")
            df = pytrends.interest_over_time()

            if df is None or df.empty or keyword not in df.columns:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO trend_logs (date, work_id, keyword, geo, status, error_message, fetched_at)
                    VALUES (?, ?, ?, ?, 'empty', 'no data returned', ?)
                    """,
                    (today_str, work_id, keyword, args.geo, now_iso),
                )
                print(f"  [EMPTY] {keyword}")
                consecutive_429 = 0
            else:
                series = df[keyword].copy()
                series.index = series.index.strftime("%Y-%m-%d")
                daily_avg = series.groupby(series.index).mean().round().astype(int)

                for d_str, score in daily_avg.items():
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO trend_metrics (date, work_id, keyword, geo, interest_score, fetched_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (d_str, work_id, keyword, args.geo, int(score), now_iso),
                    )

                latest_date = daily_avg.index.max()
                latest_score = int(daily_avg[latest_date])
                conn.execute(
                    """
                    INSERT OR REPLACE INTO trend_logs (date, work_id, keyword, geo, status, error_message, fetched_at)
                    VALUES (?, ?, ?, ?, 'ok', NULL, ?)
                    """,
                    (today_str, work_id, keyword, args.geo, now_iso),
                )
                print(f"  [OK] ({idx+1}/{len(batch)}) {keyword} -> {latest_date}: {latest_score}")
                ok_count += 1
                consecutive_429 = 0

        except Exception as e:
            err_msg = str(e)[:300]
            conn.execute(
                """
                INSERT OR REPLACE INTO trend_logs (date, work_id, keyword, geo, status, error_message, fetched_at)
                VALUES (?, ?, ?, ?, 'error', ?, ?)
                """,
                (today_str, work_id, keyword, args.geo, err_msg, now_iso),
            )
            print(f"  [ERROR] {keyword} -> {err_msg}", file=sys.stderr)
            err_count += 1

            # 429が2回連続したら今回は早めに切り上げて次回バッチに回す
            if "429" in err_msg:
                consecutive_429 += 1
                if consecutive_429 >= 2:
                    print("[ABORT] Consecutive 429 detected. Stopping early to cool down.", file=sys.stderr)
                    break

        if idx < len(batch) - 1:
            time.sleep(random.uniform(DEFAULT_SLEEP_MIN, DEFAULT_SLEEP_MAX))

    conn.commit()
    export_status_json(conn, now_iso)
    conn.close()

    print(f"\n[TRENDS DONE] ok={ok_count} | error={err_count} | remaining={max(0, len(pending) - ok_count)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
