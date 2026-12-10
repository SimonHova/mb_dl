import html
import re
import sys
import requests

ALBUM_ID = (sys.argv[1] if len(sys.argv) > 1 else "3m3FAl1OVyOAuH5zyTFZjW").split("/")[-1].split("?")[0]

# 1. Resolve album title and artist from Spotify's public oEmbed endpoint (no auth required)
oembed_url = f"https://open.spotify.com/oembed?url=https://open.spotify.com/album/{ALBUM_ID}"
oembed_res = requests.get(oembed_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
if not oembed_res.ok:
    print(f"Spotify oEmbed fetch failed ({oembed_res.status_code}): {oembed_res.text[:200]}")
    sys.exit(1)

oembed_data = oembed_res.json()
album_title = (oembed_data.get("title") or "").strip()
artist_name = (oembed_data.get("author_name") or "").strip()

# Fallback to main album page <title> if author_name is missing
if not artist_name:
    page_res = requests.get(f"https://open.spotify.com/album/{ALBUM_ID}", headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    if page_res.ok:
        m = re.search(r"<title[^>]*>(.*?)</title>", page_res.text, re.DOTALL)
        if m:
            raw_title = html.unescape(m.group(1)).replace(" | Spotify", "")
            for sep in (" - Album by ", " - Single by ", " - EP by "):
                if sep in raw_title:
                    album_title, artist_name = raw_title.split(sep, 1)
                    album_title = album_title.strip()
                    artist_name = artist_name.strip()
                    break

if not album_title:
    print(f"Error: Could not resolve album title from oEmbed: {oembed_data}")
    sys.exit(1)

album_title = re.sub(r"^Listen to\s+", "", album_title, flags=re.IGNORECASE).strip()

print(f"Resolved Spotify ID ({ALBUM_ID}) -> {artist_name or 'Unknown Artist'} - {album_title}")

# 2. Search Deezer's unauthenticated API
query = f'artist:"{artist_name}" album:"{album_title}"' if artist_name else f'album:"{album_title}"'
search = requests.get("https://api.deezer.com/search/album", params={"q": query}, timeout=15).json()
if not search.get("data"):
    search = requests.get(
        "https://api.deezer.com/search/album",
        params={"q": f"{artist_name} {album_title}".strip()},
        timeout=15,
    ).json()

if not search.get("data"):
    print(f"No matching album found on Deezer for '{artist_name} - {album_title}'")
    sys.exit(1)

deezer_album_id = search["data"][0]["id"]
deezer_album = requests.get(f"https://api.deezer.com/album/{deezer_album_id}", timeout=15).json()

print(f"Deezer Album ID: {deezer_album_id}\n")
print(f"{'#':<3} | {'ISRC':<14} | {'Duration':<8} | Title")
print("-" * 65)
for t in deezer_album.get("tracks", {}).get("data", []):
    track_detail = requests.get(f"https://api.deezer.com/track/{t['id']}", timeout=15).json()
    mins, secs = divmod(int(track_detail.get("duration") or t.get("duration") or 0), 60)
    pos = track_detail.get("track_position", "?")
    isrc = track_detail.get("isrc", "N/A")
    print(f"{pos:<3} | {isrc:<14} | {mins}:{secs:02d}     | {track_detail.get('title', t.get('title', ''))}")
