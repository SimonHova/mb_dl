import os
import sys
import requests

ALBUM_ID = sys.argv[1] if len(sys.argv) > 1 else "3m3FAl1OVyOAuH5zyTFZjW"

client_id = os.environ.get("SPOTIFY_CLIENT_ID") or input("Spotify Client ID: ").strip()
client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET") or input("Spotify Client Secret: ").strip()

if not client_id or not client_secret:
    print("Error: Client ID and Client Secret are required.")
    sys.exit(1)

# 1. Get token (Client Credentials Flow - no user login required)
auth_res = requests.post(
    "https://accounts.spotify.com/api/token",
    data={"grant_type": "client_credentials"},
    auth=(client_id, client_secret),
    timeout=15,
)
if not auth_res.ok:
    print(f"Auth failed ({auth_res.status_code}): {auth_res.text}")
    sys.exit(1)

token = auth_res.json().get("access_token")
headers = {"Authorization": f"Bearer {token}"}

# 2. Fetch album
album_res = requests.get(
    f"https://api.spotify.com/v1/albums/{ALBUM_ID}",
    headers=headers,
    timeout=15,
)
if not album_res.ok:
    print(f"Album fetch failed ({album_res.status_code}): {album_res.text}")
    sys.exit(1)

album = album_res.json()
print(f"Album: {album.get('name')} | Artist: {', '.join(a['name'] for a in album.get('artists', []))}")
track_ids = [t["id"] for t in album.get("tracks", {}).get("items", []) if t.get("id")]

# 3. Batch-fetch full track objects (up to 50 per request) to get external_ids.isrc
for i in range(0, len(track_ids), 50):
    batch = ",".join(track_ids[i : i + 50])
    tracks_res = requests.get(
        f"https://api.spotify.com/v1/tracks?ids={batch}",
        headers=headers,
        timeout=15,
    )
    if not tracks_res.ok:
        print(f"Tracks fetch failed ({tracks_res.status_code}): {tracks_res.text}")
        sys.exit(1)

    for t in tracks_res.json().get("tracks", []):
        isrc = t.get("external_ids", {}).get("isrc")
        print(f"{t.get('track_number'):>2}. {t.get('name')} | {t.get('duration_ms')} ms | ISRC: {isrc}")
