"""
pocketfm_api.py
───────────────
PocketFM API client — talks to the **real** internal API that pocketfm.com's
own website (Next.js, App Router) uses for search and episode listing.

Fixes applied:
1. UTF-8 encoding forced on RSC responses (fixes mojibake titles like "ร ยคลกร...")
2. Dynamic chunk resolution (fixes empty search results after PocketFM redeploy)
3. Simplified search_multi (removes duplicate/slow variants)
4. Added get_episode_info() — detects DRM-protected episodes (does NOT bypass DRM)
"""

import http.cookiejar
import json
import logging
import os
import re
import subprocess
import random
import string
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import quote
import licensefix
import requests

logger = logging.getLogger(__name__)

# ── Base URL ───────────────────────────────────────────────────────────────
_BASE_WEB = "https://pocketfm.com"

# ── Captured Next.js Server Action hashes (pocketfm.com build) ──────────────
_ACTION_SEARCH = os.environ.get("PFM_ACTION_SEARCH", "408978df9ec2be478467a61e5211d591d404284654")
_ACTION_EPISODES = os.environ.get("PFM_ACTION_EPISODES", "40fcf5bff259b98f5b39b1cba3bff405dc326aa82f")
_ACTION_EPISODE_DETAIL = os.environ.get("PFM_ACTION_EPISODE_DETAIL", "401e43ce787a78fcc842aa5c09458cd137942d78a6")
_ACTION_LICENSE = "401e43ce787a78fcc842aa5c09458cd137942d78a6"

# ── Headers mimicking a real desktop browser hitting pocketfm.com ───────────
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept": "text/x-component",
    "Content-Type": "text/plain;charset=UTF-8",
    "Origin": "https://pocketfm.com",
}

_session = requests.Session()
_session.headers.update(_HEADERS)


# ─────────────────────────────────────────────────────────────────────────────
# Cookies
# ─────────────────────────────────────────────────────────────────────────────
def load_cookies_file(path: str) -> int:
    try:
        jar = http.cookiejar.MozillaCookieJar()
        jar.load(path, ignore_discard=True, ignore_expires=True)
        _session.cookies.update(jar)
        count = len(list(jar))
        if count:
            logger.info(f"Loaded {count} cookies from Netscape-format {path}")
            return count
    except Exception:
        pass
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        count = _load_cookie_header_string(raw)
        if count:
            logger.info(f"Loaded {count} cookies from raw cookie string in {path}")
        return count
    except Exception as e:
        logger.error(f"load_cookies_file failed for {path}: {e}")
        return 0


def load_cookie_string(raw: str) -> int:
    return _load_cookie_header_string(raw)


def _load_cookie_header_string(raw: str) -> int:
    count = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for pair in line.split(";"):
            pair = pair.strip()
            if "=" not in pair:
                continue
            name, _, value = pair.partition("=")
            name, value = name.strip(), value.strip()
            if name:
                _session.cookies.set(name, value, domain="pocketfm.com")
                count += 1
    return count


def cookie_header_for(domain_hint: str = "") -> str:
    parts = [f"{c.name}={c.value}" for c in _session.cookies]
    return "; ".join(parts)


def has_cookies() -> bool:
    return len(_session.cookies) > 0


def cookie_count() -> int:
    return len(_session.cookies)


# ─────────────────────────────────────────────────────────────────────────────
# Next.js router-state-tree builders
# ─────────────────────────────────────────────────────────────────────────────
def _encode_tree(tree) -> str:
    return quote(json.dumps(tree, separators=(",", ":")), safe="!~*'()")


def _router_tree_home() -> str:
    tree = ["", {"children": ["(home)", {"children": ["__PAGE__", {}, None, None, 4096]},
                               None, None, 4096]}, None, None, 4112]
    return _encode_tree(tree)


def _router_tree(episode_id: str) -> str:
    return (
        "%5B%22%22%2C%7B%22children%22%3A%5B%22(show-episode)%22%2C%7B%22children%22%3A%5B%22episode%22%2C"
        "%7B%22children%22%3A%5B%5B%22id%22%2C%22" + episode_id + "%22%2C%22d%22%2Cnull%5D%2C"
        "%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%2C162%5D%7D%2Cnull%2Cnull%2C98%5D%7D"
        "%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2Cnull%2C8274%5D"
    )

def _router_tree_show(show_id: str) -> str:
    tree = ["", {"children": ["(show-episode)", {"children": ["show", {"children": [
        ["slug", show_id, "c", None],
        {"children": ["__PAGE__", {}, None, None, 4096]}, None, None, 4096
    ]}, None, None, 4096]}, None, None, 4096]}, None, None, 4112]
    return _encode_tree(tree)


def _router_tree_episode(episode_id: str) -> str:
    tree = ["", {"children": ["(show-episode)", {"children": ["episode", {"children": [
        ["id", episode_id, "d", None],
        {"children": ["__PAGE__", {}, None, None, 162]}, None, None, 98
    ]}, None, None, 98]}, None, None, 98]}, None, None, 8274]
    return _encode_tree(tree)


# ─────────────────────────────────────────────────────────────────────────────
# RSC ("Flight") stream parsing
# ─────────────────────────────────────────────────────────────────────────────
_CHUNK_RE = re.compile(r"^([0-9a-fA-F]+):(.*)$")


def _parse_rsc_stream(text: str) -> dict:
    chunks = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _CHUNK_RE.match(line)
        if not m:
            continue
        idx, payload = m.group(1), m.group(2)
        try:
            chunks[idx] = json.loads(payload)
        except (json.JSONDecodeError, ValueError):
            chunks[idx] = payload
    return chunks


def _resolve_chunk_data(chunks: dict, expect_type=None):
    """
    Dynamically resolve which chunk holds the actual data.
    Chunk "0" contains metadata like {"a": "$@1"} → data is in chunk "1".
    Falls back to scanning all chunks for a matching type.
    """
    meta = chunks.get("0")
    if isinstance(meta, dict) and str(meta.get("a", "")).startswith("$@"):
        data_idx = meta["a"][2:]
        data = chunks.get(data_idx)
        if data is not None and (expect_type is None or isinstance(data, expect_type)):
            return data
    # Fallback: scan all chunks
    for v in chunks.values():
        if expect_type is not None and not isinstance(v, expect_type):
            continue
        if expect_type is None or (expect_type is list and v) or (expect_type is dict and v):
            return v
    return None


def _rsc_post(path: str, action: str, router_state_tree: str, payload: list, referer: str,
              extra_headers: Optional[dict] = None, cookies: Optional[dict] = None) -> dict:
    """POST a Next.js Server Action call. Encoding forced to UTF-8."""
    url = f"{_BASE_WEB}{path}"
    headers = {
        "next-action": action,
        "next-router-state-tree": router_state_tree,
        "Referer": referer,
    }
    if extra_headers:
        headers.update(extra_headers)
    body = json.dumps(payload, separators=(",", ":"))

    for attempt in range(3):
        try:
            r = _session.post(url, headers=headers, data=body, timeout=20, cookies=cookies)
            r.raise_for_status()
            r.encoding = "utf-8"   # ✅ FIX: force UTF-8
            logger.info(f"API Response for {path}: {r.text[:1000]}") 
            return _parse_rsc_stream(r.text)
        except requests.exceptions.HTTPError as e:
            logger.warning(f"POST {url} → HTTP {e.response.status_code} (attempt {attempt+1})")
            if e.response.status_code in (401, 403, 404):
                break
        except Exception as e:
            logger.warning(f"POST {url} error (attempt {attempt+1}): {e}")
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    return {}


def _rsc_get(path: str, router_state_tree: str, referer: str) -> dict:
    """GET a page the way Next.js client navigation does. Encoding forced to UTF-8."""
    rnd = "".join(random.choice(string.ascii_letters + string.digits) for _ in range(16))
    url = f"{_BASE_WEB}{path}?_rsc={rnd}"
    headers = {
        "Accept": "*/*",
        "rsc": "1",
        "next-router-state-tree": router_state_tree,
        "next-url": "/",
        "Referer": referer,
    }
    for attempt in range(3):
        try:
            r = _session.get(url, headers=headers, timeout=25)
            r.raise_for_status()
            r.encoding = "utf-8"   # ✅ FIX: force UTF-8
            logger.info(f"API Response for {path}: {r.text[:1000]}") 
            return _parse_rsc_stream(r.text)
        except requests.exceptions.HTTPError as e:
            logger.warning(f"GET {url} → HTTP {e.response.status_code} (attempt {attempt+1})")
            if e.response.status_code in (401, 403, 404):
                break
        except Exception as e:
            logger.warning(f"GET {url} error (attempt {attempt+1}): {e}")
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    return {}


def _find_show_dict(node) -> Optional[dict]:
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            st = cur.get("stories")
            if isinstance(st, list) and st and isinstance(st[0], dict) and st[0].get("story_id"):
                return cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None



_LANG_ISO = {
    "hindi": "hi", "english": "en", "tamil": "ta", "telugu": "te", "bengali": "bn",
    "marathi": "mr", "gujarati": "gu", "punjabi": "pa", "malayalam": "ml", "kannada": "kn",
}

def _lang_hint(lang: Optional[str]):
    iso = _LANG_ISO.get((lang or "").lower())
    if not iso:
        iso = "hi"
        
    headers = {"Accept-Language": f"{iso}-IN,{iso};q=0.9,en;q=0.1"}
    cookies = {
        "language": lang or "hindi", 
        "locale": "IN",
        "NEXT_LOCALE": iso
    }
    return headers, cookies

def search_shows(query: str, lang: Optional[str] = None) -> list:
    headers, cookies = _lang_hint(lang)
    chunks = _rsc_post(
        "/",
        _ACTION_SEARCH,
        _router_tree_home(),
        [{"queryString": query}],
        referer=f"{_BASE_WEB}/",
        extra_headers=headers,
        cookies=cookies,
    )
    data = _resolve_chunk_data(chunks, expect_type=list)
    logger.info(f"API Response for search show: {data}") 
    if isinstance(data, list):
        return data
    for v in chunks.values():
        if isinstance(v, list) and v and isinstance(v[0], dict) and v[0].get("entity_id"):
            return v
    return []

def search_multi(query: str, lang: Optional[str] = None) -> list:
    query = (query or "").strip()
    if not query:
        return []
    
    results = search_shows(query, lang)
    
    if lang == "hindi" or lang is None:
        hi_results = search_shows(query, "hindi")
        seen = set()
        merged = []
        for item in (results + hi_results):
            if isinstance(item, dict) and item.get("entity_id"):
                eid = item["entity_id"]
                if eid not in seen:
                    seen.add(eid)
                    merged.append(item)
        return merged
        
    return results


# ────────────────────────────────────────────────────────────────────────────
# SHOW DETAILS
# ────────────────────────────────────────────────────────────────────────────
def get_show_details(show_id: str) -> dict:
    return {}


# ────────────────────────────────────────────────────────────────────────────
# EPISODE LIST
# ────────────────────────────────────────────────────────────────────────────
def get_episodes(show_id: str, curr_ptr: int = 0, page_size: int = 50) -> dict:
    chunks = _rsc_post(
        f"/show/{show_id}",
        _ACTION_EPISODES,
        _router_tree_show(show_id),
        [{"showId": show_id, "campaignName": "", "currPtr": curr_ptr, "pageSize": page_size}],
        referer=f"{_BASE_WEB}/show/{show_id}",
    )
    # ✅ FIX: dynamic chunk resolution
    data = _resolve_chunk_data(chunks, expect_type=dict)
    if isinstance(data, dict):
        return data.get("result") or {}
    return {}


def _find_key(obj, key):
    """Nested dict/list me key recursively dhundhta hai."""
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        for v in obj.values():
            found = _find_key(v, key)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_key(v, key)
            if found:
                return found
    return None

def get_license_url(episode_id: str, show_id: str) -> Optional[str]:
    path = f"/episode/{episode_id}"
    res = _rsc_post(
        path=path,
        action=_ACTION_LICENSE,
        router_state_tree=_router_tree(episode_id),
        payload=[{"isFairplay": False, "showId": show_id}],
        referer=f"{_BASE_WEB}{path}",
        extra_headers={
            "accept": "text/x-component",
            "content-type": "text/plain;charset=UTF-8",
            "origin": _BASE_WEB,
            "x-deployment-id": "c9c6b9e",
        },
    )
    return _find_key(res, "license_url")

def get_show_page(show_id: str) -> dict:
    chunks = _rsc_get(f"/show/{show_id}", _router_tree_show(show_id), f"{_BASE_WEB}/show/{show_id}")
    for value in chunks.values():
        found = _find_show_dict(value)
        if found:
            return found
    return {}


def _merge_urls(dst: list, src: list) -> None:
    by_id = {e["id"]: e for e in src}
    for ep in dst:
        other = by_id.get(ep["id"])
        if not other:
            continue
        for key, value in other["urls"].items():
            if value and not ep["urls"].get(key):
                ep["urls"][key] = value
        ep["media_url"] = ep["urls"].get("media_url", "")
        ep["hls_url"] = ep["urls"].get("hls_url", "")
        if not ep.get("duration") and other.get("duration"):
            ep["duration"] = other["duration"]


def fetch_episode_page(show_id: str, ptr: int = 0, page_size: int = 50) -> dict:
    raw = get_episodes(show_id, ptr, page_size) or {}
    episodes = parse_episodes(raw)

    page = {}
    if ptr == 0 or not episodes:
        page = get_show_page(show_id) if ptr == 0 else {}
        if page:
            page_eps = parse_episodes(page)
            if not episodes:
                raw, episodes = page, page_eps
            else:
                _merge_urls(episodes, page_eps)

    def _int(*values):
        for v in values:
            try:
                if v not in (None, "", False) and int(v) >= 0:
                    return int(v)
            except (TypeError, ValueError):
                continue
        return 0

    total = _int(raw.get("episodes_count"), raw.get("tab_count"), page.get("episodes_count"), page.get("tab_count"))
    next_ptr = raw.get("next_ptr")
    try:
        next_ptr = int(next_ptr)
    except (TypeError, ValueError):
        next_ptr = None
    if next_ptr is not None and next_ptr < 0:
        next_ptr = None
    return {
        "title": raw.get("show_title") or page.get("show_title") or "",
        "total": total,
        "episodes": episodes,
        "next_ptr": next_ptr,
        "language": raw.get("language") or page.get("language") or "",
        "description": raw.get("show_desc_en") or page.get("show_desc_en") or "",
    }


def refresh_episode_urls(show_id: str, idx: int, ep: dict) -> bool:
    try:
        page = fetch_episode_page(show_id, max(0, idx), 5)
    except Exception as e:
        logger.warning(f"refresh_episode_urls failed: {e}")
        return False
    fresh = next((e for e in page["episodes"] if e["id"] == ep["id"]), None)
    if not fresh:
        return False
    before = {k: v for k, v in ep["urls"].items() if v}
    _merge_urls([ep], [fresh])
    return {k: v for k, v in ep["urls"].items() if v} != before


# ────────────────────────────────────────────────────────────────────────────
# EPISODE DETAIL (DRM detection only — does NOT bypass DRM)
# ────────────────────────────────────────────────────────────────────────────
def get_episode_info(episode_id: str, show_id: str) -> dict:
    """
    Fetch episode playback metadata.
    
    Returns:
        DRM episode: {"status": 1, "message": "License URL", "license_url": "...", "expiry": ...}
        Free episode: {"status": 1, "message": "...", "video_url": "...", "media_url": "...", ...}
        Error: {}
    
    NOTE: This only DETECTS DRM. It does NOT decrypt or bypass DRM.
    """
    chunks = _rsc_post(
        f"/episode/{episode_id}",
        _ACTION_EPISODE_DETAIL,
        _router_tree_episode(episode_id),
        [{"isFairplay": False, "showId": show_id}],
        referer=f"{_BASE_WEB}/episode/{episode_id}",
    )
    data = _resolve_chunk_data(chunks, expect_type=dict)
    logger.info(f"API Response: {data}") 
    return data if isinstance(data, dict) else {}

_ACTION_STORY_DETAIL = os.environ.get(
    "PFM_ACTION_STORY_DETAIL",
    "409e8bd890bda1a316d6583a7a531c04043ead5832"
)

def get_story_details(episode_id: str) -> dict:
    """
    Episode ki individual details fetch karta hai.
    Fallback ke liye use hoga jab list page se URLs na milein.
    """
    path = f"/episode/{episode_id}"
    tree = "%5B%22%22%2C%7B%22children%22%3A%5B%22episode%22%2C%7B%22children%22%3A%5B%5B%22id%22%2C%22" + episode_id + "%22%2C%22d%22%2Cnull%5D%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%2C162%5D%7D%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2Cnull%2C8274%5D"
    
    chunks = _rsc_post(
        path=path,
        action=_ACTION_STORY_DETAIL,
        router_state_tree=tree,
        payload=[{"episodeId": episode_id, "campaignName": "", "entityId": "", "entityType": ""}],
        referer=f"{_BASE_WEB}{path}",
        extra_headers={
            "accept": "text/x-component",
            "content-type": "text/plain;charset=UTF-8",
            "origin": _BASE_WEB,
        },
    )
    
    # Data chunk "1" me hota hai
    data = _resolve_chunk_data(chunks, expect_type=dict)
    if isinstance(data, dict) and data.get("result"):
        return data["result"][0]
    return {}


def is_drm_protected(episode_id: str, show_id: str) -> bool:
    """Convenience: True if episode is DRM-protected."""
    info = get_episode_info(episode_id, show_id)
    logger.info(f"API Response {info.text}") 
    return info.get("message") == "License URL" or bool(info.get("license_url"))


# ────────────────────────────────────────────────────────────────────────────
# DOWNLOAD
# ────────────────────────────────────────────────────────────────────────────
_CDN_REFERER = "https://pocketfm.com/"


def _cdn_headers() -> dict:
    h = {
        "User-Agent": _HEADERS["User-Agent"],
        "Accept": "*/*",
        "Referer": _CDN_REFERER,
        "Origin": "https://pocketfm.com",
    }
    cookie_hdr = cookie_header_for()
    if cookie_hdr:
        h["Cookie"] = cookie_hdr
    return h


def _download_direct(stream_url: str, dest_path: str) -> bool:
    dl_headers = {"Accept": "*/*", "Range": "bytes=0-", "Referer": _CDN_REFERER}
    with _session.get(
        stream_url, headers=dl_headers, stream=True, timeout=120, allow_redirects=True
    ) as r:
        r.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)
    return True


def _ffmpeg_audio(stream_url: str, dest_path: str, timeout: int = 1200) -> bool:
    headers = "".join(f"{k}: {v}\r\n" for k, v in _cdn_headers().items())
    cmd = [
        "ffmpeg", "-y",
        "-headers", headers,
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_on_network_error", "1",
        "-reconnect_delay_max", "5",
        "-i", stream_url,
        "-vn",
        "-map", "0:a:0?",
        "-acodec", "libmp3lame",
        "-q:a", "2",
        "-loglevel", "error",
        dest_path,
    ]
    last_err = ""
    for attempt in range(2):
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            last_err = "ffmpeg timed out"
            break
        if proc.returncode == 0 and os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
            return True
        last_err = proc.stderr.decode(errors="ignore")[:500]
        if attempt == 0:
            time.sleep(2)
    logger.error(f"ffmpeg failed [{stream_url[:70]}]: {last_err}")
    return False


def _download_hls(stream_url: str, dest_path: str) -> bool:
    return _ffmpeg_audio(stream_url, dest_path)


def tag_audio(file_path: str, title: str, artist: str, album: str, cover_url: str = "") -> None:
    try:
        from mutagen.id3 import ID3, ID3NoHeaderError, TIT2, TPE1, TALB, APIC
    except ImportError:
        logger.warning("mutagen not installed — skipping audio tagging")
        return
    try:
        try:
            tags = ID3(file_path)
        except ID3NoHeaderError:
            tags = ID3()
        tags["TIT2"] = TIT2(encoding=3, text=title)
        tags["TPE1"] = TPE1(encoding=3, text=artist)
        tags["TALB"] = TALB(encoding=3, text=album)
        if cover_url:
            try:
                img = _session.get(cover_url, timeout=15).content
                tags["APIC"] = APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=img)
            except Exception as e:
                logger.warning(f"tag_audio: cover fetch failed: {e}")
        tags.save(file_path)
    except Exception as e:
        logger.warning(f"tag_audio failed: {e}")


def download_audio(stream_url: str, dest_path: str) -> bool:
    try:
        low = stream_url.lower().split("?")[0]
        streamed = low.endswith(".m3u8") or low.endswith(".mpd") or ".m3u8" in low or ".mpd" in low
        ok = _download_hls(stream_url, dest_path) if streamed else _download_direct(stream_url, dest_path)
        return ok and os.path.exists(dest_path) and os.path.getsize(dest_path) > 0
    except Exception as e:
        logger.error(f"download_audio failed [{stream_url}]: {e}")
        return False


_PLACEHOLDER_MARKERS = ("mock",)
_DRM_MANIFEST_MARKERS = ("<contentprotection", "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",
                         "9a04f079-9840-4286-ab92-e65be0885f95", "skd://",
                         "com.apple.streamingkeydelivery", "method=sample-aes")


def shared_urls(episodes) -> set:
    seen, shared = {}, set()
    eps = list(episodes or [])
    if len(eps) < 3:
        return shared
    for ep in eps:
        for key in ("media_url", "video_url", "hls_url"):
            u = (ep.get("urls") or {}).get(key) or ""
            if u:
                seen[u] = seen.get(u, 0) + 1
    for u, n in seen.items():
        if n >= 2:
            shared.add(u)
    return shared


def stream_candidates(ep: dict, shared=()) -> list:
    urls = ep.get("urls") or {}
    if not urls:
        urls = {"media_url": ep.get("media_url", ""), "hls_url": ep.get("hls_url", "")}
    shared = set(shared or ())

    order = ["video_url", "media_url", "hls_url", "share_media_url",
             "media_url_enc_std", "media_url_enc", "media_url_enc_fairplay"]
    primary, last = [], []
    seen = set()
    for key in order:
        u = (urls.get(key) or "").strip()
        if not u or u in seen:
            continue
        seen.add(u)
        if any(m in u.lower() for m in _PLACEHOLDER_MARKERS):
            continue
        (last if u in shared else primary).append((u, key))
    return primary + last


def _manifest_text(url: str) -> tuple:
    try:
        r = _session.get(url, headers=_cdn_headers(), timeout=25)
        return r.status_code, (r.text if r.status_code == 200 else "")
    except Exception as e:
        logger.warning(f"manifest fetch failed [{url[:70]}]: {e}")
        return 0, ""


def probe_duration(path: str) -> Optional[float]:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, timeout=60,
        )
        return float(out.stdout.decode().strip())
    except Exception:
        return None


def _silent_remove(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass

def download_episode_audio(show_id, ep: dict, dest_path: str, shared=()) -> tuple:
    logger.info(f"Downloading EP ID: {ep.get('id')}, Title: {ep.get('title')}")
    logger.info(f"URLs available: {ep.get('urls')}")
    episode_id = ep.get("id", "Unknown")
    candidates = stream_candidates(ep, shared)
    if not candidates:
        logger.info(f"No URLs in list page for {ep.get('id')}, trying fallback get_story_details...")
        story_data = get_story_details(ep["id"])
        if story_data:
            fallback_url = story_data.get("media_url_enc", "")
            if fallback_url:
                logger.info(f"Fallback URL found: {fallback_url}")
                candidates.append((fallback_url, "media_url_enc_fallback"))
                
    if not candidates:
        return False, "none", ""

    expected = float(ep.get("duration") or 0)
    saw_drm = False

    for url, label in candidates:
        low = url.lower().split("?")[0]
        is_hls = low.endswith(".m3u8")
        is_dash = low.endswith(".mpd")
        ok = False

        try:
            # 1. Custom URL-based download
            if is_dash:
                saw_drm = True
                logger.info(f"[{label}] FairPlay DRM")
                mpd_url = url
                logger.info(f"URL DRM protected: {mpd_url}")
                license_url = get_license_url(episode_id, show_id)
                print(f"licenseurl: {license_url}")
                logger.info(f"URL DRM protected keys: {license_url}")
                keys_list = licensefix.get_drm_keys(license_url, mpd_url)
                print(f"key_list: {keys_list}")
                logger.info(f"URL DRM protected keys: {keys_list}")
                ok = licensefix.download_drm_audio(dest_path, mpd_url, keys_list)

            # 2. HLS download
            if not ok and is_hls:
                
                ok = _ffmpeg_audio(url, dest_path)

            # 3. Direct download fallback
            if not ok:
                _silent_remove(dest_path)
                ok = _download_direct(url, dest_path)

        except Exception as e:
            logger.warning(f"[{label}] Download error: {e}")
            _silent_remove(dest_path)
            continue

        # 4. Validate downloaded file
        if not ok or not os.path.exists(dest_path) or os.path.getsize(dest_path) < 2048:
            _silent_remove(dest_path)
            continue

        # 5. Validate duration
        got = probe_duration(dest_path)

        if expected > 20 and got:
            ratio = got / expected
            if not 0.6 <= ratio <= 1.4:
                logger.info(f"[{label}] Invalid duration: {got:.0f}s")
                _silent_remove(dest_path)
                continue

        return True, "", label

    return False, "drm" if saw_drm else "failed", ""
    

def shrink_to_limit(path: str, limit_mb: float = 49.0) -> bool:
    if os.path.getsize(path) <= limit_mb * 1024 * 1024:
        return True
    for bitrate, channels in (("96k", "2"), ("64k", "1"), ("40k", "1"), ("24k", "1")):
        tmp = path + ".small.mp3"
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", path, "-vn", "-ac", channels, "-b:a", bitrate,
             "-loglevel", "error", tmp],
            capture_output=True, timeout=1800,
        )
        if proc.returncode == 0 and os.path.exists(tmp):
            os.replace(tmp, path)
            if os.path.getsize(path) <= limit_mb * 1024 * 1024:
                return True
        else:
            _silent_remove(tmp)
            break
    return os.path.getsize(path) <= limit_mb * 1024 * 1024


# ────────────────────────────────────────────────────────────────────────────
# LANGUAGE DETECTION
# ────────────────────────────────────────────────────────────────────────────
_LANG_TAG_RE = re.compile(r"\(([a-zA-Z]+)\)\s*$")

_LANG_TAG_MAP = {
    "hindi": "hindi", "english": "english", "tamil": "tamil",
    "telugu": "telugu", "bengali": "bengali", "marathi": "marathi",
    "gujarati": "gujarati", "punjabi": "punjabi", "malayalam": "malayalam",
    "kannada": "kannada",
}

_SCRIPT_RANGES = [
    (0x0900, 0x097F, "hindi"),
    (0x0B80, 0x0BFF, "tamil"),
    (0x0C00, 0x0C7F, "telugu"),
    (0x0980, 0x09FF, "bengali"),
    (0x0A80, 0x0AFF, "gujarati"),
    (0x0A00, 0x0A7F, "punjabi"),
    (0x0D00, 0x0D7F, "malayalam"),
    (0x0C80, 0x0CFF, "kannada"),
]


def _script_lang(text: str) -> Optional[str]:
    for ch in text:
        cp = ord(ch)
        for lo, hi, lang in _SCRIPT_RANGES:
            if lo <= cp <= hi:
                return lang
    return None


def detect_language(title: str) -> str:
    if not title:
        return "hindi"
    m = _LANG_TAG_RE.search(title.strip())
    if m and m.group(1).lower() in _LANG_TAG_MAP:
        return _LANG_TAG_MAP[m.group(1).lower()]
    return _script_lang(title) or "hindi"


_LANG_TAG_ANY_RE = re.compile(r"\(([a-zA-Z]+)\)")


def guess_language(title: str) -> Optional[str]:
    if not title:
        return None
    tags = [m.lower() for m in _LANG_TAG_ANY_RE.findall(title)]
    for tag in reversed(tags):
        if tag in _LANG_TAG_MAP:
            return _LANG_TAG_MAP[tag]
    return _script_lang(title)


def query_language(query: str) -> Optional[str]:
    if not query:
        return None
    return _script_lang(query)


# ────────────────────────────────────────────────────────────────────────────
# SHOW ID / URL PARSING
# ────────────────────────────────────────────────────────────────────────────
_SHOW_ID_RE = re.compile(r"\b([0-9a-fA-F]{40})\b")


def extract_show_id(text: str) -> Optional[str]:
    if not text:
        return None
    m = _SHOW_ID_RE.search(text.strip())
    return m.group(1) if m else None


# ────────────────────────────────────────────────────────────────────────────
# PARSE HELPERS
# ────────────────────────────────────────────────────────────────────────────
def parse_search_results(raw: list) -> list[dict]:
    items = raw if isinstance(raw, list) else []
    results = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("entity_type") and item.get("entity_type") != "show":
            continue

        show_id = item.get("entity_id") or item.get("show_id") or item.get("id") or ""
        if not show_id:
            continue

        title = item.get("title") or item.get("show_title") or "Unknown Title"

        genres = item.get("genre_searchable") or []
        subtitle = item.get("creator_name") or (", ".join(genres) if genres else "")

        image = item.get("image_url") or item.get("thumbnail_url") or ""

        results.append({
            "id":             str(show_id),
            "title":          title,
            "subtitle":       subtitle,
            "image_url":      image,
            "total_episodes": 0,
        })
    return results


_URL_FIELDS = (
    "video_url", "media_url", "hls_url", "share_media_url",
    "media_url_enc_std", "media_url_enc", "media_url_enc_fairplay",
)


def parse_episodes(raw: dict) -> list[dict]:
    items = raw.get("stories") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        items = []

    results = []
    for ep in items:
        if not isinstance(ep, dict):
            continue
        ep_id = str(ep.get("story_id") or ep.get("episode_id") or ep.get("id") or "")
        if not ep_id:
            continue

        title = ep.get("story_title") or ep.get("title") or f"Episode {ep_id}"
        number = ep.get("seq_number") or ep.get("natural_sequence_number") or ""
        try:
            duration = float(ep.get("story_duration") or ep.get("duration") or ep.get("video_duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        try:
            coins = int(ep.get("coins_required") or 0)
        except (TypeError, ValueError):
            coins = 0

        urls = {k: (ep.get(k) or "") for k in _URL_FIELDS}
        results.append({
            "id":            ep_id,
            "title":         title,
            "number":        number,
            "duration":      duration,
            "urls":          urls,
            "media_url":     urls["media_url"],
            "hls_url":       urls["hls_url"],
            "coins_required": coins,
            "is_locked":     bool(ep.get("is_locked")) or coins > 0,
            "image_url":     ep.get("image_url") or "",
        })
    return results
