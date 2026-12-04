#!/usr/bin/env python3
import os
import re
import sys
import json
import time
import requests
from difflib import SequenceMatcher
from typing import List, Set, Tuple, Optional, Dict
from ytmusicapi import YTMusic

PLAYLIST_ID = os.environ.get("YTM_PLAYLIST_ID")
OAUTH_CONTENT = os.environ.get("YTM_OAUTH_JSON")
BRAND_USER_ID = os.environ.get("YTM_BRAND_USER_ID", "").strip() or None
TARGET_USER = os.environ.get("REDDIT_USER", "sepdri").strip()
TITLE_PREFIX = os.environ.get("TITLE_PREFIX", "new releases").strip().lower()

ALLOWED_FLAIRS = [
    f.strip().lower()
    for f in os.environ.get("ALLOWED_FLAIRS", "").split(",")
    if f.strip()
]

STATE_FILE = "state.json"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"

# Markers indicating an album/EP/demo package rather than a single track
RELEASE_MARKER_REGEX = re.compile(
    r"\b(?:full\s+album|full\s+ep|full\s+demo|full\s+stream|album|ep|demo|lp)\b",
    re.IGNORECASE,
)

# Tokens to strip when normalizing titles for fuzzy comparisons
NOISE_TOKENS = [
    "full album", "full ep", "full demo", "full stream",
    "album", "ep", "demo", "lp", "official audio", "official video",
    "stream", "visualizer", "audio"
]


def init_ytmusic() -> YTMusic:
    """Instantiates YTMusic client with optional Brand Account user ID context."""
    if not OAUTH_CONTENT:
        raise ValueError("Missing YTM_OAUTH_JSON secret.")
    
    auth_path = "oauth_runner.json"
    with open(auth_path, "w", encoding="utf-8") as f:
        f.write(OAUTH_CONTENT)

    if BRAND_USER_ID:
        print(f"[*] Initializing YTMusic under Brand Account context: {BRAND_USER_ID}")
        return YTMusic(auth_path, user=BRAND_USER_ID)
    
    return YTMusic(auth_path)


def load_state() -> Set[str]:
    """Reads processed post IDs from the local JSON tracker."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return set(data.get("processed_post_ids", []))
        except Exception as e:
            print(f"[!] Warning reading state.json: {e}")
    return set()


def save_state(processed_ids: Set[str]):
    """Saves updated post IDs to the JSON tracker."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"processed_post_ids": sorted(list(processed_ids))}, f, indent=2)


def is_target_music_post(title: str, flair: Optional[str] = None) -> bool:
    """Verifies that the post matches the target criteria."""
    title_lower = title.strip().lower()

    if ALLOWED_FLAIRS:
        flair_lower = (flair or "").lower().strip()
        if not any(f in flair_lower for f in ALLOWED_FLAIRS):
            return False

    return title_lower.startswith(TITLE_PREFIX)


def fetch_user_posts(username: str, processed_ids: Set[str]) -> List[Tuple[str, str, str]]:
    """Fetches user submissions via Arctic Shift API."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }

    endpoints = [
        f"https://api.arctic-shift.photon-reddit.com/posts/search?author={username}&limit=15&sort=desc",
        f"https://arctic-shift.photon-reddit.com/api/posts/search?author={username}&limit=15&sort=desc",
    ]

    data = None
    for url in endpoints:
        print(f"[*] Fetching feed via Arctic Shift API: {url}")
        try:
            resp = requests.get(url, headers=headers, timeout=25)
            text = resp.text.strip()
            if resp.status_code == 200 and text.startswith(("{", "[")):
                data = resp.json()
                break
            else:
                print(f"[!] Endpoint returned HTTP {resp.status_code} or non-JSON: {text[:100]}")
        except Exception as e:
            print(f"[!] Request error on {url}: {e}")

    if not data:
        print("[!] Arctic Shift API did not return a valid JSON payload.")
        return []

    posts = []
    submissions = data.get("data", [])

    for p in submissions:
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


# ------------------ VALIDATION & MATCH SCORING ------------------

def clean_text(text: str) -> str:
    """Normalizes string for comparison: strips noise tokens, punctuation, and extra spaces."""
    s = text.lower()
    for token in NOISE_TOKENS:
        s = re.sub(rf"\b{re.escape(token)}\b", "", s)
    s = re.sub(r"[^\w\s]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def similarity_ratio(a: str, b: str) -> float:
    """Calculates similarity ratio using difflib."""
    c_a, c_b = clean_text(a), clean_text(b)
    if not c_a or not c_b:
        return 0.0
    if c_a == c_b or c_a in c_b or c_b in c_a:
        return 1.0
    return SequenceMatcher(None, c_a, c_b).ratio()


def split_artist_title(raw_str: str) -> Tuple[str, str]:
    """Splits 'Artist - Title' string into separate components."""
    parts = re.split(r"\s*[-–—]\s*", raw_str, maxsplit=1)
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return "", raw_str.strip()


def score_candidate(
    expected_artist: str,
    expected_title: str,
    candidate_artists: List[str],
    candidate_title: str
) -> Tuple[float, float]:
    """Returns (artist_score, title_score) from 0.0 to 1.0."""
    best_artist_score = 0.0
    for cand_art in candidate_artists:
        score = similarity_ratio(expected_artist, cand_art)
        if score > best_artist_score:
            best_artist_score = score

    title_score = similarity_ratio(expected_title, candidate_title)
    return best_artist_score, title_score


def parse_release_entries(raw_text: str) -> List[Dict[str, any]]:
    """Parses lines into release entries, removing bracketed noise."""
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

        is_release = bool(RELEASE_MARKER_REGEX.search(cleaned))
        artist, raw_title = split_artist_title(content)

        clean_title = re.sub(r"\[.*?\]|\(.*?\)", "", raw_title)
        clean_query = f"{artist} - {clean_title}" if artist else clean_title
        clean_query = re.sub(r"\s+", " ", clean_query).strip()

        entries.append({
            "raw": content,
            "artist": artist,
            "title": clean_title.strip(),
            "query": clean_query,
            "is_release": is_release,
        })

    return entries


def get_existing_video_ids(yt: YTMusic, playlist_id: str) -> Set[str]:
    """Retrieves all current video IDs in the target playlist for deduplication."""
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


def resolve_release_tracks(yt: YTMusic, entry: Dict[str, any]) -> List[str]:
    """Resolves releases by unpacking individual tracks from multi-track albums/playlists."""
    query = entry["query"]
    target_artist = entry["artist"]
    target_title = entry["title"]

    # 1. Search official albums and unpack all individual track video IDs
    try:
        album_results = yt.search(query=query, filter="albums", limit=5)
        for candidate in album_results:
            cand_title = candidate.get("title", "")
            cand_artists = [a.get("name", "") for a in candidate.get("artists", [])]
            art_score, tit_score = score_candidate(target_artist, target_title, cand_artists, cand_title)

            if (art_score >= 0.65 or not target_artist) and (tit_score >= 0.50 or target_title.lower() in cand_title.lower()):
                browse_id = candidate.get("browseId")
                album_details = yt.get_album(browse_id)
                tracks = album_details.get("tracks", [])
                video_ids = [t["videoId"] for t in tracks if t.get("videoId")]
                if video_ids:
                    print(f"    [Official Album OK] '{cand_title}' by {cand_artists} -> {len(video_ids)} individual tracks")
                    return video_ids
            else:
                print(f"    [!] Rejected Album Candidate: '{cand_title}' by {cand_artists} (Art: {art_score:.2f}, Tit: {tit_score:.2f})")
    except Exception as e:
        print(f"    [!] Album lookup exception for '{query}': {e}")

    # 2. Search multi-track playlists
    try:
        playlist_results = yt.search(query=f"{query}", filter="playlists", limit=5)
        for candidate in playlist_results:
            cand_title = candidate.get("title", "")
            combined_score = similarity_ratio(f"{target_artist} {target_title}", cand_title)
            
            if combined_score >= 0.55:
                browse_id = candidate.get("browseId")
                if browse_id:
                    pl_data = yt.get_playlist(browse_id, limit=None)
                    tracks = pl_data.get("tracks", [])
                    video_ids = [t["videoId"] for t in tracks if t.get("videoId")]
                    if 2 <= len(video_ids) <= 30:
                        print(f"    [Playlist Match OK] '{cand_title}' -> {len(video_ids)} individual tracks")
                        return video_ids
    except Exception as e:
        print(f"    [!] Playlist search exception for '{query}': {e}")

    # 3. Fallback: Search as a standalone song
    print(f"    [-] No multi-track album/playlist found for '{query}'. Attempting title track resolution...")
    return resolve_single_track(yt, entry)


def resolve_single_track(yt: YTMusic, entry: Dict[str, any]) -> List[str]:
    """Validates single song matches against artist and track title before accepting."""
    query = entry["query"]
    target_artist = entry["artist"]
    target_title = entry["title"]

    song_results = yt.search(query=query, filter="songs", limit=3)
    for candidate in song_results:
        cand_title = candidate.get("title", "")
        cand_artists = [a.get("name", "") for a in candidate.get("artists", [])]
        art_score, tit_score = score_candidate(target_artist, target_title, cand_artists, cand_title)

        if (art_score >= 0.70 or not target_artist) and tit_score >= 0.65:
            vid = candidate.get("videoId")
            if vid:
                print(f"    [Song Match OK] '{cand_title}' by {cand_artists} (Art: {art_score:.2f}, Tit: {tit_score:.2f})")
                return [vid]
        else:
            print(f"    [!] Rejected Song: '{cand_title}' by {cand_artists} (Art: {art_score:.2f}, Tit: {tit_score:.2f})")

    video_results = yt.search(query=query, filter="videos", limit=3)
    for candidate in video_results:
        cand_title = candidate.get("title", "")
        if RELEASE_MARKER_REGEX.search(cand_title):
            print(f"    [!] Skipping continuous stream upload video: '{cand_title}'")
            continue

        cand_artists = [a.get("name", "") for a in candidate.get("artists", [])]
        art_score, tit_score = score_candidate(target_artist, target_title, cand_artists, cand_title)
        combined_score = similarity_ratio(f"{target_artist} {target_title}", cand_title)

        if (art_score >= 0.65 and tit_score >= 0.60) or combined_score >= 0.65:
            vid = candidate.get("videoId")
            if vid:
                print(f"    [Video Match OK] '{cand_title}' (Score: {max(art_score, combined_score):.2f})")
                return [vid]
        else:
            print(f"    [!] Rejected Video: '{cand_title}' (Combined: {combined_score:.2f})")

    return []


# ------------------ MAIN PIPELINE ------------------

def main():
    if not PLAYLIST_ID:
        print("Error: Missing YTM_PLAYLIST_ID environment variable.")
        sys.exit(1)

    processed_ids = load_state()
    direct_target = os.environ.get("REDDIT_TARGET", "").strip()
    raw_text = os.environ.get("RAW_INPUT_TEXT", "").strip()

    posts_to_process = []

    if raw_text:
        posts_to_process.append(("manual_text", "Manual Input", raw_text))
    elif direct_target:
        post_id_match = re.search(r"comments/([a-z0-9]+)", direct_target)
        submission_id = post_id_match.group(1) if post_id_match else direct_target.strip()
        url = f"https://api.arctic-shift.photon-reddit.com/posts/ids?ids={submission_id}"
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        try:
            resp = requests.get(url, headers=headers, timeout=20)
            if resp.status_code == 200 and resp.text.strip().startswith(("{", "[")):
                sub_list = resp.json().get("data", [])
                if sub_list:
                    p = sub_list[0]
                    posts_to_process.append((p.get("id"), p.get("title", ""), p.get("selftext", "")))
        except Exception as e:
            print(f"[!] Direct post lookup failed: {e}")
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
            is_rel = item["is_release"]
            query = item["query"]
            print(f"\n  > Target: '{query}' ({'Release' if is_rel else 'Track'})")

            if is_rel:
                vids = resolve_release_tracks(yt, item)
            else:
                vids = resolve_single_track(yt, item)

            if not vids:
                print(f"    [-] No candidate passed validation for: '{query}'")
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

        # Chunk into batches of 40 tracks to prevent 401 payload drops
        batch_size = 40
        total_batches = (len(new_vids_total) + batch_size - 1) // batch_size
        
        for batch_idx in range(total_batches):
            start = batch_idx * batch_size
            end = start + batch_size
            chunk = new_vids_total[start:end]
            
            print(f"  > Batch {batch_idx + 1}/{total_batches}: Appending {len(chunk)} track(s)...")
            yt.add_playlist_items(playlistId=PLAYLIST_ID, videoIds=chunk, duplicates=False)
            
            # Short sleep between batches to avoid gateway throttling
            if batch_idx + 1 < total_batches:
                time.sleep(1)

        print("[✓] Playlist updated successfully.")
    else:
        print("\n[*] No new tracks passed validation and deduplication.")

    save_state(processed_ids)
    print("[✓] state.json updated.")


if __name__ == "__main__":
    main()
