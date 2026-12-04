import os
import re
import sys
import json
import requests
from typing import List, Set, Tuple, Optional, Dict
from ytmusicapi import YTMusic

PLAYLIST_ID = os.environ.get("YTM_PLAYLIST_ID")
OAUTH_CONTENT = os.environ.get("YTM_OAUTH_JSON")
TARGET_USER = os.environ.get("REDDIT_USER", "sepdri").strip()
TITLE_PREFIX = os.environ.get("TITLE_PREFIX", "new releases").strip().lower()

ALLOWED_FLAIRS = [
    f.strip().lower()
    for f in os.environ.get("ALLOWED_FLAIRS", "").split(",")
    if f.strip()
]

STATE_FILE = "state.json"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"

# Markers indicating a full release rather than a single track
RELEASE_MARKER_REGEX = re.compile(
    r"\b(?:full\s+album|full\s+ep|full\s+demo|full\s+stream|album|ep|demo|lp)\b",
    re.IGNORECASE,
)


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
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"processed_post_ids": sorted(list(processed_ids))}, f, indent=2)


def is_target_music_post(title: str, flair: Optional[str] = None) -> bool:
    title_lower = title.strip().lower()
    if ALLOWED_FLAIRS:
        flair_lower = (flair or "").lower().strip()
        if not any(f in flair_lower for f in ALLOWED_FLAIRS):
            return False
    return title_lower.startswith(TITLE_PREFIX)


def fetch_user_posts(username: str, processed_ids: Set[str]) -> List[Tuple[str, str, str]]:
    url = f"https://old.reddit.com/user/{username}/submitted.json?limit=25"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    }
    print(f"[*] Fetching feed: {url}")
    resp = requests.get(url, headers=headers, timeout=20)
    if resp.status_code == 429:
        raise RuntimeError("Reddit CDN throttled request (HTTP 429).")
    resp.raise_for_status()

    data = resp.json()
    posts = []
    for child in data.get("data", {}).get("children", []):
        p = child.get("data", {})
        post_id = p.get("id")
        author = p.get("author", "")
        title = p.get("title", "")
        flair = p.get("link_flair_text")
        selftext = p.get("selftext", "")

        if author.lower() != username.lower() or not post_id or post_id in processed_ids:
            continue

        if not is_target_music_post(title, flair):
            print(f"[-] Skipping non-matching post: [{post_id}] '{title}'")
            processed_ids.add(post_id)
            continue

        posts.append((post_id, title, selftext))
    return posts


def parse_release_entries(raw_text: str) -> List[Dict[str, any]]:
    """
    Parses lines in the post text, categorizing them as:
      - is_release: True (album, EP, demo, LP, full stream)
      - is_release: False (single song / standard track)
    Extracts cleaned search queries by stripping brackets and tags.
    """
    entries = []
    line_pattern = re.compile(
        r"^(?:[\d]+[\.\)]|\*|\-|\•)?\s*(?P<content>[^-\n\r]+?\s*[-–—]\s*[^-\n\r]+?)$",
        re.IGNORECASE,
    )

    for line in raw_text.splitlines():
        cleaned = line.strip().strip("*_`")
        if not cleaned or cleaned.startswith("http"):
            continue

        match = line_pattern.match(cleaned)
        if not match:
            continue

        content = match.group("content").strip()
        if len(content) <= 4 or content.lower().startswith("table of contents"):
            continue

        # Check for release tags in line: [Album], (EP), - Demo, Full Album, etc.
        is_release = bool(RELEASE_MARKER_REGEX.search(cleaned))

        # Build clean search query by removing brackets/tags like [Album], (EP)
        clean_query = re.sub(
            r"\[.*?\]|\(.*?\)",
            "",
            content,
        )
        clean_query = re.sub(r"\s+", " ", clean_query).strip()

        entries.append({
            "raw": content,
            "query": clean_query,
            "is_release": is_release,
        })

    return entries


def get_existing_video_ids(yt: YTMusic, playlist_id: str) -> Set[str]:
    existing = set()
    try:
        playlist = yt.get_playlist(playlist_id, limit=None)
        for item in playlist.get("tracks", []):
            vid = item.get("videoId")
            if vid:
                existing.add(vid)
    except Exception as e:
        print(f"[!] Warning reading playlist: {e}")
    return existing


def resolve_release_tracks(yt: YTMusic, query: str) -> List[str]:
    """
    Resolves full album/EP/demo releases:
      1. Searches 'albums' filter.
      2. If found, gets the album tracks (resolving OLAK5uy_ playlist).
      3. If no official album exists, falls back to a full-stream single video.
    """
    try:
        album_results = yt.search(query=query, filter="albums", limit=1)
        if album_results and "browseId" in album_results[0]:
            browse_id = album_results[0]["browseId"]
            album_details = yt.get_album(browse_id)
            tracks = album_details.get("tracks", [])
            video_ids = [t["videoId"] for t in tracks if t.get("videoId")]
            if video_ids:
                print(f"    [Release] Resolved official album ({len(video_ids)} tracks): '{album_results[0].get('title')}'")
                return video_ids
    except Exception as e:
        print(f"    [!] Album lookup fallback for '{query}': {e}")

    # Fallback: search for full stream video
    video_query = f"{query} full stream"
    video_results = yt.search(query=video_query, filter="videos", limit=1)
    if not video_results:
        video_results = yt.search(query=query, filter="videos", limit=1)

    if video_results and "videoId" in video_results[0]:
        vid = video_results[0]["videoId"]
        print(f"    [Release] Fallback to full-stream video: https://youtu.be/{vid}")
        return [vid]

    return []


def resolve_single_track(yt: YTMusic, query: str) -> List[str]:
    """Resolves single tracks: searches songs first, then videos."""
    results = yt.search(query=query, filter="songs", limit=1)
    if not results:
        results = yt.search(query=query, filter="videos", limit=1)

    if results and "videoId" in results[0]:
        return [results[0]["videoId"]]
    return []


def main():
    processed_ids = load_state()
    direct_target = os.environ.get("REDDIT_TARGET", "").strip()
    raw_text = os.environ.get("RAW_INPUT_TEXT", "").strip()

    posts_to_process = []

    if raw_text:
        posts_to_process.append(("manual_text", "Manual Input", raw_text))
    elif direct_target:
        clean_url = direct_target.replace("www.reddit.com", "old.reddit.com").split("?")[0].rstrip("/") + ".json"
        headers = {"User-Agent": USER_AGENT}
        data = requests.get(clean_url, headers=headers, timeout=20).json()
        p = data[0]["data"]["children"][0]["data"]
        posts_to_process.append((p.get("id"), p.get("title", ""), p.get("selftext", "")))
    else:
        posts_to_process = fetch_user_posts(TARGET_USER, processed_ids)

    if not posts_to_process:
        print(f"[*] No new matching posts from u/{TARGET_USER}.")
        save_state(processed_ids)
        return

    print(f"[*] Found {len(posts_to_process)} qualifying post(s) to process.")

    yt = init_ytmusic()
    existing_ids = get_existing_video_ids(yt, PLAYLIST_ID)
    print(f"[*] Base playlist contains {len(existing_ids)} tracks.")

    new_vids_total = []

    for post_id, title, selftext in posts_to_process:
        print(f"\n--- Processing: [{post_id}] {title} ---")
        entries = parse_release_entries(f"{title}\n{selftext}")
        print(f"[*] Extracted {len(entries)} candidate line(s).")

        for item in entries:
            query = item["query"]
            is_rel = item["is_release"]

            print(f"  > Searching ({'Album/EP' if is_rel else 'Track'}): '{query}'")

            if is_rel:
                vids = resolve_release_tracks(yt, query)
            else:
                vids = resolve_single_track(yt, query)

            if not vids:
                print(f"    [-] No match found for: '{query}'")
                continue

            for vid in vids:
                if vid in existing_ids:
                    print(f"    [=] Already present: {vid}")
                    continue
                new_vids_total.append(vid)
                existing_ids.add(vid)

        if post_id != "manual_text":
            processed_ids.add(post_id)

    if new_vids_total:
        print(f"\n[*] Appending {len(new_vids_total)} total track(s) to playlist {PLAYLIST_ID}...")
        yt.add_playlist_items(playlistId=PLAYLIST_ID, videoIds=new_vids_total, duplicates=False)
        print("[✓] Playlist updated successfully.")
    else:
        print("\n[*] No new tracks needed appending.")

    save_state(processed_ids)
    print("[✓] state.json updated.")


if __name__ == "__main__":
    main()
