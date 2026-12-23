import argparse
import json
import os
import time
import requests

MASTER_PATH = "data/works_master.json"
ANILIST_URL = "https://graphql.anilist.co"


def fetch_season_anime_anilist(year: int, season: str) -> list:
    season_upper = season.upper()  # WINTER / SPRING / SUMMER / FALL
    query = """
    query ($page: Int, $year: Int, $season: MediaSeason) {
      Page(page: $page, perPage: 50) {
        pageInfo { hasNextPage }
        media(type: ANIME, season: $season, seasonYear: $year, sort: POPULARITY_DESC) {
          idMal
          title {
            native
            romaji
            english
          }
          synonyms
        }
      }
    }
    """
    all_entries = []
    page = 1
    while True:
        variables = {"page": page, "year": year, "season": season_upper}
        try:
            res = requests.post(
                ANILIST_URL,
                json={"query": query, "variables": variables},
                timeout=20,
            )
            if res.status_code == 429:
                print(f"[WAIT] Rate limited on page {page}. Sleeping 3s...")
                time.sleep(3)
                continue
            res.raise_for_status()
            payload = res.json()
        except Exception as e:
            print(f"[ERROR] Failed to fetch {year} {season} page {page}: {e}")
            break

        page_data = payload.get("data", {}).get("Page", {})
        media = page_data.get("media", [])
        if not media:
            break

        all_entries.extend(media)
        print(f"[INFO] Fetched page {page} ({len(media)} items)")

        if not page_data.get("pageInfo", {}).get("hasNextPage"):
            break
        page += 1
        time.sleep(0.8)
    return all_entries


def extract_aliases(entry: dict) -> list:
    t = entry.get("title", {}) or {}
    candidates = [t.get("native"), t.get("romaji"), t.get("english")]
    for syn in entry.get("synonyms", []) or []:
        if syn:
            candidates.append(syn)

    seen = set()
    unique = []
    for c in candidates:
        if not c:
            continue
        cleaned = c.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            unique.append(cleaned)
    return unique


def load_existing_master(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {w["canonical_id"]: w for w in data.get("works", []) if "canonical_id" in w}
    except Exception:
        return {}


def build_master(year: int, season: str, output_path: str = MASTER_PATH):
    season_label = f"{year}-{season}"
    print(f"[START] Building master dictionary for {season_label} via AniList API")
    existing_map = load_existing_master(output_path)
    entries = fetch_season_anime_anilist(year, season)
    added = 0
    updated = 0

    for entry in entries:
        mal_id = entry.get("idMal")
        if not mal_id:
            continue
        cid = f"mal_{mal_id}"
        t = entry.get("title", {}) or {}
        # 日本語タイトル（native）を最優先
        title = (t.get("native") or t.get("romaji") or t.get("english") or "").strip()
        if not title:
            continue
        new_aliases = extract_aliases(entry)
        if cid in existing_map:
            work = existing_map[cid]
            merged = list(work.get("aliases", []))
            for a in new_aliases:
                if a not in merged:
                    merged.append(a)
            work["aliases"] = merged
            work["canonical_title"] = title
            if not work.get("season"):
                work["season"] = season_label
            updated += 1
        else:
            existing_map[cid] = {
                "canonical_id": cid,
                "canonical_title": title,
                "season": season_label,
                "aliases": new_aliases,
            }
            added += 1

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    sorted_works = sorted(existing_map.values(), key=lambda x: x["canonical_id"])
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+09:00"),
                "total_works": len(sorted_works),
                "works": sorted_works,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    print(f"[DONE] Saved {len(sorted_works)} works (added: {added}, updated: {updated})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--season", type=str, required=True, choices=["winter", "spring", "summer", "fall"])
    parser.add_argument("--output", type=str, default=MASTER_PATH)
    args = parser.parse_args()
    build_master(args.year, args.season, args.output)
