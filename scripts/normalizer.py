import difflib
import json
import os
import re
import unicodedata

MASTER_PATH = "data/works_master.json"
HISTORY_PATH = "data/history.jsonl"

RE_BADGE_PREFIX = re.compile(
    r"^(?:[^\s]+?のバッジ|新エピソードのバッジ|シーズン最終話のバッジ|新シーズンのバッジ|新シリーズのバッジ|新着のバッジ|新エピソード|新シーズン|新シリーズ|最新話配信中|配信中|独占配信|新着)\s*"
)


def strip_badge_prefix(text: str) -> str:
    """タイトル先頭に混入したバッジ文言（例: 新エピソードのバッジ）を除去する"""
    if not text:
        return ""
    return RE_BADGE_PREFIX.sub("", text.strip()).strip()


def normalize_text(text: str) -> str:
    """文字コード・全角半角・記号・スペース・期数表記を正規化して比較用キーを作る"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", strip_badge_prefix(text)).lower().strip()
    s = re.sub(r"(第\s*\d+\s*期|season\s*\d+|\d+(st|nd|rd|th)\s*season|part\s*\d+)", "", s)
    s = re.sub(r"[\s:：!！?？・\-―〜~'\"（）()\[\]【】]", "", s)
    return s


class WorkNormalizer:
    def __init__(self, master_path: str = MASTER_PATH):
        self.master_path = master_path
        self.works = []
        self.alias_map = {}
        self._load()

    def _load(self):
        if os.path.exists(self.master_path):
            with open(self.master_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                self.works = data.get("works", [])
        for w in self.works:
            for alias in w.get("aliases", []) + [w["canonical_title"]]:
                key = normalize_text(alias)
                if key:
                    self.alias_map[key] = w

    def resolve(self, raw_title: str, fuzzy_threshold: float = 0.72):
        cleaned = strip_badge_prefix(raw_title)
        key = normalize_text(cleaned)
        if not key:
            return None, cleaned, False

        # 第1段階: 正規化完全一致
        if key in self.alias_map:
            w = self.alias_map[key]
            return w["canonical_id"], w["canonical_title"], True

        # 第2段階A: 包含一致（サブタイトル有無・略称の吸収）
        best_sub_work = None
        best_sub_len = 0
        for alias_key, w in self.alias_map.items():
            if len(alias_key) < 4 or len(key) < 4:
                continue
            if alias_key in key or key in alias_key:
                overlap_len = min(len(alias_key), len(key))
                if overlap_len > best_sub_len:
                    best_sub_len = overlap_len
                    best_sub_work = w
        if best_sub_work and best_sub_len >= 4:
            return best_sub_work["canonical_id"], best_sub_work["canonical_title"], True

        # 第2段階B: 類似度判定（difflib）
        best_ratio = 0.0
        best_work = None
        for alias_key, w in self.alias_map.items():
            if len(alias_key) < 3:
                continue
            ratio = difflib.SequenceMatcher(None, key, alias_key).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_work = w

        if best_work and best_ratio >= fuzzy_threshold:
            return best_work["canonical_id"], best_work["canonical_title"], True

        return None, cleaned, False

    def save_unmatched_log(self, unmatched_titles: list, path: str = "data/unmatched.json"):
        unique = sorted(set(unmatched_titles))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(unique, f, ensure_ascii=False, indent=2)


def append_daily_history(date_str: str, season: str, platforms: dict):
    os.makedirs(os.path.dirname(HISTORY_PATH), exist_ok=True)
    kept_lines = []
    if os.path.exists(HISTORY_PATH):
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    rec = json.loads(line)
                    if rec.get("date") != date_str:
                        kept_lines.append(line.strip())

    new_lines = []
    for pf_key, pdata in platforms.items():
        for item in pdata.get("items", []):
            record = {
                "date": date_str,
                "season": season,
                "platform": pf_key,
                "rank": item["rank"],
                "is_anime": item["is_anime"],
                "canonical_id": item.get("canonical_id"),
                "canonical_title": item.get("canonical_title") or item["title"],
                "raw_title": item.get("raw_title") or item["title"],
                "status": item.get("status"),
                "diff": item.get("diff", 0),
            }
            new_lines.append(json.dumps(record, ensure_ascii=False))

    with open(HISTORY_PATH, "w", encoding="utf-8") as f:
        for line in kept_lines + new_lines:
            f.write(line + "\n")
