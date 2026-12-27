import csv
import json
import os

DATA_DIR = "data"
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
OUT_CSV = os.path.join(DATA_DIR, "ranking_history.csv")

PF_CYCLE = {
    "myanimelist": "cumulative",
    "anime_trending": "weekly",
    "anime_corner": "weekly",
}

HEADER = [
    "日付",
    "クール",
    "PFキー",
    "プラットフォーム",
    "更新種別",
    "順位",
    "作品名",
    "元タイトル",
    "canonical_id",
    "アニメ判定",
    "前日比ステータス",
    "前日比順位差",
]


def main():
    if not os.path.isdir(ARCHIVE_DIR):
        print("[WARN] archive directory not found.")
        return

    files = sorted(f for f in os.listdir(ARCHIVE_DIR) if f.endswith(".json"))
    rows = []

    for fname in files:
        fpath = os.path.join(ARCHIVE_DIR, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"[WARN] skip {fname}: {e}")
            continue

        date_str = data.get("date") or fname.replace(".json", "")
        season_str = data.get("season", "")
        platforms = data.get("platforms", {})

        for pk, pf in platforms.items():
            pf_name = pf.get("name", pk)
            cycle = PF_CYCLE.get(pk, "daily")
            for item in pf.get("items", []):
                rows.append([
                    date_str,
                    season_str,
                    pk,
                    pf_name,
                    cycle,
                    item.get("rank", ""),
                    item.get("title", ""),
                    item.get("raw_title", ""),
                    item.get("canonical_id") or "",
                    "true" if item.get("is_anime") else "false",
                    item.get("status", ""),
                    item.get("diff", 0),
                ])

    with open(OUT_CSV, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(HEADER)
        writer.writerows(rows)

    print(f"[OK] Exported {len(rows)} rows from {len(files)} days -> {OUT_CSV}")


if __name__ == "__main__":
    main()
