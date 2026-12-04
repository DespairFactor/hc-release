import os
import re
import sys
import json
import requests
from typing import List, Set
from ytmusicapi import YTMusic

PLAYLIST_ID = os.environ.get("YTM_PLAYLIST_ID")
OAUTH_CONTENT = os.environ.get("YTM_OAUTH_JSON")

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"


def init_ytmusic() -> YTMusic:
    if not OAUTH_CONTENT:
        raise ValueError("Missing YTM_OAUTH_JSON environment variable.")
    
    # Write credentials dynamically into runner workspace
    with open("oauth_runner.json", "w", encoding="utf-8") as f:
        f.write(OAUTH_CONTENT)

    return YTMusic("oauth_runner.json")


def fetch_reddit_text(target: str) -> str:
    """Fetches post text directly using old.reddit.com to bypass CDN blocks."""
    url = target.strip()
    if not url.startswith("http"):
        url = f"https://old.reddit.com/comments/{url}"
    else:
        url = url.replace("www.reddit.com", "old.reddit.com")

    clean_url = url.split("?")[0].rstrip("/") + ".json"

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    }

    resp = requests.get(clean_url, headers=headers, timeout=20)
    if resp.status_code == 429:
        raise RuntimeError("Reddit CDN throttled this request (HTTP 429). Retry in a few minutes or provide raw text.")
    resp.raise_for_status()

    data = resp.json()
    post = data[0]["data"]["children"][0]["data"]
    return f"{post.get('title', '')}\n{post.get('selftext', '')}"


def parse_tracklist(raw_text: str) -> List[str]:
    """Extracts Artist - Title lines from post body."""
    candidates = []
    lines = raw_text.splitlines()

    pattern = re.compile(
        r"^(?:[\d]+[\.\)]|\*|\-|\•)?\s*(?P<track>[^-\n\r]+?\s*[-–—]\s*[^-\n\r]+?)(?:\s*\(.*?\))?$",
        re.IGNORECASE,
    )

    for line in lines:
        cleaned = line.strip().strip("*_`")
        if not cleaned or cleaned.startswith("http"):
            continue

        match = pattern.match(cleaned)
        if match:
            candidate = match.group("track").strip()
            # Filter headers and short strings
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
        print(f"[!] Warning reading playlist: {e}")
    return existing


def resolve_video_id(yt: YTMusic, query: str) -> str:
    # Check song catalog first, fall back to videos
    results = yt.search(query=query, filter="songs", limit=1)
    if not results:
        results = yt.search(query=query, filter="videos", limit=1)

    if results and "videoId" in results[0]:
        return results[0]["videoId"]
    return None


def main():
    reddit_target = os.environ.get("REDDIT_TARGET", "").strip()
    raw_input_text = os.environ.get("RAW_INPUT_TEXT", "").strip()

    if raw_input_text:
        print("[*] Processing provided raw text input directly...")
        content = raw_input_text
    elif reddit_target:
        print(f"[*] Fetching target: {reddit_target}")
        content = fetch_reddit_text(reddit_target)
    else:
        print("Error: Neither REDDIT_TARGET nor RAW_INPUT_TEXT was provided.")
        sys.exit(1)

    tracks = parse_tracklist(content)
    if not tracks:
        print("[!] No track listings matched the 'Artist - Title' format.")
        return

    print(f"[*] Parsed {len(tracks)} track candidates.")

    yt = init_ytmusic()
    existing_ids = get_existing_video_ids(yt, PLAYLIST_ID)
    print(f"[*] Current playlist tracks: {len(existing_ids)}")

    to_add = []
    for track_str in tracks:
        vid = resolve_video_id(yt, track_str)
        if not vid:
            print(f"[-] Not found: {track_str}")
            continue

        if vid in existing_ids:
            print(f"[=] Already present: {track_str} ({vid})")
            continue

        print(f"[+] Found match: {track_str} -> {vid}")
        to_add.append(vid)
        existing_ids.add(vid)

    if to_add:
        print(f"[*] Appending {len(to_add)} tracks to playlist {PLAYLIST_ID}...")
        yt.add_playlist_items(playlistId=PLAYLIST_ID, videoIds=to_add, duplicates=False)
        print("[✓] Successfully updated playlist.")
    else:
        print("[*] All tracks already present or unmatched. Nothing to append.")


if __name__ == "__main__":
    main()
