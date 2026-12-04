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

# Expiration window: 365 days in seconds
MAX_AGE_SECONDS = 365 * 24 * 60 * 60

ALLOWED_FLAIRS = [
    f.strip().lower()
    for f in os.environ.get("ALLOWED_FLAIRS", "").split(",")
    if f.strip()
]

STATE_FILE = "state.json"
USER_AGENT = "reddit-release-sync/1.0"

# Markers indicating a full release package rather than a standalone single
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


def load_state() -> Tuple[Set[str], Dict[str, int]]:
    """
    Reads processed post IDs and track insertion timestamps.
    Returns: (processed_post_ids_set, track_added_dates_dict)
    """
    processed_ids = set()
    track_added_dates = {}

    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                processed_ids = set(data.get("processed_post_ids", []))
                track_added_dates = data.get("track_added_dates", {})
        except Exception as e:
            print(f"[!] Warning reading state.json: {e}")

    return processed_ids, track_added_dates


def save_state(processed_ids: Set[str], track_added_dates: Dict[str, int]):
    """Saves updated post IDs and track timestamps to the JSON tracker."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {
                "processed_post_ids": sorted(list(processed_ids)),
                "track_added_dates": track_added_dates,
            },
            f,
            indent=2,
        )


def is_target_music_post(title: str, flair: Optional[str] = None) -> bool:
    """Verifies that the post matches the target criteria."""
    title_lower = title.strip().lower()

    if ALLOWED_FLAIRS:
        flair_lower = (flair or "").lower().strip()
        if not any(f in flair_lower for f in ALLOWED_FLAIRS):
            return False

    return title_lower.startswith(TITLE_PREFIX)


def fetch_user_posts(username: str, processed_ids: Set[str]) -> List[Tuple[str, str, str]]:
    """
    Fetches user submissions via Arctic Shift's official /api/posts/search endpoint.
    Scopes the query to r/Hardcore and requests explicit fields to prevent database timeouts.
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }

    primary_url = (
        f"https://arctic-shift.photon-reddit.com/api/posts/search?"
        f"author={username}&subreddit=Hardcore&limit=15&sort=desc"
        f"&fields=id,author,title,selftext,link_flair_text"
    )
    fallback_url = (
        f"https://arctic-shift.photon-reddit.com/api/posts/search?"
        f"author={username}&limit=10&sort=desc"
        f"&fields=id,author,title,selftext,link_flair_text"
    )

    data = None
    for url in [primary_url, fallback_url]:
        print(f"[*] Querying Arctic Shift: {url}")
        for attempt in range(1, 4):
            try:
                resp = requests.get(url, headers=headers, timeout=30)
                text = resp.text.strip()

                if resp.status_code == 200 and text.startswith(("{", "[")):
                    data = resp.json()
                    break
                elif "Timeout" in text or resp.status_code in (422, 429, 504):
                    wait_time = attempt * 6
                    print(f"[!] Arctic Shift database busy (Attempt {attempt}/3). Backing off {wait_time}s...")
                    time.sleep(wait_time)
                else:
                    print(f"[!] Arctic Shift returned HTTP {resp.status_code}: {text[:100]}")
                    break
            except Exception as e:
                print(f"[!] Request error on attempt {attempt}: {e}")
                time.sleep(3)

        if data and data.get("data"):
            break

    if not data or not data.get("data"):
        print("[!] Could not retrieve valid post list from Arctic Shift.")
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
    """Calculates Levenshtein-like ratio using difflib."""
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


def clean_release_title(title_str: str) -> str:
    """Strips release tags, markdown escape backslashes, quotes, and trailing noise."""
    t = re.sub(r"\[.*?\]|\(.*?\)", "", title_str)
    t = t.replace("\\", "").replace('"', "").replace("'", "")
    t = re.sub(
        r"\b(?:full\s+album|full\s+ep|full\s+demo|full\s+stream|album|ep|demo|lp)\b",
        "",
        t,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", t).strip()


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
    """Parses lines into release entries, rigorously stripping release markers and escape chars."""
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

        artist_clean = artist.replace("\\", "").strip()
        clean_title = clean_release_title(raw_title)

        clean_query = f"{artist_clean} - {clean_title}" if artist_clean else clean_title
        clean_query = re.sub(r"\s+", " ", clean_query).strip()

        entries.append({
            "raw": content,
            "artist": artist_clean,
            "title": clean_title,
            "query": clean_query,
            "is_release": is_release,
        })

    return entries


def get_current_playlist_tracks(yt: YTMusic, playlist_id: str) -> List[Dict[str, str]]:
    """
    Fetches all items in the playlist with their videoId and setVideoId.
    Returns: list of dicts: [{'videoId': ..., 'setVideoId': ...}]
    """
    tracks = []
    try:
        playlist = yt.get_playlist(playlist_id, limit=None)
        for item in playlist.get("tracks", []):
            vid = item.get("videoId")
            set_vid = item.get("setVideoId")
            if vid and set_vid:
                tracks.append({"videoId": vid, "setVideoId": set_vid})
    except Exception as e:
        print(f"[!] Warning reading playlist tracks: {e}")
    return tracks


def purge_expired_tracks(
    yt: YTMusic,
    playlist_id: str,
    current_tracks: List[Dict[str, str]],
    track_added_dates: Dict[str, int],
) -> List[Dict[str, str]]:
    """
    Identifies and removes tracks that have been in the playlist for >= 365 days.
    Returns the updated current_tracks list.
    """
    now = int(time.time())
    to_remove = []

    vid_to_set_id = {t["videoId"]: t["setVideoId"] for t in current_tracks}

    for vid, added_time in list(track_added_dates.items()):
        if now - added_time >= MAX_AGE_SECONDS:
            if vid in vid_to_set_id:
                to_remove.append({"videoId": vid, "setVideoId": vid_to_set_id[vid]})
            del track_added_dates[vid]

    if to_remove:
        print(f"\n[*] Purging {len(to_remove)} track(s) older than 365 days...")
        batch_size = 40
        total_batches = (len(to_remove) + batch_size - 1) // batch_size

        for b_idx in range(total_batches):
            chunk = to_remove[b_idx * batch_size : (b_idx + 1) * batch_size]
            print(f"  > Purging batch {b_idx + 1}/{total_batches} ({len(chunk)} tracks)...")
            yt.remove_playlist_items(playlistId=playlist_id, videos=chunk)
            time.sleep(1)

        removed_vids = {item["videoId"] for item in to_remove}
        current_tracks = [t for t in current_tracks if t["videoId"] not in removed_vids]
        print("[✓] Expired tracks purged successfully.")
    else:
        print("[*] No tracks currently exceed the 365-day expiration window.")

    return current_tracks


def resolve_full_stream_video(yt: YTMusic, entry: Dict[str, any]) -> List[str]:
    """Last resort: searches specifically for a full-album stream video upload."""
    target_artist = entry["artist"]
    target_title = entry["title"]
    queries = [
        f"{target_artist} {target_title} full album",
        f"{target_artist} {target_title} full ep",
        f"{target_artist} {target_title} full stream",
    ]

    for q in queries:
        try:
            video_results = yt.search(query=q, filter="videos", limit=5)
            for candidate in video_results:
                cand_title = candidate.get("title", "")
                cand_artists = [a.get("name", "") for a in candidate.get("artists", [])]
                art_score, tit_score = score_candidate(target_artist, target_title, cand_artists, cand_title)
                combined_score = similarity_ratio(f"{target_artist} {target_title}", cand_title)

                # Confirm it looks like a valid full release stream for this band
                if (art_score >= 0.60 and tit_score >= 0.50) or combined_score >= 0.60:
                    vid = candidate.get("videoId")
                    if vid:
                        print(f"    [Stream Fallback OK] '{cand_title}' -> https://youtu.be/{vid}")
                        return [vid]
        except Exception as e:
            print(f"    [!] Full stream search exception for '{q}': {e}")

    return []


def resolve_release_tracks(yt: YTMusic, entry: Dict[str, any]) -> List[str]:
    """
    Resolution hierarchy:
      1. Official album multi-track unpacking (OLAK5uy_...)
      2. Multi-track community playlists (2-30 tracks)
      3. Standalone individual song/video resolution
      4. Single continuous full-album stream video (ONLY if individual songs are missing)
    """
    target_artist = entry["artist"]
    target_title = entry["title"]

    queries_to_try = [
        f"{target_artist} {target_title}".strip(),
        entry["query"],
    ]

    # 1. Search official albums
    for q in queries_to_try:
        try:
            album_results = yt.search(query=q, filter="albums", limit=5)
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
            print(f"    [!] Album lookup exception for '{q}': {e}")

    # 2. Search multi-track playlists
    for q in queries_to_try:
        try:
            playlist_results = yt.search(query=q, filter="playlists", limit=5)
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
            print(f"    [!] Playlist search exception for '{q}': {e}")

    # 3. Individual track fallback
    print(f"    [-] No multi-track album/playlist found for '{entry['query']}'. Attempting individual song resolution...")
    song_vids = resolve_single_track(yt, entry)
    if song_vids:
        return song_vids

    # 4. Last resort: Full album stream video
    print(f"    [-] No individual songs matched. Checking for full-stream upload as last resort...")
    return resolve_full_stream_video(yt, entry)


def resolve_single_track(yt: YTMusic, entry: Dict[str, any]) -> List[str]:
    """Validates single song matches against artist and track title before accepting."""
    query = entry["query"]
    target_artist = entry["artist"]
    target_title = entry["title"]

    # 1. Search 'songs'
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

    # 2. Search standalone 'videos' (ignoring continuous full-album rips)
    video_results = yt.search(query=query, filter="videos", limit=3)
    for candidate in video_results:
        cand_title = candidate.get("title", "")
        if RELEASE_MARKER_REGEX.search(cand_title):
            print(f"    [!] Skipping full-stream rip during individual track pass: '{cand_title}'")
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

    processed_ids, track_added_dates = load_state()
    direct_target = os.environ.get("REDDIT_TARGET", "").strip()
    raw_text = os.environ.get("RAW_INPUT_TEXT", "").strip()

    yt = init_ytmusic()

    # 1. Fetch current playlist state
    current_tracks = get_current_playlist_tracks(yt, PLAYLIST_ID)
    print(f"[*] Base playlist contains {len(current_tracks)} tracks.")

    # Populate timestamps for existing unrecorded tracks (initialized to current time)
    now = int(time.time())
    for t in current_tracks:
        vid = t["videoId"]
        if vid not in track_added_dates:
            track_added_dates[vid] = now

    # 2. Evict any tracks older than 365 days
    current_tracks = purge_expired_tracks(yt, PLAYLIST_ID, current_tracks, track_added_dates)
    existing_video_ids = {t["videoId"] for t in current_tracks}

    # 3. Collect posts to process
    posts_to_process = []
    if raw_text:
        posts_to_process.append(("manual_text", "Manual Input", raw_text))
    elif direct_target:
        post_id_match = re.search(r"comments/([a-z0-9]+)", direct_target)
        submission_id = post_id_match.group(1) if post_id_match else direct_target.strip()
        url = f"https://arctic-shift.photon-reddit.com/api/posts/ids?ids={submission_id}"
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
        save_state(processed_ids, track_added_dates)
        return

    print(f"[*] Found {len(posts_to_process)} qualifying post(s) to process.")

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
                if vid in existing_video_ids:
                    print(f"    [=] Already present: {vid}")
                    continue
                new_vids_total.append(vid)
                existing_video_ids.add(vid)
                track_added_dates[vid] = now

        if post_id != "manual_text":
            processed_ids.add(post_id)

    # 4. Append new tracks in batches of 40
    if new_vids_total:
        print(f"\n[*] Appending {len(new_vids_total)} total track(s) to playlist {PLAYLIST_ID}...")
        batch_size = 40
        total_batches = (len(new_vids_total) + batch_size - 1) // batch_size

        for batch_idx in range(total_batches):
            start = batch_idx * batch_size
            end = start + batch_size
            chunk = new_vids_total[start:end]

            print(f"  > Batch {batch_idx + 1}/{total_batches}: Appending {len(chunk)} track(s)...")
            yt.add_playlist_items(playlistId=PLAYLIST_ID, videoIds=chunk, duplicates=False)

            if batch_idx + 1 < total_batches:
                time.sleep(1)

        print("[✓] Playlist updated successfully.")
    else:
        print("\n[*] No new tracks passed validation and deduplication.")

    save_state(processed_ids, track_added_dates)
    print("[✓] state.json updated.")


if __name__ == "__main__":
    main()
