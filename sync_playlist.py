#!/usr/bin/env python3
import os
import re
import sys
import json
import time
import hashlib
import requests
from difflib import SequenceMatcher
from typing import List, Set, Tuple, Optional, Dict
from ytmusicapi import YTMusic

try:
    from ytmusicapi.constants import AuthType
except ImportError:
    class AuthType:
        BROWSER = "browser"
        OAUTH = "oauth"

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
    r"\b(?:full\s+album|full\s+ep|full\s+demo|full\s+stream|album|ep|demo|lp|s/t|self\s*titled)\b",
    re.IGNORECASE,
)

GENERIC_FORMAT_TOKENS = {"lp", "ep", "demo", "st", "selftitled", "self titled", "album"}

NOISE_TOKENS = [
    "full album", "full ep", "full demo", "full stream",
    "official audio", "official video", "stream", "visualizer",
    "audio", "4k", "hate5six"
]


def generate_sapisid_hash(sapisid: str, origin: str = "https://music.youtube.com") -> str:
    """Generates the rolling SAPISIDHASH token required for authenticated YouTube operations."""
    now_ts = int(time.time())
    payload = f"{now_ts} {sapisid} {origin}"
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
    return f"SAPISIDHASH {now_ts}_{digest}"


class CustomBrowserAuthProvider:
    """Implements the interface ytmusicapi expects on self.auth."""
    def __init__(self, headers: dict, sapisid: str, origin: str):
        self.base_headers = headers
        self.sapisid = sapisid
        self.origin = origin

    def get_headers(self) -> dict:
        h = dict(self.base_headers)
        if self.sapisid:
            h["Authorization"] = generate_sapisid_hash(self.sapisid, self.origin)
        return h

    def __bool__(self):
        return True


def init_ytmusic() -> YTMusic:
    """
    Initializes YTMusic without passing auth into __init__ to avoid line 113's OAuth sniffer,
    and attaches a custom auth provider directly to self.auth so _send_request never strips
    the Authorization header.
    """
    if not OAUTH_CONTENT:
        raise ValueError("Missing YTM_OAUTH_JSON secret.")

    try:
        raw_data = json.loads(OAUTH_CONTENT)
    except Exception as e:
        raise ValueError(f"YTM_OAUTH_JSON is invalid JSON: {e}")

    cookie_str = ""
    user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:88.0) Gecko/20100101 Firefox/88.0"
    origin = "https://music.youtube.com"
    authuser = "0"

    for k, v in raw_data.items():
        kl = k.lower().strip()
        if kl == "cookie":
            cookie_str = str(v)
        elif kl == "user-agent":
            user_agent = str(v)
        elif kl in ("origin", "x-origin"):
            origin = str(v)
        elif kl in ("x-goog-authuser", "authuser"):
            authuser = str(v)

    if not cookie_str:
        raise ValueError("Cookie field missing from YTM_OAUTH_JSON.")

    # Extract SAPISID or __Secure-3PAPISID
    sapisid_match = re.search(r"(?:^|;\s*)(?:__Secure-3PAPISID|SAPISID|__Secure-1PAPISID)=([^;]+)", cookie_str)
    sapisid_val = sapisid_match.group(1).strip() if sapisid_match else None

    kwargs = {}
    if BRAND_USER_ID:
        print(f"[*] Binding user context: {BRAND_USER_ID}")
        kwargs["user"] = BRAND_USER_ID

    print("[*] Instantiating YTMusic client and mounting direct session authorization provider...")
    yt = YTMusic(**kwargs)
    yt.auth_type = AuthType.BROWSER

    base_headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
        "Content-Type": "application/json",
        "Origin": origin,
        "X-Origin": origin,
        "X-Goog-AuthUser": authuser,
        "Cookie": cookie_str,
    }

    # Attach custom auth provider directly to self.auth
    auth_provider = CustomBrowserAuthProvider(base_headers, sapisid_val, origin)
    yt.auth = auth_provider

    # Also update session and headers dictionary directly
    active_headers = auth_provider.get_headers()
    yt.headers.update(active_headers)
    yt._session.headers.update(active_headers)

    # Monkey-patch _send_request cleanly matching its exact 2-argument signature: (endpoint, body)
    original_send_request = yt._send_request

    def authenticated_send_request(endpoint: str, body: dict):
        if sapisid_val:
            auth_header = generate_sapisid_hash(sapisid_val, origin)
            yt.headers["Authorization"] = auth_header
            yt.headers["X-Origin"] = origin
            yt.headers["Origin"] = origin
            yt.headers["Cookie"] = cookie_str
            yt._session.headers.update({
                "Authorization": auth_header,
                "X-Origin": origin,
                "Origin": origin,
                "Cookie": cookie_str
            })
        return original_send_request(endpoint, body)

    yt._send_request = authenticated_send_request

    print(f"[✓] Dynamic SAPISIDHASH provider mounted (SAPISID available: {bool(sapisid_val)}).")
    return yt


def load_state() -> Tuple[Set[str], Dict[str, int], Optional[str]]:
    """
    Reads processed post IDs, track insertion timestamps, and the target playlist ID.
    Returns: (processed_ids_set, track_added_dates_dict, target_playlist_id)
    """
    processed_ids = set()
    track_added_dates = {}
    playlist_id = None

    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                processed_ids = set(data.get("processed_post_ids", []))
                track_added_dates = data.get("track_added_dates", {})
                playlist_id = data.get("target_playlist_id")
        except Exception as e:
            print(f"[!] Warning reading state.json: {e}")

    return processed_ids, track_added_dates, playlist_id


def save_state(processed_ids: Set[str], track_added_dates: Dict[str, int], playlist_id: str):
    """Saves updated post IDs, track timestamps, and persistent playlist ID."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {
                "target_playlist_id": playlist_id,
                "processed_post_ids": sorted(list(processed_ids)),
                "track_added_dates": track_added_dates,
            },
            f,
            indent=2,
        )


def get_or_create_playlist(yt: YTMusic, configured_id: Optional[str], state_id: Optional[str]) -> str:
    """
    Returns an existing verified playlist ID, or creates a new one and returns its ID.
    Validates write permissions before accepting candidate_id.
    """
    candidate_id = configured_id or state_id

    if candidate_id:
        try:
            pl_info = yt.get_playlist(candidate_id, limit=1)
            title = pl_info.get("title", "Untitled")

            # Test write access with a temporary track insert/delete
            test_vid = "dQw4w9WgXcQ"
            yt.add_playlist_items(playlistId=candidate_id, videoIds=[test_vid], duplicates=True)
            
            pl_after = yt.get_playlist(candidate_id, limit=50)
            for item in reversed(pl_after.get("tracks", [])):
                if item.get("videoId") == test_vid and item.get("setVideoId"):
                    yt.remove_playlist_items(playlistId=candidate_id, videos=[{
                        "videoId": test_vid,
                        "setVideoId": item["setVideoId"]
                    }])
                    break

            print(f"[✓] Verified write access to existing playlist: '{title}' ({candidate_id})")
            return candidate_id
        except Exception as e:
            print(f"[!] Target playlist '{candidate_id}' lacks write permissions ({e}).")
            print("[*] Creating a new playlist under this session...")

    new_title = "r/Hardcore New Releases (Auto-Sync)"
    new_desc = "Automated rolling sync of weekly hardcore releases from u/sepdri. Tracks persist for 365 days."
    print(f"[*] Creating new playlist: '{new_title}'...")

    new_id = yt.create_playlist(
        title=new_title,
        description=new_desc,
        privacy_status="PUBLIC"
    )
    print(f"[✓] Created new playlist: ID = {new_id}")
    return new_id


def is_target_music_post(title: str, flair: Optional[str] = None) -> bool:
    """Verifies that the post matches the target criteria."""
    title_lower = title.strip().lower()

    if ALLOWED_FLAIRS:
        flair_lower = (flair or "").lower().strip()
        if not any(f in flair_lower for f in ALLOWED_FLAIRS):
            return False

    return title_lower.startswith(TITLE_PREFIX)


def fetch_user_posts(username: str, processed_ids: Set[str]) -> List[Tuple[str, str, str]]:
    """Fetches user submissions via Arctic Shift's official /api/posts/search endpoint."""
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


# ------------------ HIGH-PRECISION MATCH SCORING ------------------

def clean_text(text: str) -> str:
    """Normalizes string for comparison: strips noise tokens, years, punctuation, and extra spaces."""
    s = text.lower()
    s = re.sub(r"\b(19\d\d|20\d\d)\b", "", s)
    for token in NOISE_TOKENS:
        s = re.sub(rf"\b{re.escape(token)}\b", "", s)
    s = re.sub(r"[^\w\s]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def similarity_ratio(a: str, b: str) -> float:
    """Computes sequence similarity with strict safeguards against short substring leaks."""
    c_a, c_b = clean_text(a), clean_text(b)
    if not c_a or not c_b:
        return 0.0
    if c_a == c_b:
        return 1.0

    if min(len(c_a), len(c_b)) < 5:
        return SequenceMatcher(None, c_a, c_b).ratio()

    if c_a in c_b or c_b in c_a:
        len_ratio = min(len(c_a), len(c_b)) / max(len(c_a), len(c_b))
        if len_ratio >= 0.70:
            return 1.0
        return max(0.80, len_ratio)

    return SequenceMatcher(None, c_a, c_b).ratio()


def split_artist_title(raw_str: str) -> Tuple[str, str]:
    """Splits 'Artist - Title' string into separate components."""
    parts = re.split(r"\s*[-–—]\s*", raw_str, maxsplit=1)
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return "", raw_str.strip()


def parse_duration_seconds(duration_str: Optional[str]) -> int:
    """Converts duration strings like '32:15' or '1:02:10' into total seconds."""
    if not duration_str:
        return 0
    parts = duration_str.strip().split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return 0
    return 0


def score_candidate(
    expected_artist: str,
    expected_title: str,
    candidate_artists: List[str],
    candidate_title: str,
    is_self_titled: bool = False
) -> Tuple[float, float]:
    """Returns strict (artist_score, title_score) from 0.0 to 1.0."""
    best_artist_score = 0.0
    for cand_art in candidate_artists:
        score = similarity_ratio(expected_artist, cand_art)
        if score > best_artist_score:
            best_artist_score = score

    if is_self_titled:
        title_to_artist = similarity_ratio(expected_artist, candidate_title)
        direct_title = similarity_ratio(expected_title, candidate_title)
        cand_clean = clean_text(candidate_title)
        if cand_clean in GENERIC_FORMAT_TOKENS or not cand_clean:
            title_score = 0.95
        else:
            title_score = max(title_to_artist, direct_title)
    else:
        title_score = similarity_ratio(expected_title, candidate_title)

    return best_artist_score, title_score


def parse_release_entries(raw_text: str) -> List[Dict[str, any]]:
    """Parses lines into release entries with self-titled and format awareness."""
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

        year_match = re.search(r"\b(20\d\d|19\d\d)\b", raw_title)
        release_year = year_match.group(1) if year_match else ""

        t = re.sub(r"\[.*?\]|\(.*?\)", "", raw_title)
        t = t.replace("\\", "").replace('"', "").replace("'", "").strip()

        test_norm = clean_text(t)
        is_self_titled = False

        if not test_norm or test_norm in GENERIC_FORMAT_TOKENS or test_norm == clean_text(artist_clean):
            is_self_titled = True
            clean_title = artist_clean
        else:
            scrubbed = re.sub(
                r"\b(?:full\s+album|full\s+ep|full\s+demo|full\s+stream|album|ep|demo|lp)\b",
                "",
                t,
                flags=re.IGNORECASE,
            )
            scrubbed = re.sub(r"\s+", " ", scrubbed).strip()
            clean_title = scrubbed if scrubbed else artist_clean
            if clean_title == artist_clean:
                is_self_titled = True

        clean_query = f"{artist_clean} - {clean_title}" if artist_clean else clean_title
        clean_query = re.sub(r"\s+", " ", clean_query).strip()

        entries.append({
            "raw": content,
            "artist": artist_clean,
            "title": clean_title,
            "raw_title": raw_title,
            "year": release_year,
            "query": clean_query,
            "is_release": is_release,
            "is_self_titled": is_self_titled,
        })

    return entries


def get_current_playlist_tracks(yt: YTMusic, playlist_id: str) -> List[Dict[str, str]]:
    """Fetches all items in the playlist with their videoId and setVideoId."""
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
    """Identifies and removes tracks that have been in the playlist for >= 365 days."""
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
    """Last resort: searches specifically for a full-album stream video upload (>= 10 min)."""
    target_artist = entry["artist"]
    target_title = entry["title"]
    year = entry.get("year", "")
    is_self_titled = entry.get("is_self_titled", False)

    queries = [
        f"{target_artist} {target_title} full album",
        f"{target_artist} {target_title} full ep",
        f"{target_artist} {target_title} full stream",
        f"{target_artist} full album",
    ]
    if year:
        queries.insert(0, f"{target_artist} {year} full stream")
        queries.insert(1, f"{target_artist} {target_title} {year} full album")

    seen_vids = set()
    for q in queries:
        try:
            video_results = yt.search(query=q, filter="videos", limit=5)
            for candidate in video_results:
                vid = candidate.get("videoId")
                if not vid or vid in seen_vids:
                    continue
                seen_vids.add(vid)

                cand_title = candidate.get("title", "")
                cand_artists = [a.get("name", "") for a in candidate.get("artists", [])]
                duration_str = candidate.get("duration")
                duration_sec = parse_duration_seconds(duration_str)

                if duration_sec < 600:
                    continue

                art_score, tit_score = score_candidate(
                    target_artist, target_title, cand_artists, cand_title, is_self_titled
                )
                combined_score = similarity_ratio(f"{target_artist} {target_title}", cand_title)

                if (art_score >= 0.85 and (tit_score >= 0.70 or "full" in cand_title.lower())) or combined_score >= 0.80:
                    print(f"    [Stream Fallback OK] '{cand_title}' ({duration_str}) -> https://youtu.be/{vid}")
                    return [vid]
                else:
                    print(f"    [!] Rejected Stream Candidate: '{cand_title}' (Art: {art_score:.2f}, Tit: {tit_score:.2f}, Dur: {duration_str})")
        except Exception as e:
            print(f"    [!] Full stream search exception for '{q}': {e}")

    return []


def resolve_release_tracks(yt: YTMusic, entry: Dict[str, any]) -> List[str]:
    """
    Resolution hierarchy:
      1. Official album multi-track unpacking (OLAK5uy_...)
      2. Multi-track community playlists (2-30 tracks, strict artist match)
      3. Standalone individual song/video resolution
      4. Single continuous full-album stream video (ONLY if individual songs are missing)
    """
    target_artist = entry["artist"]
    target_title = entry["title"]
    year = entry.get("year", "")
    is_self_titled = entry.get("is_self_titled", False)

    queries_to_try = [
        f"{target_artist} {target_title}".strip(),
        entry["query"],
        target_artist,
    ]
    if year:
        queries_to_try.insert(0, f"{target_artist} {year}".strip())
        queries_to_try.insert(1, f"{target_artist} {target_title} {year}".strip())
    if is_self_titled:
        queries_to_try.append(f"{target_artist} LP")
        queries_to_try.append(f"{target_artist} EP")

    seen_q = set()
    deduped_queries = []
    for q in queries_to_try:
        if q not in seen_q:
            seen_q.add(q)
            deduped_queries.append(q)

    # 1. Search official albums
    for q in deduped_queries:
        try:
            album_results = yt.search(query=q, filter="albums", limit=6)
            for candidate in album_results:
                cand_title = candidate.get("title", "")
                cand_artists = [a.get("name", "") for a in candidate.get("artists", [])]
                art_score, tit_score = score_candidate(
                    target_artist, target_title, cand_artists, cand_title, is_self_titled
                )

                if (art_score >= 0.85 or not target_artist) and (tit_score >= 0.80 or (is_self_titled and tit_score >= 0.70)):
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

    # 2. Search multi-track playlists with strict track-level artist validation
    for q in deduped_queries:
        try:
            playlist_results = yt.search(query=q, filter="playlists", limit=5)
            for candidate in playlist_results:
                cand_title = candidate.get("title", "")
                cand_author = candidate.get("author", "")
                combined_score = similarity_ratio(f"{target_artist} {target_title}", cand_title)

                if combined_score < 0.75 and not (is_self_titled and similarity_ratio(target_artist, cand_title) >= 0.80):
                    continue

                browse_id = candidate.get("browseId")
                if not browse_id:
                    continue

                pl_data = yt.get_playlist(browse_id, limit=None)
                tracks = pl_data.get("tracks", [])
                if not (2 <= len(tracks) <= 30):
                    continue

                matching_tracks = 0
                for tr in tracks[:4]:
                    tr_artists = [a.get("name", "") for a in tr.get("artists", [])]
                    for art in tr_artists:
                        if similarity_ratio(target_artist, art) >= 0.80:
                            matching_tracks += 1
                            break

                author_matches = similarity_ratio(target_artist, cand_author) >= 0.80
                if author_matches or matching_tracks >= min(2, len(tracks)):
                    video_ids = [t["videoId"] for t in tracks if t.get("videoId")]
                    if video_ids:
                        print(f"    [Playlist Match OK] '{cand_title}' (Verified Artist) -> {len(video_ids)} individual tracks")
                        return video_ids
                else:
                    print(f"    [!] Rejected Playlist (Artist Mismatch inside tracks): '{cand_title}'")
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
    is_self_titled = entry.get("is_self_titled", False)

    song_results = yt.search(query=query, filter="songs", limit=5)
    for candidate in song_results:
        cand_title = candidate.get("title", "")
        cand_artists = [a.get("name", "") for a in candidate.get("artists", [])]
        art_score, tit_score = score_candidate(target_artist, target_title, cand_artists, cand_title, is_self_titled)

        if (art_score >= 0.85 or not target_artist) and tit_score >= 0.80:
            vid = candidate.get("videoId")
            if vid:
                print(f"    [Song Match OK] '{cand_title}' by {cand_artists} (Art: {art_score:.2f}, Tit: {tit_score:.2f})")
                return [vid]
        else:
            print(f"    [!] Rejected Song: '{cand_title}' by {cand_artists} (Art: {art_score:.2f}, Tit: {tit_score:.2f})")

    video_results = yt.search(query=query, filter="videos", limit=5)
    for candidate in video_results:
        cand_title = candidate.get("title", "")
        if RELEASE_MARKER_REGEX.search(cand_title):
            print(f"    [!] Skipping full-stream rip during individual track pass: '{cand_title}'")
            continue

        cand_artists = [a.get("name", "") for a in candidate.get("artists", [])]
        art_score, tit_score = score_candidate(target_artist, target_title, cand_artists, cand_title, is_self_titled)
        combined_score = similarity_ratio(f"{target_artist} {target_title}", cand_title)

        if (art_score >= 0.85 and tit_score >= 0.75) or combined_score >= 0.85:
            vid = candidate.get("videoId")
            if vid:
                print(f"    [Video Match OK] '{cand_title}' (Score: {max(art_score, combined_score):.2f})")
                return [vid]
        else:
            print(f"    [!] Rejected Video: '{cand_title}' (Combined: {combined_score:.2f})")

    return []


# ------------------ MAIN PIPELINE ------------------

def main():
    processed_ids, track_added_dates, state_playlist_id = load_state()
    configured_playlist_id = os.environ.get("YTM_PLAYLIST_ID", "").strip() or None
    direct_target = os.environ.get("REDDIT_TARGET", "").strip()
    raw_text = os.environ.get("RAW_INPUT_TEXT", "").strip()

    yt = init_ytmusic()

    # 1. Resolve or create target playlist
    active_playlist_id = get_or_create_playlist(yt, configured_playlist_id, state_playlist_id)

    # 2. Fetch current playlist state
    current_tracks = get_current_playlist_tracks(yt, active_playlist_id)
    print(f"[*] Base playlist contains {len(current_tracks)} tracks.")

    now = int(time.time())
    for t in current_tracks:
        vid = t["videoId"]
        if vid not in track_added_dates:
            track_added_dates[vid] = now

    # 3. Evict tracks older than 365 days
    current_tracks = purge_expired_tracks(yt, active_playlist_id, current_tracks, track_added_dates)
    existing_video_ids = {t["videoId"] for t in current_tracks}

    # 4. Collect posts to process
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
        save_state(processed_ids, track_added_dates, active_playlist_id)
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

    # 5. Append new tracks in batches of 40
    if new_vids_total:
        print(f"\n[*] Appending {len(new_vids_total)} total track(s) to playlist {active_playlist_id}...")
        batch_size = 40
        total_batches = (len(new_vids_total) + batch_size - 1) // batch_size

        for batch_idx in range(total_batches):
            start = batch_idx * batch_size
            end = start + batch_size
            chunk = new_vids_total[start:end]

            print(f"  > Batch {batch_idx + 1}/{total_batches}: Appending {len(chunk)} track(s)...")
            yt.add_playlist_items(playlistId=active_playlist_id, videoIds=chunk, duplicates=False)

            if batch_idx + 1 < total_batches:
                time.sleep(1)

        print("[✓] Playlist updated successfully.")
    else:
        print("\n[*] No new tracks passed validation and deduplication.")

    save_state(processed_ids, track_added_dates, active_playlist_id)
    print(f"[✓] state.json updated with playlist ID: {active_playlist_id}")


if __name__ == "__main__":
    main()
