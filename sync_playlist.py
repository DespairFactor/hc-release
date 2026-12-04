import os
import re
import sys
import json
import requests
from typing import List, Set, Tuple
from ytmusicapi import YTMusic

PLAYLIST_ID = os.environ.get("YTM_PLAYLIST_ID")
OAUTH_CONTENT = os.environ.get("YTM_OAUTH_JSON")

# Automated target settings (set via env or workflow)
REDDIT_SUBREDDIT = os.environ.get("REDDIT_SUBREDDIT", "").strip()
REDDIT_AUTHOR = os.environ.get("REDDIT_AUTHOR", "sepdri").strip()

STATE_FILE = "state.json"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"


def init_ytmusic() -> YTMusic:
    if not OAUTH_CONTENT:
        raise ValueError("Missing YTM_OAUTH_JSON secret.")
    with open("oauth_runner.json", "w", encoding="utf-8") as f:
        f.write(OAUTH_CONTENT)
    return YTMusic("oauth_runner.json")


def load_state() -> Set[str]:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return set(data.get("processed_post_ids", []))
        except Exception as e:
            print(f"[!] Warning reading state.json: {e}")
    return set()


def save_state(processed_ids: Set[str]):
    # Keep the state file sorted and clean
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"processed_post_ids": sorted(list(processed_ids))}, f, indent=2)


def fetch_json(url: str) -> dict:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    }
    resp = requests.get(url, headers=headers, timeout=20)
    if resp.status_code == 429:
        raise RuntimeError("Reddit CDN throttled request (HTTP 429).")
    resp.raise_for_status()
    return resp.json()


def get_unprocessed_posts(processed_ids: Set[str]) -> List[Tuple[str, str, str]]:
    """
    Finds unprocessed posts. Checks user profile submissions first, 
    or subreddit /new if specified.
    Returns: list of (post_id, title, selftext)
    """
    if REDDIT_SUBREDDIT:
        feed_url = f"https://old.reddit.com/r/{REDDIT_SUBREDDIT}/new.json?limit=15"
    elif REDDIT_AUTHOR:
        feed_url = f"https://old.reddit.com/user/{REDDIT_AUTHOR}/submitted.json?limit=15"
    else:
        return []

    print(f"[*] Checking feed: {feed_url}")
    data = fetch_json(feed_url)
    posts = []

    children = data.get("data", {}).get("children", [])
    for child in children:
        p = child.get("data", {})
        post_id = p.get("id")
        # Filter by author if inspecting a subreddit
        if REDDIT_AUTHOR and p.get("author", "").lower() != REDDIT_AUTHOR.lower():
            continue

        if post_id and post_id not in processed_ids:
            posts.append((post_id, p.get("title", ""), p.get("selftext", "")))

    return posts


def parse_tracklist(raw_text: str) -> List[str]:
    candidates = []
    pattern = re.compile(
        r"^(?:[\d]+[\.\)]|\*|\-|\•)?\s*(?P<track>[^-\n\r]+?\s*[-–—]\s*[^-\n\r]+?)(?:\s*\(.*?\))?$",
        re.IGNORECASE,
    )
    for line in raw_text.splitlines():
        cleaned = line.strip().strip("*_`")
        if not cleaned or cleaned.startswith("http"):
            continue
        match = pattern.match(cleaned)
        if match:
            candidate = match.group("track").strip()
            if len(candidate) > 4 and not candidate.lower().startswith("table of contents"):
                candidates.append(candidate)
    return candidates


def get_existing_video_ids(yt: YTMusic, playlist_id: str) -> Set[str]:
    existing = set()
    try:
        playlist = yt.get_playlist(playlist_id, limit=None)
        for item in playlist.get("tracks", []):
            vid = item.get("videoId")
            if vid:
                existing.add(vid)
    except Exception as e:
        print(f"[!] Warning reading playlist tracks: {e}")
    return existing


def resolve_video_id(yt: YTMusic, query: str) -> str:
    results = yt.search(query=query, filter="songs", limit=1)
    if not results:
        results = yt.search(query=query, filter="videos", limit=1)
    if results and "videoId" in results[0]:
        return results[0]["videoId"]
    return None


def main():
    processed_ids = load_state()
    direct_target = os.environ.get("REDDIT_TARGET", "").strip()
    raw_text = os.environ.get("RAW_INPUT_TEXT", "").strip()

    posts_to_process = []

    if raw_text:
        posts_to_process.append(("manual_text", "Manual Input", raw_text))
    elif direct_target:
        clean_url = direct_target.replace("www.reddit.com", "old.reddit.com").split("?")[0].rstrip("/") + ".json"
        data = fetch_json(clean_url)
        p = data[0]["data"]["children"][0]["data"]
        posts_to_process.append((p.get("id"), p.get("title", ""), p.get("selftext", "")))
    else:
        # Automated polling mode
        posts_to_process = get_unprocessed_posts(processed_ids)

    if not posts_to_process:
        print("[*] No new posts to process.")
        return

    print(f"[*] Found {len(posts_to_process)} post(s) to process.")

    yt = init_ytmusic()
    existing_ids = get_existing_video_ids(yt, PLAYLIST_ID)
    print(f"[*] Base playlist contains {len(existing_ids)} tracks.")

    new_vids_total = []

    for post_id, title, selftext in posts_to_process:
        print(f"\n--- Processing: [{post_id}] {title} ---")
        tracks = parse_tracklist(f"{title}\n{selftext}")
        print(f"[*] Found {len(tracks)} track candidates.")

        for track_str in tracks:
            vid = resolve_video_id(yt, track_str)
            if not vid:
                print(f"  [-] Not found: {track_str}")
                continue
            if vid in existing_ids:
                print(f"  [=] Already present: {track_str} ({vid})")
                continue

            print(f"  [+] Match found: {track_str} -> {vid}")
            new_vids_total.append(vid)
            existing_ids.add(vid)

        if post_id != "manual_text":
            processed_ids.add(post_id)

    if new_vids_total:
        print(f"\n[*] Appending {len(new_vids_total)} total track(s) to playlist...")
        yt.add_playlist_items(playlistId=PLAYLIST_ID, videoIds=new_vids_total, duplicates=False)
        print("[✓] Playlist updated.")
    else:
        print("\n[*] No new tracks needed appending.")

    # Commit updated state
    save_state(processed_ids)
    print("[✓] State updated in state.json")


if __name__ == "__main__":
    main()
