#!/usr/bin/env python3
"""
Googleトレンド 自動抽出 & バッチ分割取得スクリプト（日単位固定・過去日保護・検索ワード最適化）

機能:
1. data/anime_tracker.db から以下を自動で取得対象としてリストアップ:
   - テレ朝作品すべて (works.is_tv_asahi = 1)
   - 全期間で1度でもランキングへ登場したアニメ作品すべて (daily_rankings.is_anime = 1)
2. 検索ワードは原作・アニメの総合的な盛り上がりを測るため、ユーザーが実際に検索する「素のタイトル」に正規化:
   - 「アニメ」の自動付与を廃止
   - 「第2期」「2期」「Season 2」「2nd Season」「Part 2」などの続編表記を自動削除
   - 個別に調整したい作品（略称など）は KEYWORD_OVERRIDES で上書き可能
3. 最小単位を「日」にするため timeframe='today 3-m'（直近90日）で取得
4. INSERT OR IGNORE により、一度確定した過去日のスコア（放送中のピーク100等）を上書きしない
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
DEFAULT_TIMEFRAME = "today 3-m"  # 1日単位で1クール（約90日）をカバー。ピーク日が必ず100になる
DEFAULT_MAX_PER_RUN = 15
DEFAULT_SLEEP_MIN = 10.0
DEFAULT_SLEEP_MAX = 16.0

# 検索ワードを個別に上書きしたい作品があればここに追加
# 例: "作品のwork_id": "実際に検索される略称"
KEYWORD_OVERRIDES = {
    # "例: 正式タイトルが長すぎる作品": "略称",
}

# 自動で取り除く「検索する人が付けない表記」のパターン
RE_REMOVE_PATTERNS = [
    re.compile(r"\s*第\s*\d+\s*期\s*", re.IGNORECASE),
    re.compile(r"\s*第[一二三四五六七八九十]+期\s*", re.IGNORECASE),
    re.compile(r"\s*\d+(st|nd|rd|th)\s*season\s*", re.IGNORECASE),
    re.compile(r"\s*season\s*\d+\s*", re.IGNORECASE),
    re.compile(r"\s*part\s*\d+\s*", re.IGNORECASE),
    re.compile(r"\s*cour\s*\d+\s*", re.IGNORECASE),
    re.compile(r"\s*s\d+\s*$", re.IGNORECASE),
    re.compile(r"\s*TVアニメ\s*", re.IGNORECASE),
    re.compile(r"\s+アニメ\s*$"),
]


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


def build_keyword(work_id: str, title: str) -> str:
    if work_id in KEYWORD_OVERRIDES:
        return KEYWORD_OVERRIDES[work_id]

    clean = str(title or "").strip()
    for pat in RE_REMOVE_PATTERNS:
        clean = pat.sub(" ", clean)

    # 連続空白を整理し、前後の余計な記号を落とす
    clean = re.sub(r"\s+", " ", clean).strip()
    clean = clean.strip(" -–—:：")
    return clean or str(title or "").strip()


def collect_target_works(conn: sqlite3.Connection, lookback_days: int = 7) -> list[tuple[str, str]]:
    since_date = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    rows = conn.execute(
        """
        SELECT
            w.work_id,
            w.official_title,
            w.is_tv_asahi,
            SUM(CASE WHEN r.date >= ? THEN 1 ELSE 0 END) AS recent_cnt,
            COUNT(r.date) AS total_cnt
        FROM works w
        LEFT JOIN daily_rankings r
            ON w.work_id = r.work_id
            AND r.is_anime = 1
        WHERE w.is_tv_asahi = 1
           OR r.work_id IS NOT NULL
        GROUP BY w.work_id
        ORDER BY w.is_tv_asahi DESC, recent_cnt DESC, total_cnt DESC, w.official_title ASC
        """,
        (since_date,),
    ).fetchall()

    targets = []
    seen = set()
    for wid, title, _is_tv, _recent, _total in rows:
        if not wid or not title or wid in seen:
            continue
        seen.add(wid)
        targets.append((wid, build_keyword(wid, title)))
    return targets


def export_status_json(conn: sqlite3.Connection, timeframe: str, now_iso: str) -> None:
    rows = conn.execute(
        """
        SELECT date, work_id, keyword, geo, interest_score
        FROM trend_metrics
        ORDER BY date DESC, work_id
        LIMIT 50000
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
        json.dump(
            {
                "generated_at": now_iso,
                "timeframe": timeframe,
                "granularity": "daily",
                "items": items,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch daily Google Trends in batches from SQLite DB")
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

    # 本日すでに取得成功 (status='ok') 済みの work_id のみ除外（empty は再試行対象）
    done_today = {
        r[0]
        for r in conn.execute(
            "SELECT work_id FROM trend_logs WHERE date = ? AND geo = ? AND status = 'ok'",
            (today_str, args.geo),
        ).fetchall()
    }

    pending = [(wid, kw) for wid, kw in all_targets if wid not in done_today]
    batch = pending[: args.max_per_run]

    print(
        f"[TRENDS BATCH] timeframe={args.timeframe} (daily, insert-ignore) | "
        f"total_targets={len(all_targets)} | done_today={len(done_today)} | "
        f"pending={len(pending)} | this_run={len(batch)}"
    )

    if not batch:
        export_status_json(conn, args.timeframe, now_iso)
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
                series = df[keyword]
                inserted_cnt = 0
                peak_date = ""
                peak_score = -1
                latest_date = ""
                latest_score = 0

                for ts, val in series.items():
                    d_str = ts.strftime("%Y-%m-%d")
                    score = int(round(float(val)))
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO trend_metrics (date, work_id, keyword, geo, interest_score, fetched_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (d_str, work_id, keyword, args.geo, score, now_iso),
                    )
                    if cur.rowcount > 0:
                        inserted_cnt += 1
                    if score > peak_score:
                        peak_score = score
                        peak_date = d_str
                    latest_date = d_str
                    latest_score = score

                conn.execute(
                    """
                    INSERT OR REPLACE INTO trend_logs (date, work_id, keyword, geo, status, error_message, fetched_at)
                    VALUES (?, ?, ?, ?, 'ok', NULL, ?)
                    """,
                    (today_str, work_id, keyword, args.geo, now_iso),
                )
                print(
                    f"  [OK] ({idx+1}/{len(batch)}) {keyword} -> "
                    f"new_days={inserted_cnt} | latest {latest_date}: {latest_score} | peak {peak_date}: {peak_score}"
                )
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

            if "429" in err_msg:
                consecutive_429 += 1
                if consecutive_429 >= 2:
                    print("[ABORT] Consecutive 429 detected. Stopping early to cool down.", file=sys.stderr)
                    break

        if idx < len(batch) - 1:
            time.sleep(random.uniform(DEFAULT_SLEEP_MIN, DEFAULT_SLEEP_MAX))

    conn.commit()
    export_status_json(conn, args.timeframe, now_iso)
    conn.close()

    print(f"\n[TRENDS DONE] ok={ok_count} | error={err_count} | remaining={max(0, len(pending) - ok_count)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
