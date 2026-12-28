import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import musicbrainzngs
import requests
from pathlib import Path
from bs4 import BeautifulSoup
import sqlite3

DEFAULT_CONFIG_DIR = os.path.expanduser("~/.config/mb_dl")
DEFAULT_CONFIG_FILE = os.path.join(DEFAULT_CONFIG_DIR, "config.json")
DEFAULT_DB_FILE = os.path.join(DEFAULT_CONFIG_DIR, "mb_dl.db")
DEFAULT_EDIT_LIST_DIR = os.path.join(DEFAULT_CONFIG_DIR, "edit_lists")
DEFAULT_SPOTDL_CONFIG = os.path.expanduser("~/.config/spotdl/config.json")
DEFAULT_CONFIG_FILE = os.path.join(os.getcwd(), "mb_dl_config.json")
DEFAULT_EDIT_LISTS_DIR = os.path.expanduser("~/.config/mb_dl/edit_lists")


def load_config(config_path: str = DEFAULT_CONFIG_FILE) -> dict:
    """Loads default settings from a local JSON config file if it exists."""
    if not os.path.exists(config_path):
        return {}
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as e:
        print(f"⚠️ Could not read config at {config_path}: {e}")
        return {}

DB_FILE = DEFAULT_DB_FILE


def set_db_file(path: str):
    global DB_FILE
    DB_FILE = os.path.expanduser(path)


def load_config(config_path: str = DEFAULT_CONFIG_FILE) -> dict:
    config_path = os.path.expanduser(config_path)
    config = {
        "db_path": DEFAULT_DB_FILE,
        "edit_list_dir": DEFAULT_EDIT_LIST_DIR,
        "yt_dlp_path": None,
        "spotdl_config_path": None,
    }

    config_dir = os.path.dirname(config_path)
    if config_dir:
        os.makedirs(config_dir, exist_ok=True)

    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                user_config = json.load(f)
                if isinstance(user_config, dict):
                    config.update(user_config)
        except Exception as e:
            print(f"⚠️ Could not read config file at {config_path}: {e}")
    else:
        # Create default config file if using standard path
        if config_path == DEFAULT_CONFIG_FILE:
            try:
                default_content = {
                    "db_path": DEFAULT_DB_FILE,
                    "edit_list_dir": DEFAULT_EDIT_LIST_DIR,
                    "yt_dlp_path": "",
                    "spotdl_config_path": "",
                }
                with open(config_path, "w", encoding="utf-8") as f:
                    json.dump(default_content, f, indent=4)
                print(f"⚙️ Created default config file at: {config_path}")
            except Exception as e:
                print(f"⚠️ Could not create default config file at {config_path}: {e}")

    # Migrate legacy ./mb_dl.db if new DB location does not exist yet
    target_db = os.path.expanduser(config.get("db_path") or DEFAULT_DB_FILE)
    cwd_db = os.path.join(os.getcwd(), "mb_dl.db")
    if not os.path.exists(target_db) and os.path.exists(cwd_db):
        try:
            os.makedirs(os.path.dirname(target_db), exist_ok=True)
            shutil.copy2(cwd_db, target_db)
            print(f"📦 Migrated existing database from {cwd_db} to {target_db}")
        except Exception as e:
            print(f"⚠️ Could not migrate legacy database: {e}")

    # Expand any ~ in paths
    if config.get("db_path"):
        config["db_path"] = os.path.expanduser(config["db_path"])
    if config.get("edit_list_dir"):
        config["edit_list_dir"] = os.path.expanduser(config["edit_list_dir"])
    if config.get("yt_dlp_path"):
        config["yt_dlp_path"] = os.path.expanduser(config["yt_dlp_path"])
    if config.get("spotdl_config_path"):
        config["spotdl_config_path"] = os.path.expanduser(config["spotdl_config_path"])

    return config


def init_db():
    """Creates SQLite tables if they do not exist."""
    db_dir = os.path.dirname(DB_FILE)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        # Registry table for individual ISRCs / MBIDs
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS registry (
                key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                data TEXT NOT NULL
            )
        """)
        # Cache table for entire albums (Spotify or MB Release IDs)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS album_cache (
                release_id TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()

def load_isrc_registry() -> dict:
    init_db()
    registry = {}
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT key, status, data FROM registry")
        for key, status, data_json in cursor.fetchall():
            try:
                registry[key] = {"status": status, "data": json.loads(data_json)}
            except json.JSONDecodeError:
                continue
    return registry

def save_isrc_registry(registry: dict):
    init_db()
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        for key, val in registry.items():
            data_json = json.dumps(val.get("data", {}))
            cursor.execute(
                """
                INSERT INTO registry (key, status, data)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    status = excluded.status,
                    data = excluded.data
                """,
                (key, val.get("status", "unresolved"), data_json)
            )
        conn.commit()

def get_cached_album(release_id: str) -> dict | None:
    init_db()
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT data FROM album_cache WHERE release_id = ?", (release_id,))
        row = cursor.fetchone()
        if row:
            try:
                return json.loads(row[0])
            except json.JSONDecodeError:
                return None
    return None

def save_cached_album(release_id: str, data: dict):
    init_db()
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO album_cache (release_id, data)
            VALUES (?, ?)
            ON CONFLICT(release_id) DO UPDATE SET
                data = excluded.data,
                updated_at = CURRENT_TIMESTAMP
            """,
            (release_id, json.dumps(data))
        )
        conn.commit()

# Initialize MusicBrainz (User-Agent required by MB policy)
musicbrainzngs.set_useragent(
    "MBSyncUtils",
    "1.0",
    "https://github.com/yourusername/mb_sync_utils",
)

def load_env_file():
    """Simple parser for .env file if present in the current working directory."""
    env_path = os.path.join(os.getcwd(), ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    os.environ.setdefault(key.strip(), val.strip().strip('"\''))

def parse_input_source(url_or_id: str) -> tuple[str, str]:
    """
    Parses input string to determine source type and target ID.
    Returns: ('spotify' | 'mb_release', source_id)
    """
    # Check for MusicBrainz Release URL or UUID
    mb_url_match = re.search(r"musicbrainz\.org/release/([a-f0-9\-]{36})", url_or_id, re.IGNORECASE)
    if mb_url_match:
        return ("mb_release", mb_url_match.group(1))

    # Check for standalone UUID format (MB release ID)
    if re.match(r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$", url_or_id, re.IGNORECASE):
        return ("mb_release", url_or_id)

    # Check for Spotify URL or 22-char ID
    spotify_match = re.search(r"([a-zA-Z0-9]{22})", url_or_id)
    if spotify_match:
        return ("spotify", spotify_match.group(1))

    raise ValueError("Invalid input. Please provide a valid Spotify Album URL/ID or MusicBrainz Release URL/MBID.")

def parse_duration_to_seconds(dur_str: str) -> int:
    """Converts duration strings like '03:38', '1:03:38', or millisecond strings '234920' into total seconds."""
    if not dur_str:
        return 0
    dur_str = str(dur_str).strip()
    if ":" in dur_str:
        parts = dur_str.split(":")
        try:
            if len(parts) == 2:  # MM:SS
                return int(parts[0]) * 60 + int(parts[1])
            elif len(parts) == 3:  # HH:MM:SS
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        except ValueError:
            return 0
    elif dur_str.isdigit():
        val = int(dur_str)
        if val > 10000:  # Value is in milliseconds
            return val // 1000
        return val
    return 0


def resolve_ytdlp_path(custom_path: str = None, config_path: str = None) -> str:
    if custom_path and os.path.exists(custom_path):
        return custom_path

    if config_path and os.path.exists(config_path):
        return config_path

    env_path = os.getenv("YTDLP_PATH")
    if env_path and os.path.exists(env_path):
        return env_path

    home = os.path.expanduser("~")
    candidates = [
        "yt-dlp",
        f"{home}/.local/bin/yt-dlp",
        f"{home}/.local/share/uv/tools/spotdl/bin/yt-dlp",
        "/usr/local/bin/yt-dlp",
        "/usr/bin/yt-dlp",
    ]

    for candidate in candidates:
        if candidate == "yt-dlp":
            if shutil.which("yt-dlp"):
                return "yt-dlp"
        elif os.path.exists(candidate):
            return candidate

    return "yt-dlp"


def get_spotdl_output_template() -> str:
    config_path = os.getenv("SPOTDL_CONFIG_PATH", DEFAULT_SPOTDL_CONFIG)
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config_data = json.load(f)
                output_str = config_data.get("output")
                if output_str:
                    return output_str
        except Exception as e:
            print(f"⚠️ Could not read SpotDL config at {config_path}: {e}")

    return "/media/Put/Downloads/yt-fetch/music/{album}/{artists} - {title}.{output-ext}"


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/*?:"<>|]', "", name).strip()


def build_output_path(template: str, album: str, artist: str, title: str, track_num: int, ext: str = "mp3") -> str:
    safe_album = sanitize_filename(album)
    safe_artist = sanitize_filename(artist)
    safe_title = sanitize_filename(title)
    formatted_num = f"{track_num:02d}"

    path = template
    replacements = {
        "{album}": safe_album,
        "{artists}": safe_artist,
        "{artist}": safe_artist,
        "{title}": safe_title,
        "{track-number}": formatted_num,
        "{track_number}": formatted_num,
        "{disc-number}": "01",
        "{disc_number}": "01",
        "{output-ext}": ext,
        "{ext}": ext,
    }

    for key, value in replacements.items():
        path = path.replace(key, value)

    return path

def extract_spotify_id(url_or_id: str) -> str:
    match = re.search(r"([a-zA-Z0-9]{22})", url_or_id)
    if not match:
        raise ValueError("Invalid Spotify Album URL or ID")
    return match.group(1)

def _parse_simple_providers_yaml(raw_text: str) -> dict:
    """Lightweight fallback YAML parser for isrc_providers.yaml when PyYAML is not installed."""
    providers = {}
    current_name = None
    in_providers = False

    for raw_line in raw_text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        stripped = line.strip()

        if indent == 0:
            in_providers = stripped == "providers:"
            current_name = None
            continue
        if not in_providers:
            continue

        if indent == 2 and stripped.endswith(":"):
            current_name = stripped[:-1].strip()
            providers[current_name] = {}
        elif indent >= 4 and current_name and ":" in stripped:
            key, val = stripped.split(":", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key == "priority":
                val = int(val)
            providers[current_name][key] = val

    return {"providers": providers}


def load_isrc_providers(config_path: str = "isrc_providers.yaml") -> list[tuple[str, dict]]:
    """Loads enabled ISRC providers from YAML, sorted by priority descending (0 = disabled)."""
    path = Path(__file__).resolve().parent / config_path
    if not path.exists():
        raise FileNotFoundError(f"ISRC provider config not found: {path}")

    raw_text = path.read_text(encoding="utf-8")
    try:
        import yaml
        data = yaml.safe_load(raw_text) or {}
    except ImportError:
        data = _parse_simple_providers_yaml(raw_text)

    providers = data.get("providers", {})
    enabled = [
        (name, cfg)
        for name, cfg in providers.items()
        if int(cfg.get("priority", 0)) > 0
    ]
    enabled.sort(key=lambda item: int(item[1].get("priority", 0)), reverse=True)
    return enabled


def _parse_isrchunt_html(res: requests.Response) -> dict:
    soup = BeautifulSoup(res.text, "html.parser")

    # Resilient Album Title Extraction
    album_title_elem = soup.find("h1", class_="card-title") or soup.find("h1") or soup.find("h2")
    album_title = album_title_elem.text.strip() if album_title_elem else "Unknown Album"

    # Resilient Artist Extraction
    artist_p = soup.find(lambda tag: tag.name in ["p", "div", "span"] and "Artist:" in tag.text)
    album_artist_name = artist_p.text.replace("Artist:", "").strip() if artist_p else "Various Artists"

    # Find Table
    table = soup.find("table")
    if not table:
        return {"album": album_title, "artist": album_artist_name, "tracks": []}

    tracks = []
    rows = table.find_all("tr")

    for row in rows:
        cols = row.find_all("td")
        if len(cols) >= 4:
            track_num = cols[0].text.strip()
            spotify_title = html.unescape(cols[1].text.strip())
            dur_raw = cols[2].text.strip()

            # Find ISRC using regex pattern anywhere in column or text
            isrc_match = re.search(r"[A-Z]{2}[A-Z0-9]{3}\d{7}", row.text)
            spotify_isrc = isrc_match.group(0) if isrc_match else cols[3].text.strip()

            dur_sec = parse_duration_to_seconds(dur_raw)

            if spotify_isrc and len(spotify_isrc) == 12:
                tracks.append(
                    {
                        "track_number": int(track_num) if track_num.isdigit() else len(tracks) + 1,
                        "title": spotify_title,
                        "duration_sec": dur_sec,
                        "isrc": spotify_isrc,
                    }
                )

    return {"album": album_title, "artist": album_artist_name, "tracks": tracks}


def _parse_deezer_bridge(res: requests.Response) -> dict:
    """Resolves album/artist from Spotify's public oEmbed/page and fetches ISRCs from Deezer's public API."""
    oembed_data = res.json()
    album_title = (oembed_data.get("title") or "").strip()
    album_artist_name = (oembed_data.get("author_name") or "").strip()

    if not album_artist_name and "url=" in res.url:
        album_url = res.url.split("url=", 1)[1].split("&", 1)[0]
        page_res = requests.get(album_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        if page_res.ok:
            m = re.search(r"<title[^>]*>(.*?)</title>", page_res.text, re.DOTALL)
            if m:
                raw_title = html.unescape(m.group(1)).replace(" | Spotify", "")
                for sep in (" - Album by ", " - Single by ", " - EP by "):
                    if sep in raw_title:
                        album_title, album_artist_name = raw_title.split(sep, 1)
                        album_title = album_title.strip()
                        album_artist_name = album_artist_name.strip()
                        break

    if not album_title:
        raise ValueError(f"Could not resolve album title from Spotify oEmbed: {oembed_data}")

    album_title = re.sub(r"^Listen to\s+", "", album_title, flags=re.IGNORECASE).strip()

    query = f'artist:"{album_artist_name}" album:"{album_title}"' if album_artist_name else f'album:"{album_title}"'
    search = requests.get("https://api.deezer.com/search/album", params={"q": query}, timeout=15).json()
    if not search.get("data"):
        search = requests.get(
            "https://api.deezer.com/search/album",
            params={"q": f"{album_artist_name} {album_title}".strip()},
            timeout=15,
        ).json()
    if not search.get("data"):
        raise LookupError(f"No matching album found on Deezer for '{album_artist_name} - {album_title}'")

    deezer_album_id = search["data"][0]["id"]
    deezer_album = requests.get(f"https://api.deezer.com/album/{deezer_album_id}", timeout=15).json()

    tracks = []
    for t in deezer_album.get("tracks", {}).get("data", []):
        track_detail = requests.get(f"https://api.deezer.com/track/{t['id']}", timeout=15).json()
        isrc = (track_detail.get("isrc") or "").strip()
        if isrc and len(isrc) == 12:
            tracks.append(
                {
                    "track_number": track_detail.get("track_position") or len(tracks) + 1,
                    "title": track_detail.get("title") or t.get("title", ""),
                    "duration_sec": int(track_detail.get("duration") or t.get("duration") or 0),
                    "isrc": isrc,
                }
            )

    return {
        "album": deezer_album.get("title") or album_title,
        "artist": (deezer_album.get("artist") or {}).get("name") or album_artist_name or "Various Artists",
        "tracks": tracks,
    }


def _parse_placeholder_provider(res: requests.Response) -> dict:
    """Placeholder parser for alternative ISRC providers; falls back to HTML table/ISRC extraction."""
    return _parse_isrchunt_html(res)


PROVIDER_PARSERS = {
    "deezer_bridge": _parse_deezer_bridge,
    "isrchunt": _parse_isrchunt_html,
    "spotisrc": _parse_placeholder_provider,
    "anotherlookup": _parse_placeholder_provider,
}


def fetch_spotify_isrc_tracks(spotify_id: str) -> dict:
    """Fetches Spotify album track ISRCs using enabled providers in priority order."""
    providers = load_isrc_providers()
    if not providers:
        raise RuntimeError("No enabled ISRC providers found in isrc_providers.yaml (all priorities <= 0).")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    }

    errors = []
    for name, cfg in providers:
        url_template = cfg.get("url_template", "")
        parser_key = cfg.get("parser", name)
        parser_fn = PROVIDER_PARSERS.get(parser_key)
        if not url_template or not parser_fn:
            errors.append(f"{name}: missing url_template or unknown parser '{parser_key}'")
            continue

        target_url = url_template.format(release_id=spotify_id)
        try:
            print(f"🌐 Trying ISRC provider '{name}' (priority {cfg.get('priority')})...")
            res = requests.get(target_url, headers=headers, timeout=15)
            res.raise_for_status()
            return parser_fn(res)
        except Exception as exc:
            errors.append(f"{name}: {exc}")

    raise RuntimeError("All enabled ISRC providers failed:\n  - " + "\n  - ".join(errors))

def fetch_musicbrainz_release_tracks(release_mbid: str) -> dict:
    """Fetches album metadata and track details directly from a MusicBrainz Release MBID."""
    print(f"🌐 Fetching release from MusicBrainz (MBID: {release_mbid})...")
    time.sleep(1.0) # Rate limit requirement
    
    try:
        res = musicbrainzngs.get_release_by_id(
            release_mbid, 
            includes=["recordings", "isrcs", "artist-credits", "media"]
        )
    except musicbrainzngs.ResponseError as e:
        raise RuntimeError(f"Failed to fetch MusicBrainz release {release_mbid}: {e}")

    release = res.get("release", {})
    album_title = release.get("title", "Unknown Album")
    album_artist = release.get("artist-credit-phrase", "Various Artists")

    tracks = []
    track_counter = 1

    for medium in release.get("medium-list", []):
        for track in medium.get("track-list", []):
            recording = track.get("recording", {})
            rec_id = recording.get("id")
            title = track.get("title") or recording.get("title", "Unknown Track")
            
            # Extract length (MB returns length in milliseconds)
            dur_ms = int(recording.get("length", 0)) if recording.get("length") else 0
            dur_sec = dur_ms // 1000

            # Get ISRC if present on MB recording, otherwise fallback to MBID key
            isrc_list = recording.get("isrc-list", [])
            primary_isrc = isrc_list[0] if isrc_list else f"MBID:{rec_id}"

            tracks.append({
                "track_number": track_counter,
                "title": title,
                "duration_sec": dur_sec,
                "isrc": primary_isrc,
                "mbid": rec_id,
            })
            track_counter += 1

    return {
        "album": album_title,
        "artist": album_artist,
        "tracks": tracks,
    }

def evaluate_mb_recording(
    mbid: str,
    title: str,
    num: int,
    fallback_artist: str,
    target_duration_sec: int = 0,
    isrc: str | None = None,
) -> tuple[dict | None, dict | None]:
    """
    Evaluates a specific MusicBrainz Recording MBID as the Source of Truth.
    Checks duration tolerance, extracts artist credits, and looks for valid YouTube Music links.
    """
    try:
        time.sleep(1.0)  # MB Rate limit requirement
        rec_detail = musicbrainzngs.get_recording_by_id(mbid, includes=["url-rels", "artist-credits"])
        rec_data = rec_detail.get("recording", {})

        # 1. Duration Check (5s tolerance)
        TOLERANCE_SEC = 5
        mb_ms = int(rec_data.get("length", 0)) if rec_data.get("length") else 0
        mb_sec = mb_ms // 1000

        if target_duration_sec > 0 and mb_sec > 0:
            if abs(target_duration_sec - mb_sec) > TOLERANCE_SEC:
                print(f"   ⚠️ Duration mismatch on MBID {mbid[:8]}: Target ({target_duration_sec}s) vs MB ({mb_sec}s)")
                return None, {
                    "track_number": num,
                    "title": title,
                    "isrc": isrc or "N/A",
                    "mbid": mbid,
                    "mb_url": f"https://musicbrainz.org/recording/{mbid}",
                    "reason": f"Track duration mismatch ({target_duration_sec}s vs MB {mb_sec}s)",
                    "yt_urls": [],
                }

        # 2. Extract Artist Credit
        song_artist = rec_data.get("artist-credit-phrase") or fallback_artist

        # 3. Check YouTube Relations
        relations = rec_data.get("url-relation-list", [])
        ytm_strict_urls = []
        std_yt_urls = []

        for rel in relations:
            if rel.get("ended") in ["true", True]:
                continue

            target_url = rel.get("target", "").strip()
            if "music.youtube.com" in target_url:
                ytm_strict_urls.append(target_url)
            elif "youtube.com" in target_url or "youtu.be" in target_url:
                std_yt_urls.append(target_url)

        unique_ytm = list(dict.fromkeys(ytm_strict_urls))
        unique_std = list(dict.fromkeys(std_yt_urls))

        # Case A: Exactly 1 active music.youtube.com link
        if len(unique_ytm) == 1:
            print(f"   ✅ Single YTM Link Found on MBID {mbid[:8]}: {unique_ytm[0]}")
            return {
                "track_number": num,
                "title": title,
                "artist": song_artist,
                "isrc": isrc or "N/A",
                "mbid": mbid,
                "yt_url": unique_ytm[0],
                "duration_sec": target_duration_sec or mb_sec,
            }, None

        # Case B: Multiple active YTM links
        if len(unique_ytm) > 1:
            print(f"   ⚠️ Multiple YTM links on MBID {mbid[:8]}")
            return None, {
                "track_number": num,
                "title": title,
                "isrc": isrc or "N/A",
                "mbid": mbid,
                "mb_url": f"https://musicbrainz.org/recording/{mbid}",
                "reason": f"Multiple competing YTM links on recording ({len(unique_ytm)})",
                "yt_urls": unique_ytm,
            }

        # Case C: No YTM links linked on MB
        reason = f"No YTM links found (Standard YT links exist: {len(unique_std)})" if unique_std else "No YouTube links linked on MB"
        print(f"   ⚠️ {reason}")
        return None, {
            "track_number": num,
            "title": title,
            "isrc": isrc or "N/A",
            "mbid": mbid,
            "mb_url": f"https://musicbrainz.org/recording/{mbid}",
            "reason": reason,
            "yt_urls": unique_std,
        }

    except musicbrainzngs.ResponseError as e:
        print(f"   ❌ MB Response Error for MBID {mbid[:8]}: {e}")
        return None, {
            "track_number": num,
            "title": title,
            "isrc": isrc or "N/A",
            "mbid": mbid,
            "mb_url": f"https://musicbrainz.org/recording/{mbid}",
            "reason": "MB API error",
            "yt_urls": [],
        }


def resolve_track(
    title: str,
    num: int,
    fallback_artist: str,
    duration_sec: int = 0,
    mbid: str | None = None,
    isrc: str | None = None,
) -> tuple[dict | None, dict | None]:
    """
    Main resolution orchestrator.
    If MBID is provided, evaluates directly.
    If only ISRC is provided, looks up matching MBIDs on MB first.
    """
    # PATH A: Direct MBID provided (e.g. from MusicBrainz Release)
    if mbid:
        print(f"[{num:02d}] Evaluating MBID: {mbid[:8]}... ({title})")
        return evaluate_mb_recording(mbid, title, num, fallback_artist, duration_sec, isrc=isrc)

    # PATH B: Only ISRC provided (e.g. from Spotify) -> Find MBIDs via ISRC
    if isrc and not isrc.startswith("MBID:"):
        print(f"[{num:02d}] Resolving ISRC {isrc} to MBID... ({title})")
        try:
            time.sleep(1.0)
            isrc_res = musicbrainzngs.get_recordings_by_isrc(isrc)
            recording_list = isrc_res.get("isrc", {}).get("recording-list", [])

            if not recording_list:
                return None, {
                    "track_number": num,
                    "title": title,
                    "isrc": isrc,
                    "mb_url": f"https://musicbrainz.org/isrc/{isrc}",
                    "reason": "ISRC not found on MusicBrainz",
                    "yt_urls": [],
                }

            # Try candidate MBIDs matching this ISRC
            for rec in recording_list:
                candidate_mbid = rec["id"]
                dl_item, issue_item = evaluate_mb_recording(
                    candidate_mbid, title, num, fallback_artist, duration_sec, isrc=isrc
                )
                if dl_item:
                    return dl_item, None  # Resolved!

            # If none matched valid criteria, report using the primary MBID
            primary_mbid = recording_list[0]["id"]
            return None, {
                "track_number": num,
                "title": title,
                "isrc": isrc,
                "mbid": primary_mbid,
                "mb_url": f"https://musicbrainz.org/recording/{primary_mbid}",
                "reason": "No valid YTM match among recordings for this ISRC",
                "yt_urls": [],
            }

        except musicbrainzngs.ResponseError as e:
            return None, {
                "track_number": num,
                "title": title,
                "isrc": isrc,
                "reason": f"ISRC lookup error: {e}",
                "mb_url": f"https://musicbrainz.org/isrc/{isrc}",
                "yt_urls": [],
            }

    return None, {
        "track_number": num,
        "title": title,
        "reason": "Missing both MBID and valid ISRC",
        "mb_url": "N/A",
        "yt_urls": [],
    }

def process_album(release_id: str, source_type: str = "spotify", refresh: bool = False, recheck_unresolved: bool = True) -> dict:
    registry = load_isrc_registry()
    cached_data = None if refresh else get_cached_album(release_id)

    if cached_data and not recheck_unresolved:
        return cached_data

    if not cached_data or refresh:
        album_data = fetch_musicbrainz_release_tracks(release_id) if source_type == "mb_release" else fetch_spotify_isrc_tracks(release_id)
        tracks = album_data.get("tracks", [])
        album_name = album_data["album"]
        album_artist_name = album_data["artist"]
        downloadable = []
        unresolved = []
    else:
        tracks = []
        album_name = cached_data["album"]
        album_artist_name = cached_data["artist"]
        downloadable = cached_data.get("downloadable_tracks", [])
        unresolved = cached_data.get("issue_tracks", [])

    # Main Processing Loop
    print(f"\nProcessing {len(tracks)} tracks for '{album_name}' by '{album_artist_name}'...\n" + "=" * 70)

    for track in tracks:
        num = track["track_number"]
        title = track["title"]
        dur = track["duration_sec"]
        isrc = track.get("isrc")
        mbid = track.get("mbid")

        # Determine Registry Indexing Key (Prefer MBID > ISRC)
        reg_key = mbid or isrc

        # Check Global Registry Cache
        if not refresh and reg_key and reg_key in registry and registry[reg_key].get("status") == "resolved":
            print(f"[{num:02d}] ⚡ Found Key {reg_key[:8]} in Global Registry ({title})")
            reg_item = dict(registry[reg_key]["data"])
            reg_item["track_number"] = num
            reg_item["album"] = album_name
            downloadable.append(reg_item)
            continue

        # Perform Resolution
        dl_item, issue_item = resolve_track(
            title=title,
            num=num,
            fallback_artist=album_artist_name,
            duration_sec=dur,
            mbid=mbid,
            isrc=isrc,
        )

        if dl_item:
            dl_item["album"] = album_name
            downloadable.append(dl_item)
            
            # Key DB registry by canonical MBID
            resolved_mbid = dl_item.get("mbid") or reg_key
            reg_data = dict(dl_item)
            reg_data.pop("album", None)
            registry[resolved_mbid] = {"status": "resolved", "data": reg_data}

        if issue_item:
            unresolved.append(issue_item)
            issue_mbid = issue_item.get("mbid") or reg_key
            if issue_mbid:
                registry[issue_mbid] = {"status": "unresolved", "data": issue_item}

    result = {
        "release_id": release_id,
        "album": album_name,
        "artist": album_artist_name,
        "downloadable_tracks": downloadable,
        "issue_tracks": unresolved,
    }
    save_isrc_registry(registry)
    save_cached_album(release_id, result)
    return result

def export_issues_file(album: str, artist: str, release_id: str, issue_tracks: list[dict], output_dir: str = None):
    if not output_dir:
        output_dir = DEFAULT_EDIT_LIST_DIR
    output_dir = os.path.expanduser(output_dir)
    os.makedirs(output_dir, exist_ok=True)

    issue_tracks_sorted = sorted(issue_tracks, key=lambda x: x["track_number"])

    base_name = f"edit_list_{release_id}"
    ext = ".txt"
    filepath = os.path.join(output_dir, f"{base_name}{ext}")
    
    file_obj = None
    counter = 1

    # Attempt to open for writing (clobbering existing content). 
    # If the file is locked by another process/user, fall back to adding a suffix (_1, _2, etc.)
    while file_obj is None:
        try:
            file_obj = open(filepath, "w", encoding="utf-8")
        except (PermissionError, OSError):
            filepath = os.path.join(output_dir, f"{base_name}_{counter}{ext}")
            counter += 1

    with file_obj as f:
        f.write("======================================================================\n")
        f.write(f" MUSICBRAINZ EDIT LIST: {artist} - {album}\n")
        f.write(f" Release ID: {release_id}\n")
        f.write(f" Total Unresolved Tracks: {len(issue_tracks_sorted)}\n")
        f.write("======================================================================\n\n")

        for item in issue_tracks_sorted:
            f.write(f"[{item['track_number']:02d}] {item['title']}\n")
            f.write(f"     ISRC/Key:  {item['isrc']}\n")
            f.write(f"     MB URL:    {item['mb_url']}\n")
            f.write(f"     Issue:     {item['reason']}\n")
            if item.get("yt_urls"):
                f.write(f"     Found URLs: {', '.join(item['yt_urls'])}\n")
            f.write(f"{'-' * 60}\n")

    print(f"\n📝 Exported edit list for MusicBrainz to: {filepath}")


def download_album_with_ytdlp(album: str, artist: str, tracks: list[dict], ytdlp_binary: str, force_download: bool = False):
    output_template = get_spotdl_output_template()

    print("\n" + "=" * 70)
    print(f" STARTING YT-DLP ALBUM DOWNLOAD (Using: {ytdlp_binary}) ")
    print("=" * 70)

    for item in tracks:
        url = item["yt_url"]
        num = item["track_number"]
        title = item["title"]
        track_artist = item.get("artist", artist)  # Prefer song artist over album artist

        target_file_path = build_output_path(
            output_template,
            album=album,
            artist=track_artist,
            title=title,
            track_num=num,
            ext="mp3",
        )

        target_dir = os.path.dirname(target_file_path)
        if target_dir:
            os.makedirs(target_dir, exist_ok=True)

        if os.path.exists(target_file_path) and not force_download:
            print(f"\n⏭️ Skipping [{num:02d}] {title} by {track_artist} (File already exists)")
            print(f"   Location: {target_file_path}")
            continue

        cmd = [
            ytdlp_binary,
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", "0",
            "--embed-thumbnail",
            "--add-metadata",
            "--parse-metadata", f"title:{title}",
            "--parse-metadata", f"artist:{track_artist}",
            "--parse-metadata", f"album:{album}",
            "-o", target_file_path,
            url,
        ]

        print(f"\n📥 Downloading [{num:02d}] {title} by {track_artist}")
        print(f"   Destination: {target_file_path}")

        try:
            subprocess.run(cmd, check=True)
            print("   Done!")
        except Exception as e:
            print(f"   ❌ Download failed for {title}: {e}")


def _print_summary(list_1, list_2):
    print("\n" + "=" * 70)
    print(" SUMMARY REPORT ")
    print("=" * 70)

    print(f"\n1️⃣ READY FOR YT-DLP DOWNLOAD ({len(list_1)} tracks):")
    print("-" * 50)
    for item in list_1:
        track_artist = item.get("artist", "Unknown Artist")
        print(f"  [{item['track_number']:02d}] {item['title']} - {track_artist} (ISRC: {item['isrc']})")
        print(f"       URL:  {item['yt_url']}")

    print(f"\n2️⃣ YT LINK ISSUES ({len(list_2)} tracks):")
    print("-" * 50)
    for item in list_2:
        print(f"  [{item['track_number']:02d}] {item['title']} (ISRC: {item['isrc']})")
        print(f"       MB URL: {item['mb_url']}")
        print(f"       Issue:  {item['reason']}")
        if item["yt_urls"]:
            print(f"       URLs:   {', '.join(item['yt_urls'])}")


def main():
    load_env_file()
    config = load_config()

    parser = argparse.ArgumentParser(
        description="MusicBrainz/Spotify ISRC to YouTube Music Importer & Downloader",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "url",
        metavar="RELEASE_URL_OR_ID",
        help="Spotify Album URL/ID OR MusicBrainz Release URL/MBID",
    )
    parser.add_argument(
        "-c", "--config",
        metavar="PATH",
        default=DEFAULT_CONFIG_FILE,
        help=f"Path to configuration JSON file (default: {DEFAULT_CONFIG_FILE})",
    )
    parser.add_argument(
        "--db-path",
        metavar="PATH",
        help="Path to SQLite database file (overrides config file and default)",
    )
    parser.add_argument(
        "--edit-list-dir",
        metavar="PATH",
        help="Directory to save edit list files (overrides config file and default)",
    )
    parser.add_argument(
        "-d", "--download",
        action="store_true",
        help="Trigger yt-dlp to download all matched YouTube Music tracks",
    )
    parser.add_argument(
        "-n", "--no-export",
        action="store_false",
        dest="export_issues",
        default=True,
        help="Disable automatic export of unresolved tracks/issues to text file",
    )
    parser.add_argument(
        "-r", "--refresh",
        action="store_true",
        help="Bypass local cache completely and re-query ISRCHunt and MusicBrainz for all tracks",
    )
    parser.add_argument(
        "-f", "--force",
        action="store_true",
        help="Force re-downloading files with yt-dlp even if they already exist on disk",
    )
    parser.add_argument(
        "--yt-dlp-path",
        metavar="PATH",
        help="Explicit path to the yt-dlp binary (overrides PATH, config file, and .env)",
    )
    parser.add_argument(
        "--edit-lists-dir",
        metavar="DIR",
        default=DEFAULT_EDIT_LISTS_DIR,
        help=f"Directory to save MusicBrainz edit list files (default: {DEFAULT_EDIT_LISTS_DIR})",
    )

    if config:
        parser.set_defaults(**config)

    args = parser.parse_args()

    # Load configuration
    cfg = load_config(args.config)

    # CLI arguments override config file values
    db_path = args.db_path or cfg.get("db_path") or DEFAULT_DB_FILE
    set_db_file(db_path)

    edit_list_dir = args.edit_list_dir or cfg.get("edit_list_dir") or DEFAULT_EDIT_LIST_DIR
    yt_dlp_cfg = cfg.get("yt_dlp_path") if cfg.get("yt_dlp_path") else None

    try:
        source_type, release_id = parse_input_source(args.url)
    except ValueError as e:
        print(f"❌ Error: {e}")
        sys.exit(1)

    ytdlp_bin = resolve_ytdlp_path(args.yt_dlp_path, config_path=yt_dlp_cfg)

    album_results = process_album(
        release_id,
        source_type=source_type,
        refresh=args.refresh,
        recheck_unresolved=True,
    )

    _print_summary(album_results["downloadable_tracks"], album_results["issue_tracks"])

    if args.export_issues and album_results["issue_tracks"]:
        export_issues_file(
            album_results["album"],
            album_results["artist"],
            release_id,
            album_results["issue_tracks"],
            output_dir=args.edit_lists_dir,
        )

    if args.download and album_results["downloadable_tracks"]:
        download_album_with_ytdlp(
            album_results["album"],
            album_results["artist"],
            album_results["downloadable_tracks"],
            ytdlp_bin,
            force_download=args.force,
        )

if __name__ == "__main__":
    main()