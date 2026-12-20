import http.server
import http.client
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
import html
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed

_TLS_LOCAL = threading.local()

def _http_json(url, headers=None, data=None, method="GET", timeout=3.5):
    """Thread-local HTTPS keep-alive JSON fetcher (saves 100-350ms TLS handshake per call)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8', errors='ignore'))

    host = parsed.netloc
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    conns = getattr(_TLS_LOCAL, "conns", None)
    if conns is None:
        conns = {}
        _TLS_LOCAL.conns = conns

    req_headers = dict(headers or {})
    req_headers.setdefault("Connection", "keep-alive")
    for attempt in range(2):
        conn = conns.get(host)
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(host, timeout=timeout)
                conns[host] = conn
            else:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
            conn.request(method, path, body=data, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status >= 400:
                raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers, None)
            return json.loads(raw.decode('utf-8', errors='ignore'))
        except urllib.error.HTTPError:
            raise
        except Exception:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            conns.pop(host, None)
            if attempt == 1:
                raise

warnings.filterwarnings("ignore", message=".*TripleDES.*")

PORT = int(os.environ.get("PORT", 8000))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SONGS_DIR = os.path.join(BASE_DIR, "canciones")
COVERS_DIR = os.path.join(BASE_DIR, "logos")
CATALOG_FILE = os.path.join(BASE_DIR, "user_playlist_catalog.json")
WISHLIST_FILE = os.path.join(BASE_DIR, "wishlist.json")
METADATA_FILE = os.path.join(BASE_DIR, "songs_metadata.json")

FILE_LOCK = threading.Lock()
CACHE_LOCK = threading.Lock()
WISHLIST_WORKER_LOCK = threading.Lock()
WORKER_EVENT = threading.Event()
STREAM_CACHE = {}
STREAM_CACHE_TTL = 40 * 60  # 40 minutes
SEARCH_CACHE = {}
SEARCH_CACHE_TTL = 10 * 60  # 10 minutes
TRACK_HINTS_CACHE = {}
TRACK_HINTS_TTL = 60 * 60  # 60 minutes
_DURATION_CACHE = {}
_LOCAL_INDEX = {"mtime": -1.0, "count": -1, "items": []}
_YTDLP_STATE = {"loaded": False, "module": None}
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
    "karaoke", "instrumental", "originally", "tribute", "8-bit", "16-bit", "16 bit",
    "lullaby", "ringtone", "nightcore", "slowed", "reverb", "sped up", "speed up",
    "mashup", "cover", "parody", "1 hour", "10 hour", "loop", "8d audio", "8d",
    "rockabye baby", "music box", "piano version", "made famous by", "made famous",
    "emulation", "pistas con exitos", "pista con exitos", "in the style of",
    "en el estilo de", "performance track", "demonstration vocals", "renditions of",
    "string quartet", "msq performs", "twinkle twinkle little rock star",
    "piano tribute", "tribute to", "acoustic heartstrings", "estudio k l"
]
REJECT_PATTERNS = [(kw, re.compile(rf'\b{re.escape(kw)}\b', re.IGNORECASE)) for kw in REJECT_KEYWORDS]
CONDITIONAL_REJECT_KEYWORDS = ["live", "en vivo", "acoustic", "acustico", "remix", "mix"]
CONDITIONAL_REJECT_PATTERNS = [(kw, re.compile(rf'\b{re.escape(kw)}\b', re.IGNORECASE)) for kw in CONDITIONAL_REJECT_KEYWORDS]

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

    for bad, pat in REJECT_PATTERNS:
        if pat.search(raw_haystack) and not pat.search(req_title_low):
            return -999, False, f"reject:{bad}"

    for cbad, pat in CONDITIONAL_REJECT_PATTERNS:
        if pat.search(raw_haystack) and not pat.search(req_title_low):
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

SAAVN_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'X-Forwarded-For': '49.36.128.1',
    'CF-IPCountry': 'IN'
}

def _clean_html_text(val):
    if not val:
        return ""
    return html.unescape(str(val)).strip()

def _format_mmss(secs):
    s = max(0, int(round(float(secs or 0))))
    return f"{s // 60}:{s % 60:02d}"

def _norm_simple(text):
    t = strip_accents(strip_noise_suffixes(text or "").lower())
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9\s]', ' ', t)).strip()

def _primary_artist_name(artist):
    return re.split(r'[&,;/]|feat\.?|ft\.?| x ', str(artist or ""), flags=re.IGNORECASE)[0].strip()

def _is_rejected_for_query(query_low, title, artist="", extra=""):
    hay = strip_accents(f"{title} {artist} {extra}".lower())
    for _, pat in REJECT_PATTERNS:
        if pat.search(hay) and not pat.search(query_low):
            return True
    return False

def _is_conditional_variant(query_low, title, extra=""):
    hay = strip_accents(f"{title} {extra}".lower())
    for _, pat in CONDITIONAL_REJECT_PATTERNS:
        if pat.search(hay) and not pat.search(query_low):
            return True
    return False

def get_audio_duration(file_path):
    """Retrieve audio duration in seconds using cached stat lookup + ffprobe/ffmpeg fallback."""
    if not file_path or not os.path.exists(file_path):
        return 0.0
    try:
        st = os.stat(file_path)
        cache_key = (file_path, st.st_size, st.st_mtime_ns)
        with CACHE_LOCK:
            cached = _DURATION_CACHE.get(cache_key)
        if cached is not None:
            return cached
    except OSError:
        return 0.0

    dur = 0.0
    try:
        cmd = [
            'ffprobe', '-v', 'error',
            '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            file_path
        ]
        out = subprocess.check_output(cmd, text=True, errors='ignore').strip()
        val = float(out)
        if val > 0:
            dur = val
    except Exception:
        pass

    if dur <= 0:
        try:
            cmd = ['ffmpeg', '-i', file_path]
            res = subprocess.run(cmd, capture_output=True, text=True, errors='ignore')
            m = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', res.stderr)
            if m:
                h, mins, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
                dur = h * 3600 + mins * 60 + s
        except Exception:
            pass

    if dur > 0:
        with CACHE_LOCK:
            if len(_DURATION_CACHE) > 512:
                _DURATION_CACHE.clear()
            _DURATION_CACHE[cache_key] = dur
    return dur

def _has_media_probe():
    import shutil
    return bool(shutil.which('ffprobe') or shutil.which('ffmpeg'))

def is_valid_full_song(file_path):
    """Strict verification gate: size > 1.5 MB and duration > 120 seconds (size-only fallback if no ffprobe/ffmpeg)."""
    if not file_path or not os.path.exists(file_path):
        return False
    try:
        sz = os.path.getsize(file_path)
        if sz <= 1500000:
            return False
    except OSError:
        return False
    if not _has_media_probe():
        return True
    dur = get_audio_duration(file_path)
    if dur <= 120.0:
        return False
    return True

def _get_local_song_index():
    """Fast cached index of valid local audio files in canciones/ (avoids repeated ffprobe/listdir)."""
    try:
        dir_mtime = os.path.getmtime(SONGS_DIR)
        files = [f for f in os.listdir(SONGS_DIR) if f.endswith('.m4a') or f.endswith('.mp3')]
    except OSError:
        return []

    with CACHE_LOCK:
        if _LOCAL_INDEX["mtime"] == dir_mtime and _LOCAL_INDEX["count"] == len(files):
            return _LOCAL_INDEX["items"]

    meta_dict = {}
    if os.path.exists(METADATA_FILE):
        try:
            with open(METADATA_FILE, 'r', encoding='utf-8') as mf:
                meta_dict = json.load(mf)
        except Exception:
            meta_dict = {}

    items = []
    for f in sorted(files):
        fpath = os.path.join(SONGS_DIR, f)
        try:
            sz = os.path.getsize(fpath)
            if sz <= 1500000:
                continue
        except OSError:
            continue
        raw_name = f.rsplit('.', 1)[0]
        clean_name = raw_name
        if len(clean_name) > 3 and clean_name[:2].isdigit() and clean_name[2] == '_':
            clean_name = clean_name[3:]
        meta = meta_dict.get(f, {})
        parts = clean_name.split('_')
        guess_title = ' '.join(parts[:-1]).replace('-', ' ') if len(parts) >= 2 else clean_name.replace('_', ' ')
        guess_artist = parts[-1].replace('-', ' ') if len(parts) >= 2 else ''
        title = meta.get('title') or guess_title
        artist = meta.get('artist') or guess_artist
        album = meta.get('album') or 'Descargas'
        cover = meta.get('cover_url') or 'logos/Fix_You.jpg'
        for c_cand in [f"{raw_name}.jpg", f"{raw_name}_portada.jpg", meta.get('cover_file')]:
            if c_cand and os.path.exists(os.path.join(COVERS_DIR, c_cand)):
                cover = f"logos/{c_cand}"
                break
        f_tokens = set(tokenize_clean(clean_name.replace('_', ' ')))
        t_tokens = set(tokenize_clean(title))
        a_tokens = set(tokenize_clean(_primary_artist_name(artist)))
        items.append({
            "file": f,
            "path": fpath,
            "title": title,
            "artist": artist,
            "album": album,
            "duration": meta.get('duration') or '',
            "duration_s": parse_duration_seconds(meta.get('duration')),
            "cover": cover,
            "fallback": meta.get('fallback_url') or cover,
            "size": f"{round(sz / (1024 * 1024), 2)} MB",
            "tokens": f_tokens | t_tokens | a_tokens,
            "title_tokens": t_tokens,
            "artist_tokens": a_tokens,
            "norm_title": _norm_simple(title),
            "norm_artist": _norm_simple(_primary_artist_name(artist)),
        })

    with CACHE_LOCK:
        _LOCAL_INDEX["mtime"] = dir_mtime
        _LOCAL_INDEX["count"] = len(files)
        _LOCAL_INDEX["items"] = items
    return items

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
    a = " ".join(tokenize_clean(_primary_artist_name(artist or "")))
    return f"{t}|{a}"

def _store_stream_cache(key, entry):
    short_id = hashlib.sha1(f"{key}|{entry.get('url', '')}".encode('utf-8', errors='ignore')).hexdigest()[:16]
    entry["cache_key"] = short_id
    with FILE_LOCK:
        if len(STREAM_CACHE) > 256:
            now = time.time()
            expired = [k for k, v in STREAM_CACHE.items() if v.get("expires_at", 0) <= now]
            for ek in expired:
                STREAM_CACHE.pop(ek, None)
        STREAM_CACHE[key] = entry
        STREAM_CACHE[f"id:{short_id}"] = entry
    return entry

def _cache_saavn_hint(saavn_id, enc_url, art_url="", duration_s=0.0, title="", artist=""):
    if not saavn_id or not enc_url:
        return
    with CACHE_LOCK:
        if len(TRACK_HINTS_CACHE) > 1000:
            now = time.time()
            expired = [k for k, v in TRACK_HINTS_CACHE.items() if v.get("expires_at", 0) <= now]
            for ek in expired:
                TRACK_HINTS_CACHE.pop(ek, None)
        TRACK_HINTS_CACHE[str(saavn_id)] = {
            "enc_url": enc_url,
            "art_url": art_url,
            "duration_s": float(duration_s or 0.0),
            "title": title,
            "artist": artist,
            "expires_at": time.time() + TRACK_HINTS_TTL
        }

def find_existing_local_song(title, artist):
    if not title or title == 'cancion' or not artist or artist == 'artista':
        return None
    safe_title = sanitize_filename(title)
    safe_artist = sanitize_filename(artist)
    target_m4a = os.path.join(SONGS_DIR, f"{safe_title}_{safe_artist}.m4a")
    if os.path.exists(target_m4a) and os.path.getsize(target_m4a) > 1500000:
        if is_valid_full_song(target_m4a):
            return target_m4a

    req_t_tokens = set(tokenize_clean(title))
    req_a_tokens = set(tokenize_clean(_primary_artist_name(artist)))
    if not req_t_tokens or not req_a_tokens:
        return None

    for item in _get_local_song_index():
        if req_t_tokens.issubset(item["tokens"]) and req_a_tokens.issubset(item["tokens"]):
            if is_valid_full_song(item["path"]):
                return item["path"]
    return None

def resolve_saavn_by_id(saavn_id):
    """Instant JioSaavn stream resolution from a known saavn_id (0ms if cached, ~0.2s via song.getDetails)."""
    sid = str(saavn_id or "").strip()
    if not sid:
        return None, None, None, None
    now = time.time()
    with CACHE_LOCK:
        hint = TRACK_HINTS_CACHE.get(sid)
        if hint and hint.get("expires_at", 0) > now and hint.get("enc_url"):
            dec = decrypt_saavn_url(hint["enc_url"])
            if dec:
                return dec.replace('_96.mp4', '_160.mp4'), hint.get("art_url", ""), 'audio/mp4', SAAVN_HEADERS

    api_url = f"https://www.jiosaavn.com/api.php?__call=song.getDetails&pids={urllib.parse.quote(sid)}&_format=json&_marker=0&api_version=4&ctx=web6dot0"
    try:
        data = _http_json(api_url, headers=SAAVN_HEADERS, timeout=4.0)
        songs = data.get('songs') or []
        if songs:
            item = songs[0]
            enc = (item.get('more_info') or {}).get('encrypted_media_url')
            if enc:
                art = (item.get('image') or '').replace('150x150', '500x500')
                dur = parse_duration_seconds((item.get('more_info') or {}).get('duration'))
                _cache_saavn_hint(sid, enc, art, dur, _clean_html_text(item.get('title')), _clean_html_text(item.get('subtitle')))
                dec = decrypt_saavn_url(enc)
                if dec:
                    return dec.replace('_96.mp4', '_160.mp4'), art, 'audio/mp4', SAAVN_HEADERS
    except Exception as e:
        print(f"--> [Saavn ID {sid}] Error: {e}")
    return None, None, None, None

def _parse_saavn_item(item):
    more_info = item.get('more_info') or {}
    artist_map = more_info.get('artistMap') or {}
    prim_list = [_clean_html_text(a.get('name')) for a in artist_map.get('primary_artists', []) if a.get('name')]
    subtitle_raw = _clean_html_text(item.get('subtitle') or '')
    subtitle_artist = subtitle_raw.split(' - ', 1)[0].strip() if ' - ' in subtitle_raw else subtitle_raw
    display_artist = ", ".join(dict.fromkeys(prim_list)) if prim_list else subtitle_artist
    cand_artist = " ".join([subtitle_raw, " ".join(prim_list), _clean_html_text(more_info.get('singers') or '')]).strip()
    title = _clean_html_text(item.get('title') or '')
    album = _clean_html_text(more_info.get('album') or (subtitle_raw.split(' - ', 1)[1].strip() if ' - ' in subtitle_raw else 'Single'))
    dur_s = parse_duration_seconds(more_info.get('duration'))
    art_url = (item.get('image') or '').replace('150x150', '500x500').replace('50x50', '500x500')
    sid = str(item.get('id') or '').strip()
    enc = more_info.get('encrypted_media_url') or ''
    if sid and enc:
        _cache_saavn_hint(sid, enc, art_url, dur_s, title, display_artist)
    return {
        "saavn_id": sid,
        "title": title,
        "artist": display_artist,
        "cand_artist": cand_artist,
        "album": album or 'Single',
        "year": str(item.get('year') or '')[:4] or '2024',
        "duration_s": dur_s,
        "duration": _format_mmss(dur_s) if dur_s > 0 else '3:30',
        "cover": art_url or 'logos/Fix_You.jpg',
        "fallback": art_url or 'logos/Fix_You.jpg',
        "enc_url": enc,
        "source": "jiosaavn",
    }

def search_jiosaavn(query, limit=10, timeout=3.0):
    q = (query or "").strip()
    if not q:
        return []
    api_url = f"https://www.jiosaavn.com/api.php?__call=search.getResults&q={urllib.parse.quote(q)}&_format=json&_marker=0&api_version=4&ctx=web6dot0&p=1&n={limit}"
    try:
        data = _http_json(api_url, headers=SAAVN_HEADERS, timeout=timeout)
        return [_parse_saavn_item(it) for it in (data.get('results') or []) if it.get('title')]
    except Exception as e:
        print(f"--> [Search JioSaavn] Error '{q}': {e}")
        return []

def search_deezer(query, limit=12, timeout=3.0):
    q = (query or "").strip()
    if not q:
        return []
    api_url = f"https://api.deezer.com/search?q={urllib.parse.quote(q)}&limit={limit}"
    try:
        data = _http_json(api_url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=timeout)
        out = []
        for it in (data.get('data') or []):
            dur_s = parse_duration_seconds(it.get('duration'))
            alb = it.get('album') or {}
            art = alb.get('cover_big') or alb.get('cover_medium') or alb.get('cover') or ''
            out.append({
                "deezer_id": str(it.get('id') or ''),
                "title": _clean_html_text(it.get('title') or it.get('title_short') or ''),
                "artist": _clean_html_text((it.get('artist') or {}).get('name') or ''),
                "album": _clean_html_text(alb.get('title') or 'Single'),
                "year": '',
                "duration_s": dur_s,
                "duration": _format_mmss(dur_s) if dur_s > 0 else '3:30',
                "cover": art or 'logos/Fix_You.jpg',
                "fallback": art or 'logos/Fix_You.jpg',
                "preview": it.get('preview') or '',
                "rank": int(it.get('rank') or 0),
                "source": "deezer",
            })
        return out
    except Exception as e:
        print(f"--> [Search Deezer] Error '{q}': {e}")
        return []

def search_itunes_server(query, limit=12, country='PE', timeout=3.0):
    q = (query or "").strip()
    if not q:
        return []
    api_url = f"https://itunes.apple.com/search?term={urllib.parse.quote(q)}&entity=song&country={country}&limit={limit}"
    try:
        data = _http_json(api_url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=timeout)
        out = []
        for r in (data.get('results') or []):
            dur_s = (r.get('trackTimeMillis') or 0) / 1000.0
            art = (r.get('artworkUrl100') or '').replace('100x100bb', '600x600bb')
            out.append({
                "itunes_id": str(r.get('trackId') or ''),
                "title": _clean_html_text(r.get('trackName') or r.get('collectionName') or ''),
                "artist": _clean_html_text(r.get('artistName') or ''),
                "album": _clean_html_text(r.get('collectionName') or 'Single'),
                "year": (r.get('releaseDate') or '')[:4] or '2024',
                "duration_s": dur_s,
                "duration": _format_mmss(dur_s) if dur_s > 0 else '3:30',
                "cover": art or 'logos/Fix_You.jpg',
                "fallback": art or 'logos/Fix_You.jpg',
                "preview": r.get('previewUrl') or '',
                "source": "itunes",
            })
        return out
    except Exception as e:
        print(f"--> [Search iTunes] Error '{q}': {e}")
        return []

def search_youtube_innertube(query, limit=6, timeout=3.0):
    """Fast pure-HTTP YouTube search via Innertube (~0.35s, zero yt-dlp subprocess overhead)."""
    q = (query or "").strip()
    if not q:
        return []
    url = 'https://www.youtube.com/youtubei/v1/search?prettyPrint=false'
    payload = {
        'context': {
            'client': {
                'clientName': 'WEB',
                'clientVersion': '2.20250101.00.00',
                'hl': 'es',
                'gl': 'PE'
            }
        },
        'query': q
    }
    try:
        data = _http_json(
            url,
            headers={'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'},
            data=json.dumps(payload).encode('utf-8'),
            method="POST",
            timeout=timeout
        )
        contents = (
            data.get('contents', {})
            .get('twoColumnSearchResultsRenderer', {})
            .get('primaryContents', {})
            .get('sectionListRenderer', {})
            .get('contents', [])
        )
        hits = []
        for sec in contents:
            for it in sec.get('itemSectionRenderer', {}).get('contents', []):
                vr = it.get('videoRenderer')
                if not vr:
                    continue
                vid = vr.get('videoId')
                title = ''.join(r.get('text', '') for r in vr.get('title', {}).get('runs', []))
                chan = ''.join(r.get('text', '') for r in vr.get('ownerText', {}).get('runs', []))
                dur_txt = vr.get('lengthText', {}).get('simpleText', '')
                dur_s = parse_duration_seconds(dur_txt)
                if not vid or not title or dur_s == 0:
                    continue
                thumbs = (vr.get('thumbnail') or {}).get('thumbnails') or []
                thumb = thumbs[-1].get('url', '') if thumbs else f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg'
                hits.append({
                    "yt_id": vid,
                    "title": title.strip(),
                    "channel": chan.strip(),
                    "duration_s": dur_s,
                    "duration": _format_mmss(dur_s),
                    "cover": thumb,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "source": "youtube",
                })
                if len(hits) >= limit:
                    return hits
        return hits
    except Exception as e:
        print(f"--> [Search YT Innertube] Error '{q}': {e}")
        return []

def _match_track_tokens(item_a, item_b):
    """Loose-yet-safe check if two tracks represent the same song across providers."""
    nt_a, nt_b = _norm_simple(item_a.get("title")), _norm_simple(item_b.get("title"))
    if not nt_a or not nt_b:
        return False

    # Never merge studio tracks with live/acoustic/remix/demo/karaoke variants (check title + album!)
    raw_a = strip_accents(f"{item_a.get('title') or ''} {item_a.get('album') or ''}".lower())
    raw_b = strip_accents(f"{item_b.get('title') or ''} {item_b.get('album') or ''}".lower())
    for _, pat in REJECT_PATTERNS + CONDITIONAL_REJECT_PATTERNS:
        if bool(pat.search(raw_a)) != bool(pat.search(raw_b)):
            return False
    demo_re = re.compile(r'\bdemo\b', re.IGNORECASE)
    if bool(demo_re.search(raw_a)) != bool(demo_re.search(raw_b)):
        return False

    ta = set(tokenize_clean(item_a.get("title")))
    tb = set(tokenize_clean(item_b.get("title")))
    if not ta or not tb:
        return False
    if nt_a != nt_b and not (ta.issubset(tb) or tb.issubset(ta)):
        overlap = len(ta & tb) / max(1, min(len(ta), len(tb)))
        if overlap < 0.75:
            return False

    aa = set(tokenize_clean(_primary_artist_name(item_a.get("artist"))))
    ab = set(tokenize_clean(_primary_artist_name(item_b.get("artist"))))
    if not aa or not ab:
        return False
    if not (aa.issubset(ab) or ab.issubset(aa)):
        if len(aa & ab) / max(1, min(len(aa), len(ab))) < 0.7:
            return False

    alb_a = _norm_simple(item_a.get("album"))
    alb_b = _norm_simple(item_b.get("album"))
    same_exact_release = (nt_a == nt_b and alb_a and alb_a == alb_b)

    da, db = float(item_a.get("duration_s") or 0), float(item_b.get("duration_s") or 0)
    if da > 0 and db > 0 and abs(da - db) > 35 and not same_exact_release:
        return False
    return True

def _rank_search_result(entry, query_low, q_tokens):
    title = entry.get("title") or ""
    artist = entry.get("artist") or ""
    album = entry.get("album") or ""
    nt = _norm_simple(title)
    na = _norm_simple(_primary_artist_name(artist))
    nq = _norm_simple(query_low)
    comb_tokens = set(tokenize_clean(f"{title} {artist} {album}"))
    t_tokens = set(tokenize_clean(title))
    a_tokens = set(tokenize_clean(artist))

    score = 0.0
    if nt == nq:
        score += 120
    elif nq and nt.startswith(nq):
        score += 75
    elif nq and nq in nt:
        score += 55
    if na == nq:
        score += 90
    elif nq and nq in na:
        score += 50

    if q_tokens:
        matched = len(q_tokens & comb_tokens) / len(q_tokens)
        score += matched * 65
        if q_tokens.issubset(comb_tokens):
            score += 35
        if t_tokens and q_tokens & t_tokens:
            score += 15 * (len(q_tokens & t_tokens) / len(t_tokens))
        if a_tokens and q_tokens & a_tokens:
            # Strongly favor real artist matches over "Artist: Song" tribute titles
            score += 22 * (len(q_tokens & a_tokens) / max(1, min(len(a_tokens), len(q_tokens))))

    # Penalize tribute-style "Artist: Song" colon prefixes when artist isn't the actual performer
    if ':' in title:
        prefix = _norm_simple(title.split(':', 1)[0])
        if prefix and prefix not in na and prefix in nq:
            score -= 80

    # Instant playability & quality boosts
    if entry.get("is_local"):
        score += 35
    if entry.get("saavn_id"):
        score += 18
    if entry.get("yt_id"):
        score += 8
    src_count = entry.get("_sources", 1)
    score += min(src_count - 1, 2) * 14
    if str(entry.get("id") or "").startswith("yt_"):
        score -= 45

    # Slight Deezer popularity tie-breaker
    rank = entry.get("_dz_rank") or 0
    if rank > 0:
        score += min(18.0, rank / 60000.0)

    # Hard demote junk (karaoke, lullaby, tribute, 8-bit, 16-bit, etc.) unless requested
    if _is_rejected_for_query(query_low, title, artist, album):
        score -= 180
    elif _is_conditional_variant(query_low, title, album):
        score -= 35
    elif re.search(r'\bdemo\b', strip_accents(title.lower())) and not re.search(r'\bdemo\b', query_low):
        score -= 30

    dur_s = float(entry.get("duration_s") or 0)
    if 0 < dur_s < 45:
        score -= 60
    return score

def unified_search(query, cat='canciones', limit=20):
    """
    Fast multi-source parallel search combining local library + JioSaavn + Deezer + iTunes(PE) + YouTube Innertube.
    Deduplicates tracks and attaches instant playback hints (local audioUrl, saavn_id, yt_id).
    """
    t0 = time.time()
    q = (query or "").strip()
    if not q:
        return {"status": "success", "query": "", "cat": cat, "cached": False, "elapsed_ms": 0, "results": []}

    norm_q = _norm_simple(q)
    cache_key = f"{cat}|{limit}|{norm_q}"
    now = time.time()
    with CACHE_LOCK:
        cached = SEARCH_CACHE.get(cache_key)
        if cached and cached.get("expires_at", 0) > now:
            out = dict(cached["data"])
            out["cached"] = True
            out["elapsed_ms"] = int((time.time() - t0) * 1000)
            return out

    q_tokens = set(tokenize_clean(q))
    query_low = strip_accents(q.lower())

    # 1. Instant local matches (deduplicated by normalized title+artist)
    local_hits = []
    for li in _get_local_song_index():
        if (norm_q and (norm_q in li["norm_title"] or norm_q in li["norm_artist"] or norm_q in _norm_simple(li["album"]))) or (q_tokens and q_tokens.issubset(li["tokens"])):
            cand_local = {
                "id": li["file"].rsplit('.', 1)[0],
                "file": li["file"],
                "title": li["title"],
                "artist": li["artist"],
                "album": li["album"],
                "year": "2024",
                "duration": li["duration"] or (_format_mmss(li["duration_s"]) if li["duration_s"] > 0 else "3:30"),
                "duration_s": li["duration_s"],
                "cover": li["cover"],
                "fallback": li["fallback"],
                "audioUrl": f"/api/audio/{urllib.parse.quote(li['file'])}",
                "is_local": True,
                "instant": True,
                "source_hint": "local",
                "_sources": 2,
            }
            dup = next((lh for lh in local_hits if _match_track_tokens(lh, cand_local)), None)
            if dup:
                if (not dup.get("duration_s")) and cand_local.get("duration_s"):
                    dup["duration_s"] = cand_local["duration_s"]
                    dup["duration"] = cand_local["duration"]
                if (dup.get("cover") == 'logos/Fix_You.jpg') and cand_local.get("cover"):
                    dup["cover"] = cand_local["cover"]
                    dup["fallback"] = cand_local["fallback"]
            else:
                local_hits.append(cand_local)

    # 2. Parallel external searches with smart early-exit deadline (never wait on a lagging source)
    saavn_res, deezer_res, itunes_res, yt_res = [], [], [], []
    ex = ThreadPoolExecutor(max_workers=4)
    try:
        fut_map = {
            ex.submit(search_deezer, q, 14, 2.5): 'dz',
            ex.submit(search_itunes_server, q, 14, 'PE', 2.5): 'it',
            ex.submit(search_jiosaavn, q, 10, 2.6): 'sv',
            ex.submit(search_youtube_innertube, f"{q} audio", 6, 2.5): 'yt',
        }
        done_names = set()
        deadline = time.time() + 2.7
        try:
            for fut in as_completed(fut_map, timeout=2.7):
                name = fut_map[fut]
                done_names.add(name)
                try:
                    res = fut.result()
                    if name == 'dz': deezer_res = res
                    elif name == 'it': itunes_res = res
                    elif name == 'sv': saavn_res = res
                    elif name == 'yt': yt_res = res
                except Exception:
                    pass
                # Early exit once JioSaavn + at least one metadata source finished AND we have hits
                if 'sv' in done_names and ('dz' in done_names or 'it' in done_names) and (saavn_res or local_hits):
                    grace = min(deadline, time.time() + 0.25)
                    deadline = grace
                    if 'yt' in done_names and 'dz' in done_names and 'it' in done_names:
                        break
                if time.time() >= deadline:
                    break
        except Exception:
            pass
        # Collect any other futures that completed before deadline
        for fut, name in fut_map.items():
            if name not in done_names and fut.done():
                try:
                    res = fut.result()
                    if name == 'dz': deezer_res = res
                    elif name == 'it': itunes_res = res
                    elif name == 'sv': saavn_res = res
                    elif name == 'yt': yt_res = res
                except Exception:
                    pass
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    # 3. Merge & deduplicate (Deezer first for clean metadata, then iTunes, then JioSaavn)
    merged = list(local_hits)

    def upsert(cand, src_name):
        if not cand.get("title"):
            return
        for existing in merged:
            if _match_track_tokens(existing, cand):
                existing["_sources"] = existing.get("_sources", 1) + 1
                if cand.get("saavn_id") and not existing.get("saavn_id"):
                    existing["saavn_id"] = cand["saavn_id"]
                    if not existing.get("is_local"):
                        existing["source_hint"] = "jiosaavn"
                        existing["instant"] = True
                if cand.get("preview") and not existing.get("preview"):
                    existing["preview"] = cand["preview"]
                if cand.get("year") and (not existing.get("year") or existing.get("year") == '2024'):
                    existing["year"] = cand["year"]
                if cand.get("rank", 0) > existing.get("_dz_rank", 0):
                    existing["_dz_rank"] = cand["rank"]
                if (not existing.get("cover") or existing["cover"] == 'logos/Fix_You.jpg') and cand.get("cover"):
                    existing["cover"] = cand["cover"]
                    existing["fallback"] = cand.get("fallback") or cand["cover"]
                if (not existing.get("duration_s")) and cand.get("duration_s"):
                    existing["duration_s"] = cand["duration_s"]
                    existing["duration"] = _format_mmss(cand["duration_s"])
                return
        entry = {
            "id": f"{src_name}_{_norm_simple(cand['title']).replace(' ', '_')}_{_norm_simple(_primary_artist_name(cand['artist'])).replace(' ', '_')}"[:64],
            "title": cand["title"],
            "artist": cand["artist"],
            "album": cand.get("album") or "Single",
            "year": cand.get("year") or "2024",
            "duration": cand.get("duration") or "3:30",
            "duration_s": round(float(cand.get("duration_s") or 0), 1),
            "cover": cand.get("cover") or "logos/Fix_You.jpg",
            "fallback": cand.get("fallback") or cand.get("cover") or "logos/Fix_You.jpg",
            "preview": cand.get("preview") or "",
            "saavn_id": cand.get("saavn_id") or "",
            "yt_id": "",
            "is_local": False,
            "instant": bool(cand.get("saavn_id")),
            "source_hint": "jiosaavn" if cand.get("saavn_id") else src_name,
            "_sources": 1,
            "_dz_rank": int(cand.get("rank") or 0),
        }
        merged.append(entry)

    for c in deezer_res:
        upsert(c, "deezer")
    for c in itunes_res:
        upsert(c, "itunes")
    for c in saavn_res:
        upsert(c, "jiosaavn")

    # 4. Attach YouTube videoId hints onto tracks that don't have local/Saavn yet (or as fallback!)
    for yt in yt_res:
        for existing in merged:
            if existing.get("is_local"):
                continue
            pts, artist_ok, _ = score_candidate(
                existing["title"], existing["artist"], existing.get("duration_s") or 0,
                yt["title"], "", yt["channel"], yt.get("duration_s") or 0
            )
            if artist_ok and pts >= 50:
                if not existing.get("yt_id") or pts > existing.get("_yt_score", -1):
                    existing["yt_id"] = yt["yt_id"]
                    existing["_yt_score"] = pts
                    if existing["source_hint"] in ("deezer", "itunes"):
                        existing["source_hint"] = "youtube"

    # Also add pure YouTube music videos if metadata APIs returned very few results
    if len(merged) < 5:
        for yt in yt_res:
            if _is_rejected_for_query(query_low, yt["title"], yt["channel"]):
                continue
            if any(e.get("yt_id") == yt["yt_id"] for e in merged):
                continue
            yt_t = clean_track_title(yt["title"])
            yt_a = yt["channel"].replace(" - Topic", "").strip()
            split_m = re.split(r'\s+[-–|]\s+', yt_t, maxsplit=1)
            if len(split_m) == 2:
                yt_a, yt_t = split_m[0].strip(), split_m[1].strip()
            cand_yt = {
                "id": f"yt_{yt['yt_id']}",
                "title": yt_t,
                "artist": yt_a,
                "album": "YouTube Music",
                "year": "2024",
                "duration": yt["duration"],
                "duration_s": round(float(yt.get("duration_s") or 0), 1),
                "cover": yt["cover"],
                "fallback": yt["cover"],
                "preview": "",
                "saavn_id": "",
                "yt_id": yt["yt_id"],
                "is_local": False,
                "instant": False,
                "source_hint": "youtube",
                "_sources": 1,
                "_dz_rank": 0,
            }
            if any(_match_track_tokens(e, cand_yt) for e in merged):
                continue
            merged.append(cand_yt)

    # 5. Score, sort, strip internal fields
    scored = []
    for e in merged:
        s = _rank_search_result(e, query_low, q_tokens)
        scored.append((s, e))
    scored.sort(key=lambda x: x[0], reverse=True)

    # Filter out deeply negative junk unless nothing else matched
    good = [e for s, e in scored if s > -80]
    if not good:
        good = [e for _, e in scored]

    clean_results = []
    for e in good[:limit]:
        clean_results.append({k: v for k, v in e.items() if not k.startswith('_')})

    payload = {
        "status": "success",
        "query": q,
        "cat": cat,
        "cached": False,
        "elapsed_ms": int((time.time() - t0) * 1000),
        "results": clean_results
    }
    with CACHE_LOCK:
        if len(SEARCH_CACHE) > 200:
            SEARCH_CACHE.clear()
        SEARCH_CACHE[cache_key] = {"data": payload, "expires_at": time.time() + SEARCH_CACHE_TTL}
    return payload

def resolve_saavn_stream_url(title, artist, duration_s=0.0, saavn_id=""):
    """Returns (stream_url, art_url, content_type, headers) or (None, None, None, None) without downloading."""
    if saavn_id:
        s_url, art_url, ctype, hdrs = resolve_saavn_by_id(saavn_id)
        if s_url:
            print(f"--> [Stream Tier 1] JioSaavn ID hit: {saavn_id}")
            return s_url, art_url, ctype, hdrs

    if not title or title == 'cancion' or not artist or artist == 'artista':
        return None, None, None, None
    c_title = clean_track_title(title)
    primary_artist = _primary_artist_name(artist)
    candidates = []
    for rc in [f"{c_title} {primary_artist}".strip(), f"{title} {artist}".strip(), strip_accents(f"{c_title} {primary_artist}").strip()]:
        if rc and rc not in candidates:
            candidates.append(rc)

    for term in candidates[:2]:
        api_url = f"https://www.jiosaavn.com/api.php?__call=search.getResults&q={urllib.parse.quote(term)}&_format=json&_marker=0&api_version=4&ctx=web6dot0&p=1&n=8"
        try:
            data = _http_json(api_url, headers=SAAVN_HEADERS, timeout=3.2)
            results = data.get('results', [])
            scored = []
            for item in results:
                parsed = _parse_saavn_item(item)
                pts, artist_ok, _ = score_candidate(title, artist, duration_s, parsed["title"], parsed["cand_artist"], '', parsed["duration_s"])
                if artist_ok and pts >= 50:
                    scored.append((pts, parsed))
            scored.sort(key=lambda x: x[0], reverse=True)
            for pts, parsed in scored:
                enc = parsed.get("enc_url")
                if not enc:
                    continue
                dec = decrypt_saavn_url(enc)
                if not dec:
                    continue
                stream_url = dec.replace('_96.mp4', '_160.mp4')
                print(f"--> [Stream Tier 1] JioSaavn hit (score={pts}): {parsed['title']} - {parsed['artist']}")
                return stream_url, parsed.get("cover", ""), 'audio/mp4', SAAVN_HEADERS
        except Exception as e:
            print(f"--> [Stream Tier 1] Error '{term}': {e}")
    return None, None, None, None

def _get_ytdlp_module():
    """Lazy-import yt_dlp once in-process to avoid 1-3s Python subprocess startup per song."""
    with CACHE_LOCK:
        if _YTDLP_STATE["loaded"]:
            return _YTDLP_STATE["module"]
    mod = None
    try:
        import yt_dlp
        mod = yt_dlp
    except Exception:
        mod = None
    with CACHE_LOCK:
        _YTDLP_STATE["loaded"] = True
        _YTDLP_STATE["module"] = mod
    return mod

def resolve_ytdlp_direct_url(winner_url, extra_args=None, cookies_path="", player_clients=None):
    """Resolves a direct playable audio URL using in-process yt_dlp (fast) with CLI fallback."""
    ydl_mod = _get_ytdlp_module()
    if ydl_mod is not None:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": "bestaudio[ext=m4a]/bestaudio[acodec*=aac]/bestaudio",
            "skip_download": True,
            "socket_timeout": 10,
            "retries": 1,
        }
        if cookies_path and os.path.exists(cookies_path):
            ydl_opts["cookiefile"] = cookies_path
        if player_clients:
            ydl_opts["extractor_args"] = {"youtube": {"player_client": list(player_clients)}}
        try:
            with ydl_mod.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(winner_url, download=False)
                if info and info.get("url"):
                    return info["url"]
                for fmt in reversed((info or {}).get("formats") or []):
                    if fmt.get("acodec") not in (None, "none") and fmt.get("url"):
                        return fmt["url"]
        except Exception as e:
            print(f"--> [Stream in-process yt_dlp] Error: {e}")

    cmd = ["yt-dlp", "--no-warnings", "--no-playlist", "-f", "bestaudio[ext=m4a]/bestaudio[acodec*=aac]/bestaudio", "-g"]
    if extra_args:
        cmd += list(extra_args)
    if cookies_path and os.path.exists(cookies_path):
        cmd += ["--cookies", cookies_path]
    cmd.append(winner_url)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore', timeout=14)
        for line in (res.stdout or "").splitlines():
            u = line.strip()
            if u.startswith("http"):
                return u
    except Exception as e:
        print(f"--> [Stream yt-dlp -g] Error: {e}")
    return None

def _active_cookies_path():
    cookies_path = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    if not cookies_path:
        default_cookies = os.path.join(BASE_DIR, "cookies.txt")
        if os.path.exists(default_cookies):
            cookies_path = default_cookies
    return cookies_path if (cookies_path and os.path.exists(cookies_path)) else ""

def _extract_yt_stream_entry(yt_url, cookies_path, now):
    yt_profiles = [
        (["--js-runtimes", "node,deno"], None),
        (["--js-runtimes", "node,deno", "--extractor-args", "youtube:player_client=visionos,android,tv_embedded"], ["visionos", "android", "tv_embedded"]),
    ]
    for cli_args, clients in yt_profiles:
        direct = resolve_ytdlp_direct_url(yt_url, extra_args=cli_args, cookies_path=cookies_path, player_clients=clients)
        if direct:
            ctype = "audio/webm" if "mime=audio%2Fwebm" in direct or "audio/webm" in direct else "audio/mp4"
            return {
                "type": "remote",
                "url": direct,
                "direct": False,
                "content_type": ctype,
                "headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                "source": "youtube_stream",
                "expires_at": now + STREAM_CACHE_TTL
            }
    return None

def resolve_stream_info(title, artist, duration_s=0.0, saavn_id="", yt_id=""):
    """
    Ultra-fast streaming-first resolver. Returns dict with either:
      - {"type": "local", "file_path": ..., "filename": ..., "source": "local"}
      - {"type": "remote", "url": ..., "direct": bool, "content_type": ..., "headers": ..., "source": ..., "cache_key": ...}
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

    # Fast Path 1: Explicit saavn_id hint from /api/search (0ms cache hit or ~0.2s song.getDetails)
    if saavn_id:
        s_url, _, s_ctype, s_headers = resolve_saavn_by_id(saavn_id)
        if s_url:
            entry = {
                "type": "remote",
                "url": s_url,
                "direct": True,
                "content_type": s_ctype or "audio/mp4",
                "headers": s_headers or {"User-Agent": "Mozilla/5.0"},
                "source": "jiosaavn_stream",
                "expires_at": now + STREAM_CACHE_TTL
            }
            return _store_stream_cache(key, entry)

    active_cookies = _active_cookies_path()

    # Fast Path 2: Explicit yt_id hint — race title-first JioSaavn CDN (~0.3s) vs yt_id extraction in parallel!
    if yt_id and re.match(r'^[A-Za-z0-9_-]{8,15}$', str(yt_id)):
        yt_url = f"https://www.youtube.com/watch?v={yt_id}"
        ex = ThreadPoolExecutor(max_workers=2)
        try:
            f_sv = ex.submit(resolve_saavn_stream_url, title, artist, duration_s)
            f_yt_ext = ex.submit(_extract_yt_stream_entry, yt_url, active_cookies, now)
            for fut in as_completed([f_sv, f_yt_ext], timeout=14.0):
                try:
                    res = fut.result()
                except Exception:
                    res = None
                if fut is f_sv and res and res[0]:
                    s_url, _, s_ctype, s_headers = res
                    entry = {
                        "type": "remote",
                        "url": s_url,
                        "direct": True,
                        "content_type": s_ctype or "audio/mp4",
                        "headers": s_headers or {"User-Agent": "Mozilla/5.0"},
                        "source": "jiosaavn_stream",
                        "expires_at": now + STREAM_CACHE_TTL
                    }
                    return _store_stream_cache(key, entry)
                if fut is f_yt_ext and res:
                    # Prefer JioSaavn briefly if still almost done; otherwise return YT immediately
                    if not f_sv.done():
                        try:
                            sv_res = f_sv.result(timeout=0.3)
                            if sv_res and sv_res[0]:
                                s_url, _, s_ctype, s_headers = sv_res
                                entry = {
                                    "type": "remote",
                                    "url": s_url,
                                    "direct": True,
                                    "content_type": s_ctype or "audio/mp4",
                                    "headers": s_headers or {"User-Agent": "Mozilla/5.0"},
                                    "source": "jiosaavn_stream",
                                    "expires_at": now + STREAM_CACHE_TTL
                                }
                                return _store_stream_cache(key, entry)
                        except Exception:
                            pass
                    return _store_stream_cache(key, res)
        except Exception:
            pass
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    # Fast Path 3: Parallel race between JioSaavn CDN search and YouTube Innertube HTTP search (~0.4s total!)
    yt_query = f"{clean_track_title(title)} {artist} official audio".strip()
    s_url = None
    s_ctype = None
    s_headers = None
    yt_hits = []
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_saavn = ex.submit(resolve_saavn_stream_url, title, artist, duration_s)
        f_yt = ex.submit(search_youtube_innertube, yt_query, 6, 4.0)
        try:
            s_url, _, s_ctype, s_headers = f_saavn.result(timeout=5.0)
        except Exception:
            s_url = None
        if s_url:
            entry = {
                "type": "remote",
                "url": s_url,
                "direct": True,
                "content_type": s_ctype or "audio/mp4",
                "headers": s_headers or {"User-Agent": "Mozilla/5.0"},
                "source": "jiosaavn_stream",
                "expires_at": now + STREAM_CACHE_TTL
            }
            return _store_stream_cache(key, entry)
        try:
            yt_hits = f_yt.result(timeout=4.5)
        except Exception:
            yt_hits = []

    # Score YouTube Innertube candidates strictly (no yt-dlp subprocess!)
    best_yt = None
    for yt in yt_hits:
        pts, artist_ok, reason = score_candidate(
            title, artist, duration_s,
            yt["title"], "", yt["channel"], yt.get("duration_s") or 0
        )
        print(f"    [yt-http cand] score={pts:4d} artist={artist_ok} dur={yt.get('duration_s',0):.0f}s reason={reason} | {yt['title']} ({yt['channel']})")
        if artist_ok and pts >= 50:
            if best_yt is None or pts > best_yt[0]:
                best_yt = (pts, yt["url"], yt["title"])

    if best_yt:
        print(f"--> [yt-http winner] score={best_yt[0]} | {best_yt[2]} -> {best_yt[1]}")
        yt_entry = _extract_yt_stream_entry(best_yt[1], active_cookies, now)
        if yt_entry:
            return _store_stream_cache(key, yt_entry)

    # Fast Path 4: SoundCloud fallback (scsearch5 scored strictly)
    sc_query = f"{clean_track_title(title)} {artist}".strip()
    sc_winner = search_and_pick_best_ytdlp(f"scsearch5:{sc_query}", title, artist, duration_s)
    if sc_winner:
        sc_direct = resolve_ytdlp_direct_url(sc_winner)
        if sc_direct:
            ctype = "audio/mpeg" if ".mp3" in sc_direct else "audio/mp4"
            entry = {
                "type": "remote",
                "url": sc_direct,
                "direct": False,
                "content_type": ctype,
                "headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                "source": "soundcloud_stream",
                "expires_at": now + STREAM_CACHE_TTL
            }
            return _store_stream_cache(key, entry)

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


def download_or_resolve_song(title="", artist="", query="", cover_url="", preview_url="", target_filename=None, duration_s=0.0, saavn_id="", yt_id=""):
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
    if not found_existing and saavn_id:
        s_url, art_from_id, _, s_hdrs = resolve_saavn_by_id(saavn_id)
        if s_url:
            for cand_url in [s_url.replace('_160.mp4', '_320.mp4'), s_url]:
                temp_file = target_m4a + ".tmp"
                try:
                    dl_req = urllib.request.Request(cand_url, headers=s_hdrs or SAAVN_HEADERS)
                    with urllib.request.urlopen(dl_req, timeout=20) as s_resp, open(temp_file, 'wb') as tf:
                        while True:
                            chunk = s_resp.read(65536)
                            if not chunk:
                                break
                            tf.write(chunk)
                    if is_valid_full_song(temp_file):
                        if os.path.exists(target_m4a):
                            try: os.remove(target_m4a)
                            except Exception: pass
                        os.rename(temp_file, target_m4a)
                        found_existing = target_m4a
                        resolved_art = art_from_id
                        print(f"--> [Tier 1: Saavn ID] ¡Éxito verificado!: {found_existing}")
                        break
                    else:
                        if os.path.exists(temp_file):
                            try: os.remove(temp_file)
                            except Exception: pass
                except Exception:
                    if os.path.exists(temp_file):
                        try: os.remove(temp_file)
                        except Exception: pass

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
    active_cookies = _active_cookies_path()

    # --- TIER 2 (Unified YouTube): hint or fast HTTP Innertube search -> fallback ytsearch5 ---
    if not found_existing:
        yt_query = f"{clean_track_title(title)} {artist} official audio".strip()
        yt_profiles = [
            ["--js-runtimes", "node,deno"],
            ["--js-runtimes", "node,deno", "--extractor-args", "youtube:player_client=visionos,android,tv_embedded"]
        ]
        winner_url = f"https://www.youtube.com/watch?v={yt_id}" if (yt_id and re.match(r'^[A-Za-z0-9_-]{8,15}$', str(yt_id))) else None
        if not winner_url:
            best_yt = None
            for yt in search_youtube_innertube(yt_query, 6, 4.0):
                pts, artist_ok, _ = score_candidate(title, artist, expected_dur, yt["title"], "", yt["channel"], yt.get("duration_s") or 0)
                if artist_ok and pts >= 50 and (best_yt is None or pts > best_yt[0]):
                    best_yt = (pts, yt["url"])
            if best_yt:
                winner_url = best_yt[1]
        if not winner_url:
            print(f"--> [Tier 2: YouTube] Evaluando ytsearch5 para '{yt_query}'...")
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

    def _serve_local_audio_file(self, filepath, filename, inline_disposition=False):
        filesize = os.path.getsize(filepath)
        range_header = self.headers.get('Range')
        ctype = 'audio/mpeg' if filename.lower().endswith('.mp3') else 'audio/mp4'
        if range_header:
            m = re.match(r'bytes=(\d+)-(\d*)', range_header)
            if m:
                start = int(m.group(1))
                if start >= filesize:
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{filesize}')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()
                    return
                end = min(int(m.group(2)), filesize - 1) if m.group(2) else filesize - 1
                if end < start:
                    end = filesize - 1
                length = end - start + 1
                self.send_response(206)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Range', f'bytes {start}-{end}/{filesize}')
                self.send_header('Content-Length', str(length))
                self.send_header('Accept-Ranges', 'bytes')
                if inline_disposition:
                    self.send_header('Content-Disposition', f'inline; filename="{filename}"')
                self.send_header('Cache-Control', 'public, max-age=86400')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                try:
                    remaining = length
                    with open(filepath, 'rb') as f:
                        f.seek(start)
                        while remaining > 0:
                            chunk = f.read(min(65536, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                except (ConnectionResetError, BrokenPipeError):
                    pass
                return

        self.send_response(200)
        self.send_header('Content-Type', ctype)
        if inline_disposition:
            self.send_header('Content-Disposition', f'inline; filename="{filename}"')
        self.send_header('Content-Length', str(filesize))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', 'public, max-age=86400')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        try:
            with open(filepath, 'rb') as f:
                self.copyfile(f, self.wfile)
        except (ConnectionResetError, BrokenPipeError):
            pass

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

        if path == '/api/search':
            qs = urllib.parse.parse_qs(parsed.query)
            q = (qs.get('q', [''])[0] or '').strip()
            cat = (qs.get('cat', ['canciones'])[0] or 'canciones').strip().lower()
            try:
                limit = min(30, max(5, int(qs.get('limit', ['20'])[0])))
            except ValueError:
                limit = 20
            if not q:
                self.send_json({"status": "success", "query": "", "cat": cat, "results": []})
                return
            try:
                data = unified_search(q, cat=cat, limit=limit)
                self.send_json(data)
            except Exception as e:
                traceback.print_exc()
                self.send_json({"status": "error", "message": str(e), "results": []}, status=500)
            return

        if path == '/api/stream':
            qs = urllib.parse.parse_qs(parsed.query)
            cache_id = (qs.get('key', [''])[0] or '').strip()
            title = (qs.get('title', [''])[0] or '').strip()
            artist = (qs.get('artist', [''])[0] or '').strip()
            dur_s = parse_duration_seconds(qs.get('duration_s', ['0'])[0])
            saavn_id = (qs.get('saavn_id', [''])[0] or '').strip()
            yt_id = (qs.get('yt_id', [''])[0] or '').strip()

            info = None
            if cache_id:
                now = time.time()
                with FILE_LOCK:
                    c = STREAM_CACHE.get(f"id:{cache_id}")
                    if c and c.get("expires_at", 0) > now:
                        info = c

            if not info:
                if not title:
                    self.send_json({"status": "error", "message": "Falta el título o key expirada"}, status=400 if not cache_id else 404)
                    return
                info = resolve_stream_info(title, artist, dur_s, saavn_id=saavn_id, yt_id=yt_id)

            if not info:
                self.send_json({
                    "status": "error",
                    "code": "no_exact_match",
                    "message": "No se encontró el audio exacto"
                }, status=404)
                return

            if info.get("type") == "local":
                self._serve_local_audio_file(info["file_path"], info["filename"], inline_disposition=False)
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
                # Invalidate BOTH title|artist and id:{cache_key} entries if upstream URL expired
                t_key = make_stream_cache_key(title, artist) if title else ""
                c_key = info.get("cache_key") or cache_id
                with FILE_LOCK:
                    if t_key:
                        STREAM_CACHE.pop(t_key, None)
                    if c_key:
                        STREAM_CACHE.pop(f"id:{c_key}", None)
                try:
                    self.send_json({"status": "error", "message": "Stream no disponible"}, status=502)
                except Exception:
                    pass
            return

        if path.startswith('/api/audio/'):
            filename = os.path.basename(urllib.parse.unquote(path[len('/api/audio/'):]))
            if not filename:
                self.send_error(404, "File not found")
                return
            songs_root = os.path.realpath(SONGS_DIR)
            filepath = os.path.realpath(os.path.join(SONGS_DIR, filename))
            if not filepath.startswith(songs_root + os.sep):
                self.send_error(403, "Forbidden")
                return
            if not os.path.exists(filepath):
                clean_target = filename.lower().replace('.m4a', '').replace('.mp3', '')
                for f in os.listdir(SONGS_DIR):
                    if f.lower() == filename.lower() or clean_target in f.lower() or f.lower().replace('.m4a', '') in clean_target:
                        cand_path = os.path.realpath(os.path.join(SONGS_DIR, f))
                        if cand_path.startswith(songs_root + os.sep):
                            filepath = cand_path
                            filename = f
                            break

            if os.path.exists(filepath) and os.path.isfile(filepath):
                self._serve_local_audio_file(filepath, filename, inline_disposition=True)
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
                t0 = time.time()
                params = json.loads(raw_body) if raw_body.strip() else {}
                title = (params.get('title') or '').strip()
                artist = (params.get('artist') or '').strip()
                dur_s = parse_duration_seconds(params.get('duration_s', 0))
                saavn_id = (params.get('saavn_id') or '').strip()
                yt_id = (params.get('yt_id') or '').strip()
                if not title:
                    self.send_json({"status": "error", "message": "Falta el título"}, status=400)
                    return
                info = resolve_stream_info(title, artist, dur_s, saavn_id=saavn_id, yt_id=yt_id)
                if not info:
                    self.send_json({
                        "status": "error",
                        "code": "no_exact_match",
                        "message": "No se encontró el audio exacto"
                    }, status=404)
                    return
                elapsed_ms = int((time.time() - t0) * 1000)
                if info.get("type") == "local":
                    stream_url = f"/api/audio/{urllib.parse.quote(info['filename'])}"
                    self.send_json({
                        "status": "success",
                        "source": "local",
                        "direct": False,
                        "stream_url": stream_url,
                        "proxy_url": stream_url,
                        "elapsed_ms": elapsed_ms
                    })
                    return
                cache_key = info.get("cache_key") or ""
                fallback_qs = {"title": title, "artist": artist, "duration_s": int(dur_s)}
                if cache_key:
                    fallback_qs["key"] = cache_key
                proxy_url = f"/api/stream?{urllib.parse.urlencode(fallback_qs)}"
                is_direct = bool(info.get("direct") and info.get("url"))
                stream_url = info["url"] if is_direct else proxy_url
                self.send_json({
                    "status": "success",
                    "source": info.get("source", "stream"),
                    "direct": is_direct,
                    "stream_url": stream_url,
                    "proxy_url": proxy_url,
                    "elapsed_ms": elapsed_ms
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
                    duration_s=params.get('duration_s', 0),
                    saavn_id=params.get('saavn_id', ''),
                    yt_id=params.get('yt_id', '')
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

