import html
import re
import sys
import requests

ALBUM_ID = (sys.argv[1] if len(sys.argv) > 1 else "3m3FAl1OVyOAuH5zyTFZjW").split("/")[-1].split("?")[0]

# 1. Resolve album title and artist from Spotify's public embed page (no auth required)
embed_url = f"https://open.spotify.com/embed/album/{ALBUM_ID}"
embed_res = requests.get(embed_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
if not embed_res.ok:
    print(f"Spotify embed fetch failed ({embed_res.status_code}): {embed_res.text[:200]}")
    sys.exit(1)

match = re.search(r"<title>(.*?)</title>", embed_res.text)
if not match:
    print("Error: Could not parse <title> from Spotify embed page.")
    sys.exit(1)

raw_title = html.unescape(match.group(1)).replace(" | Spotify", "")
album_title, artist_name = raw_title, ""
for sep in (" - Album by ", " - Single by ", " - EP by "):
    if sep in raw_title:
        album_title, artist_name = raw_title.split(sep, 1)
        break

album_title = album_title.strip()
artist_name = artist_name.strip()
print(f"Resolved Spotify ID ({ALBUM_ID}) -> {artist_name} - {album_title}")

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
    mins, secs = divmod(int(t.get("duration") or 0), 60)
    print(f"{t.get('track_position', '?'):<3} | {t.get('isrc', 'N/A'):<14} | {mins}:{secs:02d}     | {t.get('title', '')}")
