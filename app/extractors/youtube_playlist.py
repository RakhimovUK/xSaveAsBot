"""YouTube playlist listing: ids and titles only (yt-dlp flat extraction, nothing downloaded)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings
from app.extractors.errors import classify
from app.extractors.url_utils import YT_ID
from app.extractors.ytdlp import _extract_sync, build_opts

# Placeholders YouTube keeps in a playlist for videos nobody can watch any more
DEAD_TITLES = {"[private video]", "[deleted video]", "[unavailable video]"}


@dataclass(frozen=True)
class PlaylistEntry:
    video_id: str
    title: str
    duration: float | None = None


@dataclass
class Playlist:
    list_id: str
    title: str
    entries: list[PlaylistEntry] = field(default_factory=list)
    total: int | None = None  # videos in the playlist, when YouTube reports it


def playlist_url(list_id: str) -> str:
    return f"https://www.youtube.com/playlist?list={list_id}"


def parse_flat(list_id: str, info: dict[str, Any]) -> Playlist:
    entries: list[PlaylistEntry] = []
    seen: set[str] = set()
    for entry in info.get("entries") or []:
        if not entry:
            continue
        vid = str(entry.get("id") or "")
        title = (entry.get("title") or "").strip()
        if not YT_ID.fullmatch(vid) or vid in seen or title.lower() in DEAD_TITLES:
            continue
        seen.add(vid)
        entries.append(PlaylistEntry(vid, title or vid, entry.get("duration")))
    total = info.get("playlist_count")
    return Playlist(
        list_id=list_id,
        title=(info.get("title") or "YouTube playlist").strip(),
        entries=entries,
        total=int(total) if isinstance(total, int) else None,
    )


async def fetch_playlist(list_id: str, settings: Settings, limit: int) -> Playlist:
    opts = build_opts(
        settings,
        "youtube",
        extract_flat="in_playlist",
        skip_download=True,
        playlistend=max(1, limit),
    )
    try:
        info = await asyncio.to_thread(_extract_sync, playlist_url(list_id), opts, False)
    except Exception as exc:  # DownloadError / ExtractorError / network
        raise classify(str(exc)) from exc
    return parse_flat(list_id, info)
