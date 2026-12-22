"""Find links in text, detect the platform and build canonical cache keys.

Key scheme (variant is appended by the caller, e.g. `yt:<id>:720p`):
  yt:<id>  ig:<code>  ig:story:<user>:<id>  tt:<id>  th:<code>  pin:<id>  x:<id>
  fb:/sn:/lk:/sc:/tw:<hash>  vk:<owner_id>  rd:<id>  vm:<id>  sp:<id>
Short links (vm.tiktok.com, pin.it, t.co, ...) have key=None until resolved.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import httpx

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
TRAILING = ".,;:!?)]}»”'\""

CORE_PLATFORMS = ("youtube", "instagram", "tiktok", "threads", "pinterest")
EXTRA_PLATFORMS = (
    "facebook",
    "twitter",
    "snapchat",
    "likee",
    "vk",
    "soundcloud",
    "spotify",
    "reddit",
    "twitch",
    "vimeo",
)
ALL_PLATFORMS = CORE_PLATFORMS + EXTRA_PLATFORMS


def tier_of(platform: str) -> str:
    return "core" if platform in CORE_PLATFORMS else "extra"


@dataclass(frozen=True)
class Detected:
    platform: str
    key: str | None  # None: short link, resolve first
    url: str


def find_urls(text: str | None) -> list[str]:
    urls: list[str] = []
    for match in URL_RE.finditer(text or ""):
        url = match.group(0).rstrip(TRAILING)
        if url not in urls:
            urls.append(url)
    return urls


def _hash(value: str) -> str:
    return hashlib.sha1(value.encode()).hexdigest()[:12]


def _host(netloc: str) -> str:
    host = netloc.lower().split("@")[-1].split(":")[0]
    for prefix in ("www.", "m.", "mobile.", "music."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    return host


YT_ID = re.compile(r"[\w-]{11}")


def detect(url: str) -> Detected | None:
    parts = urlsplit(url)
    host = _host(parts.netloc)
    path = parts.path or "/"
    qs = parse_qs(parts.query)

    # YouTube
    if host in {"youtube.com", "youtube-nocookie.com", "youtu.be"}:
        vid = None
        if host == "youtu.be":
            vid = path.strip("/")[:11]
        elif path == "/watch":
            vid = (qs.get("v") or [None])[0]
        else:
            m = re.match(r"^/(?:shorts|live|embed|v)/([\w-]{11})", path)
            vid = m.group(1) if m else None
        if vid and YT_ID.fullmatch(vid):
            return Detected("youtube", f"yt:{vid}", f"https://www.youtube.com/watch?v={vid}")
        return None

    # Instagram
    if host in {"instagram.com", "instagr.am"}:
        if path.startswith("/share/"):
            return Detected("instagram", None, url)
        m = re.search(r"/(?:p|reel|reels|tv)/([\w-]+)", path)
        if m:
            return Detected("instagram", f"ig:{m.group(1)}", f"https://www.instagram.com{path}")
        m = re.match(r"^/stories/highlights/(\d+)", path)
        if m:
            return Detected("instagram", f"ig:hl:{m.group(1)}", f"https://www.instagram.com{path}")
        m = re.match(r"^/stories/([\w.]+)/(\d+)", path)
        if m:
            key = f"ig:story:{m.group(1)}:{m.group(2)}"
            return Detected("instagram", key, f"https://www.instagram.com{path}")
        return None

    # TikTok
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        if host in {"vm.tiktok.com", "vt.tiktok.com"} or path.startswith("/t/"):
            return Detected("tiktok", None, url)
        m = re.search(r"/(?:video|photo)/(\d+)", path) or re.match(r"^/v/(\d+)", path)
        if m:
            return Detected("tiktok", f"tt:{m.group(1)}", f"https://www.tiktok.com{path}")
        return None

    # Threads
    if host in {"threads.net", "threads.com"}:
        m = re.search(r"/post/([\w-]+)", path)
        if m:
            return Detected("threads", f"th:{m.group(1)}", f"https://www.threads.com{path}")
        return None

    # Pinterest
    if host == "pin.it":
        return Detected("pinterest", None, url)
    if re.fullmatch(r"([a-z]{2}\.)?pinterest\.[a-z.]+", host):
        m = re.search(r"/pin/(\d+)", path)
        if m:
            return Detected(
                "pinterest", f"pin:{m.group(1)}", f"https://www.pinterest.com/pin/{m.group(1)}/"
            )
        return None

    # X / Twitter
    if host == "t.co":
        return Detected("twitter", None, url)
    if host in {"x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com"}:
        m = re.search(r"/status(?:es)?/(\d+)", path)
        if m:
            return Detected("twitter", f"x:{m.group(1)}", f"https://x.com/i/status/{m.group(1)}")
        return None

    # Facebook
    if host in {"facebook.com", "fb.watch", "fb.com", "web.facebook.com"}:
        vid = (qs.get("v") or [None])[0]
        if vid:
            return Detected("facebook", f"fb:{vid}", f"https://www.facebook.com/watch/?v={vid}")
        if path.strip("/"):
            return Detected("facebook", f"fb:{_hash(host + path)}", url)
        return None

    # Snapchat / Likee
    if host.endswith("snapchat.com") and path.strip("/"):
        return Detected("snapchat", f"sn:{_hash(path)}", url)
    if host in {"likee.video", "likee.com", "l.likee.video"} and path.strip("/"):
        return Detected("likee", f"lk:{_hash(path)}", url)

    # VK
    if host in {"vk.com", "vk.ru", "vkvideo.ru"}:
        m = re.search(r"(?:video|clip)(-?\d+_\d+)", parts.path + "?" + parts.query)
        if m:
            return Detected("vk", f"vk:{m.group(1)}", f"https://vk.com/video{m.group(1)}")
        return None

    # SoundCloud
    if host == "on.soundcloud.com":
        return Detected("soundcloud", None, url)
    if host == "soundcloud.com" and len([s for s in path.split("/") if s]) >= 2:
        return Detected("soundcloud", f"sc:{_hash(path.lower())}", f"https://soundcloud.com{path}")

    # Spotify (tracks only; metadata -> YouTube match arrives with the music phase)
    if host == "spotify.link":
        return Detected("spotify", None, url)
    if host == "open.spotify.com":
        m = re.search(r"/track/(\w+)", path)
        if m:
            return Detected(
                "spotify", f"sp:{m.group(1)}", f"https://open.spotify.com/track/{m.group(1)}"
            )
        return None

    # Reddit
    if host in {"reddit.com", "old.reddit.com"}:
        m = re.search(r"/comments/(\w+)", path)
        if m:
            return Detected("reddit", f"rd:{m.group(1)}", url)
        return None
    if host == "redd.it" and path.strip("/"):
        return Detected("reddit", f"rd:{path.strip('/')}", url)
    if host == "v.redd.it" and path.strip("/"):
        return Detected("reddit", f"rd:{_hash(path)}", url)

    # Twitch clips
    if host == "clips.twitch.tv" and path.strip("/"):
        slug = path.strip("/").split("/")[0]
        return Detected("twitch", f"tw:{slug}", f"https://clips.twitch.tv/{slug}")
    if host == "twitch.tv":
        m = re.search(r"/clip/([\w-]+)", path)
        if m:
            return Detected("twitch", f"tw:{m.group(1)}", f"https://clips.twitch.tv/{m.group(1)}")
        return None

    # Vimeo
    if host in {"vimeo.com", "player.vimeo.com"}:
        m = re.search(r"/(?:video/)?(\d{5,})", path)
        if m:
            return Detected("vimeo", f"vm:{m.group(1)}", f"https://vimeo.com/{m.group(1)}")
        return None

    return None


LIST_ID = re.compile(r"[\w-]{10,64}")


def playlist_id(url: str) -> str | None:
    """List id of a YouTube playlist page link (youtube.com/playlist?list=...), else None.

    A watch link that also carries `list=` stays a single-video link."""
    parts = urlsplit(url)
    if _host(parts.netloc) != "youtube.com" or parts.path.rstrip("/") != "/playlist":
        return None
    list_id = (parse_qs(parts.query).get("list") or [None])[0]
    return list_id if list_id and LIST_ID.fullmatch(list_id) else None


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
# Link-preview crawlers get a redirect or og:url instead of the login wall that
# Instagram shows logged-out browsers on datacenter IPs.
PREVIEW_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"
MAX_HOPS = 8
MAX_BODY = 512 * 1024

# canonical post links inside an HTML page (og:url, canonical, JSON, meta refresh)
_PAGE_LINK_RES = (
    re.compile(
        r"https?:(?://|\\/\\/)(?:www\.)?instagram\.com(?:/|\\/)(?:[\w.]+(?:/|\\/))?"
        r"(?:p|reel|reels|tv)(?:/|\\/)[\w-]+"
    ),
    re.compile(r"https?://(?:www\.)?tiktok\.com/@[\w.-]+/(?:video|photo)/\d+"),
    re.compile(r"https?://(?:www\.)?pinterest\.[a-z.]+/pin/\d+"),
    re.compile(r"https?://(?:x|twitter)\.com/\w+/status/\d+"),
)


def _keyed(url: str) -> Detected | None:
    det = detect(url)
    return det if det is not None and det.key is not None else None


def _from_location(location: str) -> str | None:
    """A keyed URL hidden in a redirect target, e.g. a login page's ?next=."""
    if _keyed(location):
        return location
    parts = urlsplit(location)
    for name in ("next", "u", "url", "redirect", "redirect_url"):
        for value in parse_qs(parts.query).get(name, []):
            if value.startswith("/"):
                value = f"{parts.scheme}://{parts.netloc}{value}"
            if _keyed(value):
                return value
    return None


def _from_page(html: str) -> str | None:
    for pattern in _PAGE_LINK_RES:
        for match in pattern.finditer(html):
            url = match.group(0).replace("\\/", "/")
            if _keyed(url):
                return url
    return None


async def _walk(client: httpx.AsyncClient, url: str, user_agent: str) -> str | None:
    """Follow redirects by hand and stop at the first URL that has a cache key."""
    current = url
    for _ in range(MAX_HOPS):
        try:
            resp = await client.get(current, headers={"User-Agent": user_agent})
        except httpx.HTTPError:
            return None
        if resp.is_redirect and resp.headers.get("location"):
            nxt = str(resp.url.join(resp.headers["location"]))
            if found := _from_location(nxt):
                return found
            if nxt == current:
                return None
            current = nxt
            continue
        if _keyed(str(resp.url)):
            return str(resp.url)
        if resp.status_code < 400 and "html" in resp.headers.get("content-type", "html"):
            return _from_page(resp.text[:MAX_BODY])
        return None
    return None


async def resolve_short(
    url: str, *, proxy: str | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> str:
    """Return the URL a short/share link points to, or `url` if it can't be resolved."""
    kwargs: dict = {"follow_redirects": False, "timeout": 12}
    if transport is not None:
        kwargs["transport"] = transport
    elif proxy:
        kwargs["proxy"] = proxy
    async with httpx.AsyncClient(**kwargs) as client:
        for user_agent in (UA, PREVIEW_UA):
            if found := await _walk(client, url, user_agent):
                return found
    log.warning("short link not resolved: %s", url)
    return url


async def detect_resolved(url: str, *, proxy: str | None = None) -> Detected | None:
    detected = detect(url)
    if detected is None or detected.key is not None:
        return detected
    final = await resolve_short(detected.url, proxy=proxy)
    return _keyed(final)
