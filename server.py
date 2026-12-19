import http.server
import socketserver
import urllib.parse
import urllib.request
import json
import os
import sys
import subprocess
import traceback
import re
import base64
import warnings
import threading
import time
import unicodedata

warnings.filterwarnings("ignore", message=".*TripleDES.*")

PORT = int(os.environ.get("PORT", 8000))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SONGS_DIR = os.path.join(BASE_DIR, "canciones")
COVERS_DIR = os.path.join(BASE_DIR, "logos")
CATALOG_FILE = os.path.join(BASE_DIR, "user_playlist_catalog.json")
WISHLIST_FILE = os.path.join(BASE_DIR, "wishlist.json")
METADATA_FILE = os.path.join(BASE_DIR, "songs_metadata.json")

FILE_LOCK = threading.Lock()
WISHLIST_WORKER_LOCK = threading.Lock()
WORKER_EVENT = threading.Event()
STREAM_CACHE = {}
STREAM_CACHE_TTL = 40 * 60  # 40 minutes
HEALER_STATUS = {
    "state": "idle",
    "checked": 0,
    "valid": 0,
    "healed": 0,
    "last_run": None
}

os.makedirs(SONGS_DIR, exist_ok=True)
os.makedirs(COVERS_DIR, exist_ok=True)

def strip_accents(text):
    if not text:
        return ""
    return "".join(c for c in unicodedata.normalize("NFD", str(text)) if unicodedata.category(c) != "Mn")

STOPWORDS = {"the", "los", "las", "el", "la", "y", "and", "feat", "ft", "with", "de", "del"}
REJECT_KEYWORDS = [
    "karaoke", "instrumental", "originally", "tribute", "8-bit", "lullaby",
    "ringtone", "nightcore", "slowed", "reverb", "sped up", "speed up",
    "mashup", "cover", "parody", "1 hour", "10 hour", "loop", "8d audio", "8d"
]
CONDITIONAL_REJECT_KEYWORDS = ["live", "en vivo", "acoustic", "acustico", "remix", "mix"]

NOISE_SUFFIX_RE = re.compile(
    r'[\(\[\{]\s*(?:'
    r'official\s+(?:music\s+)?video|official\s+audio|official\s+lyric(?:s)?\s+video|'
    r'audio\s+oficial|video\s+oficial|video\s+de\s+la\s+letra|letra\s+oficial|'
    r'lyric(?:s)?\s+video|lyrics|letra|visualizer|visualiser|audio|video|'
    r'hd|4k|hq|mv|remaster(?:ed)?|explicit|clean|album\s+version|radio\s+edit|'
    r'(?:feat\.?|ft\.?|with)\s+[^)\]}]+'
    r')\s*[\)\]\}]',
    flags=re.IGNORECASE
)
TRAILING_NOISE_RE = re.compile(
    r'\s*[-–|]\s*(?:official\s+(?:music\s+)?video|official\s+audio|audio\s+oficial|video\s+oficial|lyrics?|letra|visualizer|hd|4k|hq)\s*$',
    flags=re.IGNORECASE
)

def strip_noise_suffixes(text):
    if not text:
        return ""
    cleaned = NOISE_SUFFIX_RE.sub("", str(text))
    cleaned = TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip(" -–|_")
    return cleaned

def tokenize_clean(text):
    low = strip_accents(strip_noise_suffixes(text).lower())
    return [t for t in re.findall(r'[a-z0-9]+', low) if t and t not in STOPWORDS]

def parse_duration_seconds(val):
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val) if val > 0 else 0.0
    s = str(val).strip()
    if ':' in s:
        parts = s.split(':')
        try:
            if len(parts) == 2:
                return int(parts[0]) * 60 + float(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        except ValueError:
            return 0.0
    try:
        v = float(s)
        return v if v > 0 else 0.0
    except ValueError:
        return 0.0

def score_candidate(req_title, req_artist, req_duration_s, cand_title, cand_artist="", cand_channel="", cand_duration_s=0.0):
    """
    Unified strict candidate scorer.
    Returns (score, artist_matched, reason).
    Acceptance rule: artist_matched == True and score >= 50.
    """
    raw_cand_title_low = strip_accents((cand_title or "").lower())
    raw_cand_artist_low = strip_accents((cand_artist or "").lower())
    raw_channel_low = strip_accents((cand_channel or "").lower())
    req_title_low = strip_accents(clean_track_title(req_title or "").lower())
    req_artist_raw = strip_accents((req_artist or "").lower())

    # Combined raw metadata string for hard-reject keyword checks
    raw_haystack = f"{raw_cand_title_low} {raw_cand_artist_low}"

    for bad in REJECT_KEYWORDS:
        if bad in raw_haystack and bad not in req_title_low:
            return -999, False, f"reject:{bad}"

    for cbad in CONDITIONAL_REJECT_KEYWORDS:
        if re.search(rf'\b{re.escape(cbad)}\b', raw_haystack) and not re.search(rf'\b{re.escape(cbad)}\b', req_title_low):
            return -999, False, f"reject:{cbad}"

    # Duration gate (hard reject previews/loops/extreme mismatches; soft-penalize moderate diffs)
    cand_dur = float(cand_duration_s or 0.0)
    req_dur = float(req_duration_s or 0.0)
    if cand_dur > 0 and (cand_dur < 90.0 or cand_dur > 720.0):
        return -999, False, f"duration_out_of_range:{cand_dur:.0f}s"
    if req_dur > 0 and cand_dur > 0:
        diff = abs(cand_dur - req_dur)
        if diff > 60.0:
            return -999, False, f"duration_mismatch:{diff:.0f}s"

    # Strip noise suffixes before title comparison
    norm_req_title = re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9\s]', ' ', strip_accents(strip_noise_suffixes(req_title_low)))).strip()
    norm_cand_title = re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9\s]', ' ', strip_accents(strip_noise_suffixes(cand_title or "").lower()))).strip()

    pts = 0
    # Title score
    req_t_tokens = set(tokenize_clean(req_title))
    cand_t_tokens = set(tokenize_clean(cand_title))
    if norm_req_title and norm_cand_title == norm_req_title:
        pts += 35
    elif norm_req_title and norm_req_title in norm_cand_title:
        pts += 26
    elif req_t_tokens and req_t_tokens.issubset(cand_t_tokens):
        pts += 24
    elif req_t_tokens and cand_t_tokens:
        overlap = len(req_t_tokens & cand_t_tokens) / len(req_t_tokens)
        if overlap >= 0.7:
            pts += 16
        elif overlap < 0.5:
            pts -= 25

    # Artist matching (strict)
    primary_artist = re.split(r'[&,;/]|feat\.?|ft\.?', req_artist_raw)[0].strip()
    primary_tokens = set(tokenize_clean(primary_artist))
    artist_haystack = f"{raw_cand_artist_low} {raw_channel_low} {raw_cand_title_low}"
    artist_tokens = set(tokenize_clean(f"{cand_artist} {cand_channel} {cand_title}"))

    artist_matched = False
    if primary_artist and primary_artist in artist_haystack:
        artist_matched = True
        pts += 35
    elif primary_tokens and primary_tokens.issubset(artist_tokens):
        artist_matched = True
        pts += 30
    elif primary_tokens and len(primary_tokens & artist_tokens) / len(primary_tokens) >= 0.7:
        artist_matched = True
        pts += 22
    else:
        pts -= 30

    # Duration proximity bonus / moderate penalty
    if req_dur > 0 and cand_dur > 0:
        diff = abs(cand_dur - req_dur)
        if diff <= 5.0:
            pts += 20
        elif diff <= 12.0:
            pts += 10
        elif diff > 25.0:
            pts -= 15

    # Official source bonuses (checked against raw metadata before suffix strip)
    if re.search(r'-\s*topic$', raw_channel_low.strip()):
        pts += 30
    if 'official audio' in raw_cand_title_low or 'audio oficial' in raw_cand_title_low:
        pts += 18
    elif 'official video' in raw_cand_title_low or 'video oficial' in raw_cand_title_low:
        pts += 8

    return pts, artist_matched, "ok"

def clean_track_title(title):
    if not title:
        return ""
    return strip_noise_suffixes(title)

def sanitize_filename(name):
    clean = re.sub(r'[^\w\s\-áéíóúÁÉÍÓÚñÑ]', '', name).strip()
    return re.sub(r'\s+', '_', clean)

def get_audio_duration(file_path):
    """Retrieve audio duration in seconds using ffprobe or ffmpeg fallback."""
    if not file_path or not os.path.exists(file_path):
        return 0.0
    try:
        cmd = [
            'ffprobe', '-v', 'error',
            '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            file_path
        ]
        out = subprocess.check_output(cmd, text=True, errors='ignore').strip()
        dur = float(out)
        if dur > 0:
            return dur
    except Exception:
        pass

    try:
        cmd = ['ffmpeg', '-i', file_path]
        res = subprocess.run(cmd, capture_output=True, text=True, errors='ignore')
        m = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', res.stderr)
        if m:
            h, mins, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return h * 3600 + mins * 60 + s
    except Exception:
        pass

    return 0.0

def is_valid_full_song(file_path):
    """Strict verification gate: size > 1.5 MB and duration > 120 seconds."""
    if not file_path or not os.path.exists(file_path):
        return False
    try:
        sz = os.path.getsize(file_path)
        if sz <= 1500000:
            return False
    except OSError:
        return False
    dur = get_audio_duration(file_path)
    if dur <= 120.0:
        return False
    return True

def decrypt_saavn_url(enc_b64):
    """Decrypt JioSaavn TripleDES-ECB media URLs and strip PKCS padding."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, modes
        try:
            from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
        except ImportError:
            from cryptography.hazmat.primitives.ciphers.algorithms import TripleDES
        from cryptography.hazmat.backends import default_backend

        key = b'38346591'
        enc = base64.b64decode(enc_b64)
        cipher = Cipher(TripleDES(key * 3), modes.ECB(), backend=default_backend())
        dec = cipher.decryptor().update(enc)
        pad_len = dec[-1]
        if 1 <= pad_len <= 8:
            dec = dec[:-pad_len]
        url_str = dec.decode('utf-8', errors='ignore').strip()
        cleaned_url = re.sub(r'[\x00-\x1f]', '', url_str)
        if cleaned_url.startswith('http'):
            return cleaned_url
        return None
    except Exception as e:
        print(f"Error descifrando Saavn URL: {e}")
        return None

def make_stream_cache_key(title, artist):
    t = " ".join(tokenize_clean(title or ""))
    a = " ".join(tokenize_clean(re.split(r'[&,;/]|feat\.?|ft\.?', artist or "")[0]))
    return f"{t}|{a}"

def find_existing_local_song(title, artist):
    if not title or title == 'cancion' or not artist or artist == 'artista':
        return None
    safe_title = sanitize_filename(title)
    safe_artist = sanitize_filename(artist)
    target_m4a = os.path.join(SONGS_DIR, f"{safe_title}_{safe_artist}.m4a")
    if os.path.exists(target_m4a) and is_valid_full_song(target_m4a):
        return target_m4a

    req_t_tokens = set(tokenize_clean(title))
    req_a_tokens = set(tokenize_clean(re.split(r'[&,;/]|feat\.?|ft\.?', artist)[0]))
    if not req_t_tokens or not req_a_tokens:
        return None
    for f in os.listdir(SONGS_DIR):
        if f.endswith('.m4a') or f.endswith('.mp3'):
            cand = os.path.join(SONGS_DIR, f)
            f_tokens = set(tokenize_clean(f.rsplit('.', 1)[0].replace('_', ' ')))
            if req_t_tokens.issubset(f_tokens) and req_a_tokens.issubset(f_tokens):
                if is_valid_full_song(cand):
                    return cand
    return None

def resolve_saavn_stream_url(title, artist, duration_s=0.0):
    """Returns (stream_url, art_url, content_type, headers) or (None, None, None, None) without downloading."""
    if not title or title == 'cancion' or not artist or artist == 'artista':
        return None, None, None, None
    c_title = clean_track_title(title)
    primary_artist = re.split(r'[&,;/]|feat\.?|ft\.?', artist)[0].strip()
    candidates = []
    for rc in [f"{c_title} {primary_artist}".strip(), f"{title} {artist}".strip(), strip_accents(f"{c_title} {primary_artist}").strip()]:
        if rc and rc not in candidates:
            candidates.append(rc)

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'X-Forwarded-For': '49.36.128.1',
        'CF-IPCountry': 'IN'
    }

    for term in candidates[:2]:
        api_url = f"https://www.jiosaavn.com/api.php?__call=search.getResults&q={urllib.parse.quote(term)}&_format=json&_marker=0&api_version=4&ctx=web6dot0&p=1&n=8"
        try:
            req = urllib.request.Request(api_url, headers=headers)
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', errors='ignore'))
                results = data.get('results', [])
                scored = []
                for item in results:
                    more_info = item.get('more_info') or {}
                    artist_map = more_info.get('artistMap') or {}
                    prim_names = " ".join((a.get('name') or '') for a in artist_map.get('primary_artists', []))
                    cand_artist = " ".join([item.get('subtitle') or '', prim_names, more_info.get('singers') or '']).strip()
                    cand_dur = parse_duration_seconds(more_info.get('duration'))
                    pts, artist_ok, _ = score_candidate(title, artist, duration_s, item.get('title') or '', cand_artist, '', cand_dur)
                    if artist_ok and pts >= 50:
                        scored.append((pts, item))
                scored.sort(key=lambda x: x[0], reverse=True)
                for pts, item in scored:
                    enc = item.get('more_info', {}).get('encrypted_media_url')
                    if not enc:
                        continue
                    dec = decrypt_saavn_url(enc)
                    if not dec:
                        continue
                    stream_url = dec.replace('_96.mp4', '_160.mp4')
                    art_url = (item.get('image') or '').replace('150x150', '500x500')
                    print(f"--> [Stream Tier 1] JioSaavn hit (score={pts}): {item.get('title')} - {item.get('subtitle')}")
                    return stream_url, art_url, 'audio/mp4', headers
        except Exception as e:
            print(f"--> [Stream Tier 1] Error '{term}': {e}")
    return None, None, None, None

def resolve_ytdlp_direct_url(winner_url, extra_args=None, cookies_path=""):
    """Resolves a direct playable audio URL from yt-dlp without downloading the file."""
    cmd = ["yt-dlp", "--no-warnings", "--no-playlist", "-f", "bestaudio[ext=m4a]/bestaudio[acodec*=aac]/bestaudio", "-g"]
    if extra_args:
        cmd += list(extra_args)
    if cookies_path and os.path.exists(cookies_path):
        cmd += ["--cookies", cookies_path]
    cmd.append(winner_url)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore', timeout=15)
        for line in (res.stdout or "").splitlines():
            u = line.strip()
            if u.startswith("http"):
                return u
    except Exception as e:
        print(f"--> [Stream yt-dlp -g] Error: {e}")
    return None

def resolve_stream_info(title, artist, duration_s=0.0):
    """
    Fast streaming-first resolver. Returns dict with either:
      - {"type": "local", "file_path": ..., "filename": ...}
      - {"type": "remote", "url": ..., "content_type": ..., "headers": ..., "source": ...}
    Or None if no verified match passes score_candidate (>= 50 + artist match).
    """
    local = find_existing_local_song(title, artist)
    if local:
        return {"type": "local", "file_path": local, "filename": os.path.basename(local), "source": "local"}

    key = make_stream_cache_key(title, artist)
    now = time.time()
    with FILE_LOCK:
        cached = STREAM_CACHE.get(key)
        if cached and cached.get("expires_at", 0) > now:
            return cached

    # Fast Path 1: JioSaavn direct CDN URL (no full download)
    s_url, _, s_ctype, s_headers = resolve_saavn_stream_url(title, artist, duration_s)
    if s_url:
        entry = {
            "type": "remote",
            "url": s_url,
            "content_type": s_ctype or "audio/mp4",
            "headers": s_headers or {"User-Agent": "Mozilla/5.0"},
            "source": "jiosaavn_stream",
            "expires_at": now + STREAM_CACHE_TTL
        }
        with FILE_LOCK:
            STREAM_CACHE[key] = entry
        return entry

    # Fast Path 2: YouTube ytsearch5 (--flat-playlist = ~2.4s) -> direct stream URL (-g)
    cookies_path = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    if not cookies_path:
        default_cookies = os.path.join(BASE_DIR, "cookies.txt")
        if os.path.exists(default_cookies):
            cookies_path = default_cookies
    active_cookies = cookies_path if (cookies_path and os.path.exists(cookies_path)) else ""

    yt_query = f"{clean_track_title(title)} {artist} official audio".strip()
    yt_profiles = [
        ["--js-runtimes", "node,deno"],
        ["--js-runtimes", "node,deno", "--extractor-args", "youtube:player_client=visionos,android,tv_embedded"]
    ]
    winner = search_and_pick_best_ytdlp(
        f"ytsearch5:{yt_query}", title, artist, duration_s,
        extra_args=None, cookies_path=active_cookies
    )
    if winner:
        for profile in yt_profiles:
            direct = resolve_ytdlp_direct_url(winner, extra_args=profile, cookies_path=active_cookies)
            if direct:
                ctype = "audio/webm" if "mime=audio%2Fwebm" in direct or "audio/webm" in direct else "audio/mp4"
                entry = {
                    "type": "remote",
                    "url": direct,
                    "content_type": ctype,
                    "headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                    "source": "youtube_stream",
                    "expires_at": now + STREAM_CACHE_TTL
                }
                with FILE_LOCK:
                    STREAM_CACHE[key] = entry
                return entry

    # Fast Path 3: SoundCloud scsearch5 (--flat-playlist = ~4s) -> direct stream URL (-g)
    sc_query = f"{clean_track_title(title)} {artist}".strip()
    sc_winner = search_and_pick_best_ytdlp(
        f"scsearch5:{sc_query}", title, artist, duration_s
    )
    if sc_winner:
        sc_direct = resolve_ytdlp_direct_url(sc_winner)
        if sc_direct:
            ctype = "audio/mpeg" if ".mp3" in sc_direct else "audio/mp4"
            entry = {
                "type": "remote",
                "url": sc_direct,
                "content_type": ctype,
                "headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                "source": "soundcloud_stream",
                "expires_at": now + STREAM_CACHE_TTL
            }
            with FILE_LOCK:
                STREAM_CACHE[key] = entry
            return entry

    return None


def resolve_via_cloud_cdn(query, title, artist, target_m4a, duration_s=0.0):
    """
    Autonomous cloud-resilient resolver using direct CDN media streams.
    Strictly scores candidates by title + artist + duration (min 50 + artist match).
    Never searches by bare title without artist.
    """
    if not title or title == 'cancion' or not artist or artist == 'artista':
        return None, None

    c_title = clean_track_title(title)
    primary_artist = re.split(r'[&,;/]|feat\.?|ft\.?', artist)[0].strip()
    raw_candidates = [
        f"{c_title} {primary_artist}".strip(),
        f"{title} {artist}".strip(),
        strip_accents(f"{c_title} {primary_artist}").strip()
    ]
    candidates = []
    for rc in raw_candidates:
        if rc and rc not in candidates:
            candidates.append(rc)

    print(f"--> [Tier 1: Cloud CDN Resolver] Buscando pistas exactas para: {candidates}")
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'X-Forwarded-For': '49.36.128.1',
        'CF-IPCountry': 'IN'
    }

    for term in candidates[:3]:
        api_url = f"https://www.jiosaavn.com/api.php?__call=search.getResults&q={urllib.parse.quote(term)}&_format=json&_marker=0&api_version=4&ctx=web6dot0&p=1&n=8"
        try:
            req = urllib.request.Request(api_url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode('utf-8', errors='ignore'))
                results = data.get('results', [])
                if not results:
                    continue

                scored = []
                for item in results:
                    more_info = item.get('more_info') or {}
                    artist_map = more_info.get('artistMap') or {}
                    prim_names = " ".join((a.get('name') or '') for a in artist_map.get('primary_artists', []))
                    cand_artist = " ".join([
                        item.get('subtitle') or '',
                        prim_names,
                        more_info.get('singers') or ''
                    ]).strip()
                    cand_dur = parse_duration_seconds(more_info.get('duration'))
                    pts, artist_ok, _ = score_candidate(
                        title, artist, duration_s,
                        item.get('title') or '',
                        cand_artist,
                        '',
                        cand_dur
                    )
                    if artist_ok and pts >= 50:
                        scored.append((pts, item))

                if not scored:
                    continue
                scored.sort(key=lambda x: x[0], reverse=True)

                for pts, item in scored:
                    enc = item.get('more_info', {}).get('encrypted_media_url')
                    if not enc:
                        continue
                    dec = decrypt_saavn_url(enc)
                    if not dec:
                        continue

                    bitrate_variants = [
                        dec.replace('_96.mp4', '_320.mp4').replace('_160.mp4', '_320.mp4'),
                        dec.replace('_96.mp4', '_160.mp4'),
                        dec
                    ]

                    for stream_url in bitrate_variants:
                        temp_file = target_m4a + ".tmp"
                        try:
                            dl_req = urllib.request.Request(stream_url, headers=headers)
                            with urllib.request.urlopen(dl_req, timeout=20) as s_resp, open(temp_file, 'wb') as tf:
                                while True:
                                    chunk = s_resp.read(65536)
                                    if not chunk:
                                        break
                                    tf.write(chunk)

                            if is_valid_full_song(temp_file):
                                if os.path.exists(target_m4a):
                                    try: os.remove(target_m4a)
                                    except: pass
                                os.rename(temp_file, target_m4a)
                                art_url = item.get('image', '')
                                if art_url:
                                    art_url = art_url.replace('150x150', '500x500')
                                print(f"--> [Tier 1] Match exacto (score={pts}): {item.get('title')} - {item.get('subtitle')}")
                                return target_m4a, art_url
                            else:
                                if os.path.exists(temp_file):
                                    try: os.remove(temp_file)
                                    except: pass
                        except Exception:
                            if os.path.exists(temp_file):
                                try: os.remove(temp_file)
                                except: pass
        except Exception as e:
            print(f"--> [Tier 1] Error en búsqueda '{term}': {e}")
            continue

    return None, None


def search_and_pick_best_ytdlp(search_spec, title, artist, duration_s, extra_args=None, cookies_path=""):
    """
    Runs yt-dlp --dump-json to inspect multiple candidates (e.g. ytsearch5:/scsearch5:),
    scores each with score_candidate(), and returns the best candidate URL if score >= 50
    and artist matches. Otherwise returns None.
    """
    cmd = ["yt-dlp", "--no-warnings", "--flat-playlist", "--dump-json", "--skip-download", "--no-playlist"]
    if extra_args:
        cmd += list(extra_args)
    if cookies_path and os.path.exists(cookies_path):
        cmd += ["--cookies", cookies_path]
    cmd.append(search_spec)

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore', timeout=12)
    except Exception as e:
        print(f"--> [yt-dlp search] Error: {e}")
        return None

    best = None
    for line in (res.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            info = json.loads(line)
        except Exception:
            continue
        cand_title = info.get("title") or ""
        cand_artist = info.get("artist") or info.get("creator") or info.get("uploader") or ""
        cand_channel = info.get("channel") or info.get("uploader") or ""
        cand_dur = parse_duration_seconds(info.get("duration"))
        cand_url = info.get("webpage_url") or info.get("url")
        if not cand_url and info.get("id") and "ytsearch" in search_spec:
            cand_url = f"https://www.youtube.com/watch?v={info['id']}"
        if not cand_url:
            continue

        pts, artist_ok, reason = score_candidate(
            title, artist, duration_s,
            cand_title, cand_artist, cand_channel, cand_dur
        )
        print(f"    [cand] score={pts:4d} artist={artist_ok} dur={cand_dur:.0f}s reason={reason} | {cand_title} ({cand_channel})")
        if artist_ok and pts >= 50:
            if best is None or pts > best[0]:
                best = (pts, cand_url, cand_title)

    if best:
        print(f"--> [yt-dlp winner] score={best[0]} | {best[2]} -> {best[1]}")
        return best[1]
    return None


def download_or_resolve_song(title="", artist="", query="", cover_url="", preview_url="", target_filename=None, duration_s=0.0):
    """
    Core autonomous resolution engine: resolves a verified full-length (>1.5 MB, >120s) .m4a track,
    downloads official cover artwork, and persists metadata in songs_metadata.json.
    """
    title = (title or "").strip()
    artist = (artist or "").strip()
    query = (query or "").strip()
    cover_url = (cover_url or "").strip()
    expected_dur = parse_duration_seconds(duration_s)

    if not query and title:
        query = f"{title} {artist}".strip()
    elif query and (not title or title == 'cancion'):
        if ' - ' in query:
            parts = query.split(' - ', 1)
            artist = parts[0].strip()
            title = parts[1].strip()
        else:
            words = query.split()
            if len(words) >= 2:
                title = " ".join(words[:-1])
                artist = words[-1]
            else:
                title = query
                artist = "Cinnamoroll Music"

    if not title:
        title = "cancion"
    if not artist:
        artist = "artista"

    safe_title = sanitize_filename(title)
    safe_artist = sanitize_filename(artist)
    if target_filename:
        base_name = target_filename.rsplit('.', 1)[0]
        target_m4a = os.path.join(SONGS_DIR, target_filename)
    else:
        base_name = f"{safe_title}_{safe_artist}"
        target_m4a = os.path.join(SONGS_DIR, f"{base_name}.m4a")

    # Step 1: Check existing valid files (strict token matching to prevent false positives)
    found_existing = None
    if os.path.exists(target_m4a):
        if is_valid_full_song(target_m4a):
            found_existing = target_m4a
        else:
            try: os.remove(target_m4a)
            except Exception: pass

    if not found_existing and not target_filename:
        req_t_tokens = set(tokenize_clean(title))
        req_a_tokens = set(tokenize_clean(re.split(r'[&,;/]|feat\.?|ft\.?', artist)[0]))
        for f in os.listdir(SONGS_DIR):
            if f.endswith('.m4a') or f.endswith('.mp3'):
                cand = os.path.join(SONGS_DIR, f)
                f_tokens = set(tokenize_clean(f.rsplit('.', 1)[0].replace('_', ' ')))
                if req_t_tokens and req_a_tokens and req_t_tokens.issubset(f_tokens) and req_a_tokens.issubset(f_tokens):
                    if is_valid_full_song(cand):
                        found_existing = cand
                        base_name = f.rsplit('.', 1)[0]
                        break
                    else:
                        try: os.remove(cand)
                        except Exception: pass

    resolved_art = None

    # Step 2: Strict multi-tier external resolution
    if not found_existing:
        print(f"--> [Tier 1: Cloud CDN] Resolviendo '{title}' - '{artist}' (dur={expected_dur:.0f}s)...")
        try:
            cdn_file, art_from_cdn = resolve_via_cloud_cdn(query, title, artist, target_m4a, duration_s=expected_dur)
            if cdn_file and is_valid_full_song(cdn_file):
                found_existing = cdn_file
                resolved_art = art_from_cdn
                print(f"--> [Tier 1: Cloud CDN] ¡Éxito verificado!: {found_existing}")
        except Exception as e:
            print(f"--> [Tier 1: Cloud CDN] Error: {e}")

    def find_valid_downloaded_file(base):
        for ext in ['.m4a', '.mp3', '.opus', '.webm', '.ogg']:
            cand = os.path.join(SONGS_DIR, f"{base}{ext}")
            if is_valid_full_song(cand):
                return cand
            elif os.path.exists(cand):
                try: os.remove(cand)
                except: pass
        for f in os.listdir(SONGS_DIR):
            if f.startswith(base + "."):
                cand = os.path.join(SONGS_DIR, f)
                if is_valid_full_song(cand):
                    return cand
                elif os.path.exists(cand):
                    try: os.remove(cand)
                    except: pass
        return None

    out_template = os.path.join(SONGS_DIR, f"{base_name}.%(ext)s")
    cookies_path = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    if not cookies_path:
        default_cookies = os.path.join(BASE_DIR, "cookies.txt")
        if os.path.exists(default_cookies):
            cookies_path = default_cookies
    has_cookies = bool(cookies_path and os.path.exists(cookies_path))
    active_cookies = cookies_path if has_cookies else ""

    # --- TIER 2 (Unified YouTube): search 5 candidates, score strictly, download only winner ---
    if not found_existing:
        yt_query = f"{clean_track_title(title)} {artist} official audio".strip()
        print(f"--> [Tier 2: YouTube] Evaluando ytsearch5 para '{yt_query}'...")
        yt_profiles = [
            ["--js-runtimes", "node,deno"],
            ["--js-runtimes", "node,deno", "--extractor-args", "youtube:player_client=visionos,android,tv_embedded"]
        ]
        winner_url = None
        for profile in yt_profiles:
            winner_url = search_and_pick_best_ytdlp(
                f"ytsearch5:{yt_query}", title, artist, expected_dur,
                extra_args=profile, cookies_path=active_cookies
            )
            if winner_url:
                break
        if winner_url:
            for profile in yt_profiles:
                cmd = ["yt-dlp", "--no-warnings"] + profile
                if active_cookies:
                    cmd += ["--cookies", active_cookies]
                cmd += [winner_url, "-x", "--audio-format", "m4a", "--audio-quality", "0", "-o", out_template]
                subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore')
                found_existing = find_valid_downloaded_file(base_name)
                if found_existing:
                    print(f"--> [Tier 2: YouTube] Descarga verificada: {found_existing}")
                    break

    # --- TIER 3: SoundCloud fallback (scsearch5 scored strictly, never blind first hit) ---
    if not found_existing:
        sc_query = f"{clean_track_title(title)} {artist}".strip()
        print(f"--> [Tier 3: SoundCloud] Evaluando scsearch5 para '{sc_query}'...")
        sc_winner = search_and_pick_best_ytdlp(
            f"scsearch5:{sc_query}", title, artist, expected_dur
        )
        if sc_winner:
            cmd3 = ["yt-dlp", "--no-warnings", sc_winner, "-x", "--audio-format", "m4a", "--audio-quality", "0", "-o", out_template]
            subprocess.run(cmd3, capture_output=True, text=True, encoding='utf-8', errors='ignore')
            found_existing = find_valid_downloaded_file(base_name)
            if found_existing:
                print(f"--> [Tier 3: SoundCloud] Descarga verificada: {found_existing}")

    # Step 3: Strict Full-Length Verification Gate & Library Persistence
    if found_existing and is_valid_full_song(found_existing):
        size_mb = round(os.path.getsize(found_existing) / (1024 * 1024), 2)
        duration_s = round(get_audio_duration(found_existing), 1)
        print(f"--> Archivo verificado y listo: {found_existing} ({size_mb} MB, {duration_s}s)")

        existing_meta = {}
        with FILE_LOCK:
            if os.path.exists(METADATA_FILE):
                try:
                    with open(METADATA_FILE, 'r', encoding='utf-8') as mf:
                        existing_meta = json.load(mf).get(os.path.basename(found_existing), {})
                except Exception:
                    existing_meta = {}

        local_cover_filename = None
        for cand_name in [f"{base_name}_portada.jpg", f"{base_name}.jpg", existing_meta.get("cover_file")]:
            if cand_name and cand_name != "Fix_You.jpg":
                cand_path = os.path.join(COVERS_DIR, cand_name)
                if os.path.exists(cand_path) and os.path.getsize(cand_path) > 100:
                    local_cover_filename = cand_name
                    break

        if not local_cover_filename and existing_meta.get("cover_url", "").startswith("logos/"):
            rel_name = existing_meta["cover_url"][len("logos/"):]
            if rel_name != "Fix_You.jpg" and os.path.exists(os.path.join(COVERS_DIR, rel_name)):
                local_cover_filename = rel_name

        artwork_to_fetch = None
        if not local_cover_filename:
            target_cover_filename = f"{base_name}_portada.jpg"
            local_cover_path = os.path.join(COVERS_DIR, target_cover_filename)
            for art_cand in [cover_url, resolved_art, existing_meta.get("fallback_url")]:
                if not art_cand or not art_cand.startswith('http'):
                    continue
                try:
                    req = urllib.request.Request(art_cand, headers={'User-Agent': 'Mozilla/5.0'})
                    with urllib.request.urlopen(req, timeout=10) as r, open(local_cover_path, 'wb') as cf:
                        cf.write(r.read())
                    if os.path.exists(local_cover_path) and os.path.getsize(local_cover_path) > 100:
                        local_cover_filename = target_cover_filename
                        artwork_to_fetch = art_cand
                        break
                except Exception:
                    if os.path.exists(local_cover_path):
                        try: os.remove(local_cover_path)
                        except: pass
        else:
            artwork_to_fetch = cover_url if (cover_url and cover_url.startswith('http')) else (resolved_art or existing_meta.get("fallback_url"))

        if local_cover_filename:
            cover_rel_url = f"logos/{local_cover_filename}"
        elif cover_url and cover_url.startswith('logos/'):
            cover_rel_url = cover_url
        else:
            cover_rel_url = artwork_to_fetch or "logos/Fix_You.jpg"

        with FILE_LOCK:
            try:
                m_data = {}
                if os.path.exists(METADATA_FILE):
                    with open(METADATA_FILE, 'r', encoding='utf-8') as mf:
                        m_data = json.load(mf)
                existing_meta = m_data.get(os.path.basename(found_existing), {})
                m_data[os.path.basename(found_existing)] = {
                    "title": title,
                    "artist": artist,
                    "album": existing_meta.get("album", "Descargado"),
                    "duration": f"{int(duration_s // 60)}:{int(duration_s % 60):02d}",
                    "cover_file": local_cover_filename if local_cover_filename else existing_meta.get("cover_file", "Fix_You.jpg"),
                    "cover_url": cover_rel_url,
                    "fallback_url": artwork_to_fetch or existing_meta.get("fallback_url") or cover_rel_url
                }
                with open(METADATA_FILE, 'w', encoding='utf-8') as mf:
                    json.dump(m_data, mf, ensure_ascii=False, indent=2)
            except Exception as meta_e:
                print(f"Error persistiendo metadata: {meta_e}")

        return {
            "status": "success",
            "file": os.path.basename(found_existing),
            "download_url": f"/api/audio/{urllib.parse.quote(os.path.basename(found_existing))}",
            "size_mb": size_mb,
            "duration_s": duration_s,
            "title": title,
            "artist": artist,
            "cover": cover_rel_url
        }
    else:
        if found_existing and os.path.exists(found_existing):
            try: os.remove(found_existing)
            except Exception: pass
        return {
            "status": "error",
            "code": "no_exact_match",
            "message": "No se encontró el audio exacto"
        }


def load_wishlist():
    with FILE_LOCK:
        if not os.path.exists(WISHLIST_FILE):
            return []
        try:
            with open(WISHLIST_FILE, 'r', encoding='utf-8') as wf:
                data = json.load(wf)
                return data if isinstance(data, list) else []
        except Exception:
            return []


def save_wishlist(items):
    with FILE_LOCK:
        try:
            with open(WISHLIST_FILE, 'w', encoding='utf-8') as wf:
                json.dump(items, wf, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"Error guardando wishlist: {e}")


def enqueue_wishlist_songs(raw_items, trigger_worker=True):
    """Normalize and atomically enqueue a list of song items into wishlist.json."""
    added = []
    with FILE_LOCK:
        items = []
        if os.path.exists(WISHLIST_FILE):
            try:
                with open(WISHLIST_FILE, 'r', encoding='utf-8') as wf:
                    data = json.load(wf)
                    if isinstance(data, list):
                        items = data
            except Exception:
                items = []

        for entry in raw_items:
            if isinstance(entry, str):
                q = entry.strip()
                if ' - ' in q:
                    artist, title = [p.strip() for p in q.split(' - ', 1)]
                else:
                    title, artist = q, "Artista"
                cover_url = ""
            elif isinstance(entry, dict):
                title = (entry.get('title') or '').strip()
                artist = (entry.get('artist') or '').strip()
                q = (entry.get('query') or f"{title} {artist}").strip()
                cover_url = (entry.get('cover_url') or entry.get('cover') or '').strip()
                if not title and q:
                    if ' - ' in q:
                        artist, title = [p.strip() for p in q.split(' - ', 1)]
                    else:
                        title = q
                        artist = artist or "Artista"
            else:
                continue

            if not title:
                continue

            item_id = sanitize_filename(f"{title}_{artist}").lower()
            existing = next((x for x in items if x.get("id") == item_id), None)
            if existing:
                existing_file = existing.get("file")
                existing_valid = bool(
                    existing.get("status") == "completed"
                    and existing_file
                    and is_valid_full_song(os.path.join(SONGS_DIR, existing_file))
                )
                if existing.get("status") == "error" or (existing.get("status") == "completed" and not existing_valid):
                    existing["status"] = "pending"
                added.append(existing)
                continue

            new_item = {
                "id": item_id,
                "title": title,
                "artist": artist,
                "query": q,
                "cover_url": cover_url,
                "status": "pending",
                "added_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            }
            items.append(new_item)
            added.append(new_item)

        try:
            with open(WISHLIST_FILE, 'w', encoding='utf-8') as wf:
                json.dump(items, wf, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"Error guardando wishlist: {e}")

    if trigger_worker:
        WORKER_EVENT.set()
    return added


def heal_catalog_once():
    """
    Autonomous startup catalog healer:
    Verifies every track in user_playlist_catalog.json has a dedicated, non-duplicate
    full-length (> 1.5 MB, > 120s) .m4a file in canciones/. Repairs any invalid or
    borrowed files automatically in the background.
    """
    HEALER_STATUS["state"] = "scanning"
    HEALER_STATUS["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if not os.path.exists(CATALOG_FILE):
        HEALER_STATUS["state"] = "completed"
        return

    try:
        with FILE_LOCK:
            with open(CATALOG_FILE, 'r', encoding='utf-8') as cf:
                catalog = json.load(cf)
    except Exception as e:
        print(f"--> [Auto-Healer] Error leyendo catálogo: {e}")
        HEALER_STATUS["state"] = "error"
        return

    seen_files = set()
    checked = 0
    valid = 0
    healed = 0
    catalog_modified = False

    for entry in catalog:
        checked += 1
        title = entry.get("title", "")
        artist = entry.get("artist", "")
        fname = entry.get("file", "")
        fpath = os.path.join(SONGS_DIR, fname) if fname else ""
        is_dup = bool(fname and fname in seen_files)

        if fname and not is_dup and is_valid_full_song(fpath):
            seen_files.add(fname)
            valid += 1
            continue

        # Track needs auto-healing
        print(f"--> [Auto-Healer] Reparando pista del catálogo: '{title}' - '{artist}' (file={fname}, dup={is_dup})")
        target_fname = fname if (fname and not is_dup) else f"{sanitize_filename(title)}_{sanitize_filename(artist)}.m4a"
        res = download_or_resolve_song(
            title=title,
            artist=artist,
            query=f"{title} {artist}",
            cover_url=entry.get("fallback") or entry.get("cover", ""),
            target_filename=target_fname
        )
        if res.get("status") == "success":
            new_file = res["file"]
            seen_files.add(new_file)
            entry["file"] = new_file
            entry["audioUrl"] = f"/api/audio/{new_file}"
            entry["size"] = f"{res['size_mb']} MB"
            catalog_modified = True
            healed += 1
            valid += 1
            print(f"--> [Auto-Healer] Pista reparada con éxito: {new_file} ({res['size_mb']} MB, {res['duration_s']}s)")

    if catalog_modified:
        with FILE_LOCK:
            try:
                with open(CATALOG_FILE, 'w', encoding='utf-8') as cf:
                    json.dump(catalog, cf, ensure_ascii=False, indent=2)
            except Exception as e:
                print(f"--> [Auto-Healer] Error guardando catálogo actualizado: {e}")

    HEALER_STATUS["checked"] = checked
    HEALER_STATUS["valid"] = valid
    HEALER_STATUS["healed"] = healed
    HEALER_STATUS["state"] = "completed"
    print(f"--> [Auto-Healer] Escaneo completado: {valid}/{checked} pistas válidas ({healed} reparadas).")


def process_pending_wishlist():
    """Process any pending items in wishlist.json and download full-length 320kbps .m4a files."""
    with WISHLIST_WORKER_LOCK:
        while True:
            items = load_wishlist()
            next_item = next((x for x in items if x.get("status") == "pending"), None)
            if not next_item:
                break

            item_id = next_item.get("id")
            for x in items:
                if x.get("id") == item_id:
                    x["status"] = "downloading"
            save_wishlist(items)

            res = download_or_resolve_song(
                title=next_item.get("title", ""),
                artist=next_item.get("artist", ""),
                query=next_item.get("query", ""),
                cover_url=next_item.get("cover_url", "")
            )

            items = load_wishlist()
            for x in items:
                if x.get("id") == item_id:
                    if res.get("status") == "success":
                        x["status"] = "completed"
                        x["file"] = res["file"]
                        x["download_url"] = res["download_url"]
                        x["size_mb"] = res["size_mb"]
                        x["duration_s"] = res["duration_s"]
                        x["cover"] = res.get("cover", "")
                        x["completed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    else:
                        x["status"] = "error"
                        x["error"] = res.get("message", "No se pudo resolver audio completo")
            save_wishlist(items)


def background_worker_loop():
    """Daemon thread for autonomous catalog self-healing and wishlist pre-downloading."""
    try:
        heal_catalog_once()
    except Exception as e:
        print(f"--> [Background Worker] Error en auto-healer: {e}")

    while True:
        try:
            process_pending_wishlist()
        except Exception as e:
            print(f"--> [Background Worker] Error procesando wishlist: {e}")
        WORKER_EVENT.wait(timeout=15)
        WORKER_EVENT.clear()


class MusicHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        '.webp': 'image/webp',
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    def send_json(self, data, status=200):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode('utf-8'))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ('/', '/index.html'):
            idx_path = os.path.join(BASE_DIR, 'index.html')
            if os.path.exists(idx_path):
                with open(idx_path, 'rb') as f:
                    data = f.read()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate, max-age=0')
                self.send_header('Pragma', 'no-cache')
                self.send_header('Expires', '0')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        if path == '/manifest.json':
            manifest_path = os.path.join(BASE_DIR, 'manifest.json')
            if os.path.exists(manifest_path):
                with open(manifest_path, 'rb') as f:
                    data = f.read()
                self.send_response(200)
                self.send_header('Content-Type', 'application/manifest+json; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        if path == '/sw.js':
            sw_path = os.path.join(BASE_DIR, 'sw.js')
            if os.path.exists(sw_path):
                with open(sw_path, 'rb') as f:
                    data = f.read()
                self.send_response(200)
                self.send_header('Content-Type', 'application/javascript; charset=utf-8')
                self.send_header('Service-Worker-Allowed', '/')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

        if path == '/api/status':
            self.send_json({
                "status": "running",
                "songs_dir": SONGS_DIR,
                "covers_dir": COVERS_DIR,
                "healer": HEALER_STATUS,
                "wishlist_count": len(load_wishlist())
            })
            return

        if path == '/api/wishlist':
            items = load_wishlist()
            self.send_json({
                "status": "success",
                "count": len(items),
                "healer": HEALER_STATUS,
                "items": items
            })
            return

        if path.startswith('/api/debug_dl'):
            parsed_qs = urllib.parse.parse_qs(parsed.query)
            q = parsed_qs.get('q', ['Coldplay Yellow'])[0]
            out_test = os.path.join(SONGS_DIR, "test_diag.%(ext)s")
            
            p_ff = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, errors='ignore')
            
            cmd_yt = [
                "yt-dlp",
                "--verbose",
                "--extractor-args", "youtube:player_client=android,tv_embedded",
                f"ytsearch1:{q} audio",
                "-x",
                "--audio-format", "m4a",
                "-o", out_test
            ]
            p_yt = subprocess.run(cmd_yt, capture_output=True, text=True, encoding='utf-8', errors='ignore')
            
            cmd_sc = [
                "yt-dlp",
                "--verbose",
                f"scsearch1:{q}",
                "-x",
                "--audio-format", "m4a",
                "-o", out_test
            ]
            p_sc = subprocess.run(cmd_sc, capture_output=True, text=True, encoding='utf-8', errors='ignore')
            
            self.send_json({
                "ffmpeg_ok": p_ff.returncode == 0,
                "ffmpeg_err": p_ff.stderr[:100] if p_ff.stderr else "",
                "yt_code": p_yt.returncode,
                "yt_err": p_yt.stderr[-400:],
                "yt_out": p_yt.stdout[-400:],
                "sc_code": p_sc.returncode,
                "sc_err": p_sc.stderr[-400:],
                "sc_out": p_sc.stdout[-400:]
            })
            return

        if path == '/api/downloads':
            items = []
            if os.path.exists(SONGS_DIR):
                meta_dict = {}
                if os.path.exists(METADATA_FILE):
                    try:
                        with open(METADATA_FILE, 'r', encoding='utf-8') as mf:
                            meta_dict = json.load(mf)
                    except Exception:
                        pass

                for f in sorted(os.listdir(SONGS_DIR)):
                    if f.endswith('.m4a') or f.endswith('.mp3'):
                        fp = os.path.join(SONGS_DIR, f)
                        if os.path.getsize(fp) <= 1500000:
                            continue
                        size_mb = round(os.path.getsize(fp) / (1024 * 1024), 2)
                        raw_name = f[:-4]
                        clean_name = raw_name
                        if len(clean_name) > 3 and clean_name[:2].isdigit() and clean_name[2] == '_':
                            clean_name = clean_name[3:]
                        parts = clean_name.split('_')
                        if len(parts) >= 2:
                            artist = parts[-1].replace('-', ' ')
                            title = ' '.join(parts[:-1]).replace('-', ' ')
                        else:
                            title = clean_name.replace('_', ' ')
                            artist = 'Cinnamoroll Music'
                        
                        meta = meta_dict.get(f, {})
                        cover_url = 'logos/Fix_You.jpg'
                        for c_cand in [f"{raw_name}.jpg", f"{raw_name}_portada.jpg", meta.get('cover_file')]:
                            if c_cand and os.path.exists(os.path.join(COVERS_DIR, c_cand)):
                                cover_url = f"logos/{c_cand}"
                                break
                        if cover_url == 'logos/Fix_You.jpg' and meta.get('cover_url'):
                            cu = meta['cover_url']
                            if not cu.startswith('logos/') or os.path.exists(os.path.join(BASE_DIR, cu)):
                                cover_url = cu
                        fallback_url = meta.get('fallback_url', cover_url)

                        items.append({
                            "id": raw_name,
                            "file": f,
                            "title": meta.get('title', title),
                            "artist": meta.get('artist', artist),
                            "size": f"{size_mb} MB",
                            "cover": cover_url,
                            "fallback": fallback_url,
                            "download_url": f"/api/audio/{urllib.parse.quote(f)}",
                            "format": "m4a"
                        })
            self.send_json({"status": "success", "count": len(items), "songs": items})
            return

        if path == '/api/stream':
            qs = urllib.parse.parse_qs(parsed.query)
            title = (qs.get('title', [''])[0] or '').strip()
            artist = (qs.get('artist', [''])[0] or '').strip()
            dur_s = parse_duration_seconds(qs.get('duration_s', ['0'])[0])
            if not title:
                self.send_json({"status": "error", "message": "Falta el título"}, status=400)
                return

            info = resolve_stream_info(title, artist, dur_s)
            if not info:
                self.send_json({
                    "status": "error",
                    "code": "no_exact_match",
                    "message": "No se encontró el audio exacto"
                }, status=404)
                return

            if info.get("type") == "local":
                filepath = info["file_path"]
                filename = info["filename"]
                filesize = os.path.getsize(filepath)
                range_header = self.headers.get('Range')
                if range_header:
                    m = re.match(r'bytes=(\d+)-(\d*)', range_header)
                    if m:
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else filesize - 1
                        length = end - start + 1
                        self.send_response(206)
                        self.send_header('Content-Type', 'audio/mp4')
                        self.send_header('Content-Range', f'bytes {start}-{end}/{filesize}')
                        self.send_header('Content-Length', str(length))
                        self.send_header('Accept-Ranges', 'bytes')
                        self.send_header('Access-Control-Allow-Origin', '*')
                        self.end_headers()
                        try:
                            with open(filepath, 'rb') as f:
                                f.seek(start)
                                self.wfile.write(f.read(length))
                        except (ConnectionResetError, BrokenPipeError):
                            pass
                        return
                self.send_response(200)
                self.send_header('Content-Type', 'audio/mp4')
                self.send_header('Content-Length', str(filesize))
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                try:
                    with open(filepath, 'rb') as f:
                        self.copyfile(f, self.wfile)
                except (ConnectionResetError, BrokenPipeError):
                    pass
                return

            # Proxy remote stream immediately with Range support
            try:
                up_headers = dict(info.get("headers") or {"User-Agent": "Mozilla/5.0"})
                range_header = self.headers.get('Range')
                if range_header:
                    up_headers['Range'] = range_header
                req = urllib.request.Request(info["url"], headers=up_headers)
                with urllib.request.urlopen(req, timeout=20) as up_resp:
                    status = up_resp.status if up_resp.status in (200, 206) else 200
                    self.send_response(status)
                    self.send_header('Content-Type', up_resp.headers.get('Content-Type') or info.get('content_type', 'audio/mp4'))
                    if up_resp.headers.get('Content-Length'):
                        self.send_header('Content-Length', up_resp.headers['Content-Length'])
                    if up_resp.headers.get('Content-Range'):
                        self.send_header('Content-Range', up_resp.headers['Content-Range'])
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    while True:
                        chunk = up_resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (ConnectionResetError, BrokenPipeError):
                pass
            except Exception as e:
                print(f"--> [/api/stream proxy] Error: {e}")
                # Invalidate cache entry if upstream URL expired
                key = make_stream_cache_key(title, artist)
                with FILE_LOCK:
                    STREAM_CACHE.pop(key, None)
                try:
                    self.send_json({"status": "error", "message": "Stream no disponible"}, status=502)
                except Exception:
                    pass
            return

        if path.startswith('/api/audio/'):
            filename = urllib.parse.unquote(path[len('/api/audio/'):])
            filepath = os.path.join(SONGS_DIR, filename)
            if not os.path.exists(filepath):
                clean_target = filename.lower().replace('.m4a', '').replace('.mp3', '')
                for f in os.listdir(SONGS_DIR):
                    if f.lower() == filename.lower() or clean_target in f.lower() or f.lower().replace('.m4a', '') in clean_target:
                        filepath = os.path.join(SONGS_DIR, f)
                        filename = f
                        break

            if os.path.exists(filepath):
                filesize = os.path.getsize(filepath)
                range_header = self.headers.get('Range')
                if range_header:
                    m = re.match(r'bytes=(\d+)-(\d*)', range_header)
                    if m:
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else filesize - 1
                        length = end - start + 1
                        self.send_response(206)
                        self.send_header('Content-Type', 'audio/mp4')
                        self.send_header('Content-Range', f'bytes {start}-{end}/{filesize}')
                        self.send_header('Content-Length', str(length))
                        self.send_header('Accept-Ranges', 'bytes')
                        self.send_header('Content-Disposition', f'inline; filename="{filename}"')
                        self.send_header('Access-Control-Allow-Origin', '*')
                        self.end_headers()
                        try:
                            with open(filepath, 'rb') as f:
                                f.seek(start)
                                self.wfile.write(f.read(length))
                        except (ConnectionResetError, BrokenPipeError):
                            pass
                        return

                self.send_response(200)
                self.send_header('Content-Type', 'audio/mp4')
                self.send_header('Content-Disposition', f'inline; filename="{filename}"')
                self.send_header('Content-Length', str(filesize))
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                try:
                    with open(filepath, 'rb') as f:
                        self.copyfile(f, self.wfile)
                except (ConnectionResetError, BrokenPipeError):
                    pass
                return
            else:
                self.send_error(404, "File not found")
                return

        super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == '/api/wishlist':
            length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(length).decode('utf-8', errors='ignore')
            try:
                payload = json.loads(raw_body) if raw_body.strip() else {}
                wait_sync = False
                if isinstance(payload, list):
                    raw_items = payload
                elif isinstance(payload, dict):
                    wait_sync = bool(payload.get('wait') or payload.get('sync'))
                    if 'songs' in payload and isinstance(payload['songs'], list):
                        raw_items = payload['songs']
                    elif 'items' in payload and isinstance(payload['items'], list):
                        raw_items = payload['items']
                    else:
                        raw_items = [payload]
                else:
                    raw_items = []

                added = enqueue_wishlist_songs(raw_items, trigger_worker=not wait_sync)
                if wait_sync:
                    process_pending_wishlist()
                    all_items = load_wishlist()
                    added_ids = {a.get("id") for a in added}
                    added = [x for x in all_items if x.get("id") in added_ids]

                self.send_json({
                    "status": "success",
                    "queued": len(added),
                    "items": added
                })
            except Exception as e:
                traceback.print_exc()
                self.send_json({"status": "error", "message": str(e)}, status=400)
            return

        if path == '/api/resolve_stream':
            length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(length).decode('utf-8', errors='ignore')
            try:
                params = json.loads(raw_body) if raw_body.strip() else {}
                title = (params.get('title') or '').strip()
                artist = (params.get('artist') or '').strip()
                dur_s = parse_duration_seconds(params.get('duration_s', 0))
                if not title:
                    self.send_json({"status": "error", "message": "Falta el título"}, status=400)
                    return
                info = resolve_stream_info(title, artist, dur_s)
                if not info:
                    self.send_json({
                        "status": "error",
                        "code": "no_exact_match",
                        "message": "No se encontró el audio exacto"
                    }, status=404)
                    return
                if info.get("type") == "local":
                    stream_url = f"/api/audio/{urllib.parse.quote(info['filename'])}"
                else:
                    q = urllib.parse.urlencode({"title": title, "artist": artist, "duration_s": int(dur_s)})
                    stream_url = f"/api/stream?{q}"
                self.send_json({
                    "status": "success",
                    "source": info.get("source", "stream"),
                    "stream_url": stream_url
                })
            except Exception as e:
                traceback.print_exc()
                self.send_json({"status": "error", "message": str(e)}, status=500)
            return

        if path == '/api/download_song':
            length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(length).decode('utf-8', errors='ignore')
            print(f"--> Solicitud de descarga recibida: {raw_body[:100]}")
            try:
                params = json.loads(raw_body)
                res = download_or_resolve_song(
                    title=params.get('title', ''),
                    artist=params.get('artist', ''),
                    query=params.get('query', ''),
                    cover_url=params.get('cover_url', ''),
                    preview_url=params.get('preview_url', ''),
                    duration_s=params.get('duration_s', 0)
                )
                if res.get("status") == "success":
                    self.send_json(res)
                else:
                    self.send_json(res, status=404)
            except Exception as e:
                traceback.print_exc()
                self.send_json({"status": "error", "message": str(e)}, status=500)
            return

        self.send_error(404, "Endpoint not found")


class ThreadedHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def run_server():
    worker_thread = threading.Thread(target=background_worker_loop, daemon=True)
    worker_thread.start()
    server_address = ('', PORT)
    with ThreadedHTTPServer(server_address, MusicHandler) as httpd:
        print(f"Servidor iniciado en http://localhost:{PORT}")
        sys.stdout.flush()
        httpd.serve_forever()

if __name__ == '__main__':
    run_server()

