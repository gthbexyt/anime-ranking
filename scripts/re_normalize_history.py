import glob
import json
import os
from normalizer import WorkNormalizer, HISTORY_PATH

DATA_DIR = "data"
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
LATEST_PATH = os.path.join(DATA_DIR, "latest.json")


def fix_items(items, normalizer: WorkNormalizer):
    changed = 0
    for item in items:
        if item.get("is_anime"):
            continue
        raw = item.get("raw_title") or item.get("title") or ""
        if not raw:
            continue
        cid, ctitle, matched = normalizer.resolve(raw)
        if matched:
            item["canonical_id"] = cid
            item["canonical_title"] = ctitle
            item["title"] = ctitle
            item["is_anime"] = True
            if item.get("status") == "excluded":
                item["status"] = "stay"
            changed += 1
    return changed


def fix_archive_file(path: str, normalizer: WorkNormalizer):
    if not os.path.exists(path):
        return 0
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    total_changed = 0
    platforms = data.get("platforms", {})
    for pk, pdata in platforms.items():
        total_changed += fix_items(pdata.get("items", []), normalizer)

    if total_changed > 0:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"[UPDATED] {path}: {total_changed} items")
    else:
        print(f"[NO CHANGE] {path}")
    return total_changed


def fix_history_jsonl(normalizer: WorkNormalizer):
    if not os.path.exists(HISTORY_PATH):
        print(f"[SKIP] {HISTORY_PATH} not found")
        return 0

    lines = []
    changed = 0
    with open(HISTORY_PATH, "r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            rec = json.loads(line)
            if not rec.get("is_anime"):
                raw = rec.get("raw_title") or rec.get("canonical_title") or ""
                if raw:
                    cid, ctitle, matched = normalizer.resolve(raw)
                    if matched:
                        rec["canonical_id"] = cid
                        rec["canonical_title"] = ctitle
                        rec["is_anime"] = True
                        if rec.get("status") == "excluded":
                            rec["status"] = "stay"
                        changed += 1
            lines.append(json.dumps(rec, ensure_ascii=False))

    if changed > 0:
        with open(HISTORY_PATH, "w", encoding="utf-8") as f:
            for line in lines:
                f.write(line + "\n")
        print(f"[UPDATED] {HISTORY_PATH}: {changed} records")
    else:
        print(f"[NO CHANGE] {HISTORY_PATH}")
    return changed


def main():
    normalizer = WorkNormalizer()
    total = 0

    # archive/*.json を全件スキャン
    for path in sorted(glob.glob(os.path.join(ARCHIVE_DIR, "*.json"))):
        total += fix_archive_file(path, normalizer)

    # latest.json も念のため更新
    total += fix_archive_file(LATEST_PATH, normalizer)

    # history.jsonl も更新
    total += fix_history_jsonl(normalizer)

    print(f"[DONE] Total fixed: {total}")


if __name__ == "__main__":
    main()
