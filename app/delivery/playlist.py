"""YouTube playlists: the list arrives as buttons, each press sends one video below.

Flow: bot sees a playlist link -> worker job `process_playlist` lists it (ids + titles)
and turns the ⏳ status into the list message with buttons -> a press marks that video
picked, drops its button and enqueues an ordinary `process_link` job for it, so delivery,
cache and the forum-topic rule are the same as for a single YouTube link.

Callback data stays far below Telegram's 64 bytes: the playlist lives in Redis under a
short token, buttons carry only indexes.
  pl:<token>:v:<index>:<page>   send video <index>, keep showing <page>
  pl:<token>:p:<page>           show another page
  pl:<token>:n                  page counter (does nothing)
"""

from __future__ import annotations

import html
import json
import logging
import math
import re
import secrets
from dataclasses import dataclass
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from redis.asyncio import Redis

from app.bot.sender import Sender
from app.config import Settings
from app.delivery.jobs import LinkJob
from app.extractors.errors import ExtractError
from app.extractors.url_utils import playlist_id
from app.extractors.youtube_playlist import Playlist, fetch_playlist
from app.i18n import gettext

log = logging.getLogger(__name__)

PREFIX = "xsaveasbot:pl:"
BUTTON_TITLE_MAX = 56
CALLBACK_RE = re.compile(r"^pl:([0-9a-f]{10}):(?:v:(\d{1,4}):(\d{1,3})|p:(\d{1,3})|(n))$")
KNOWN_ERRORS = {"private", "notfound", "unavailable", "unsupported", "disabled", "generic"}


@dataclass(frozen=True)
class Press:
    token: str
    action: str  # "video" | "page" | "noop"
    index: int = 0
    page: int = 0


def parse_callback(data: str | None) -> Press | None:
    m = CALLBACK_RE.match(data or "")
    if not m:
        return None
    token, v_index, v_page, p_page, noop = m.groups()
    if v_index is not None:
        return Press(token, "video", int(v_index), int(v_page))
    if p_page is not None:
        return Press(token, "page", page=int(p_page))
    return Press(token, "noop") if noop else None


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


# --- Redis state ---------------------------------------------------------------


def _key(token: str) -> str:
    return PREFIX + token


def _picked_key(token: str) -> str:
    return PREFIX + token + ":picked"


def new_token() -> str:
    return secrets.token_hex(5)


async def save(redis: Redis, token: str, state: dict[str, Any], ttl_s: int) -> None:
    await redis.set(_key(token), json.dumps(state, ensure_ascii=False), ex=ttl_s)


async def load(redis: Redis, token: str) -> dict[str, Any] | None:
    raw = await redis.get(_key(token))
    return json.loads(raw) if raw else None


async def mark_picked(redis: Redis, token: str, index: int, ttl_s: int) -> bool:
    """True for the first press of this video; a second, racing press gets False."""
    async with redis.pipeline(transaction=True) as pipe:
        pipe.sadd(_picked_key(token), index)
        pipe.expire(_picked_key(token), ttl_s)
        added, _ = await pipe.execute()
    return bool(added)


async def unmark(redis: Redis, token: str, index: int) -> None:
    await redis.srem(_picked_key(token), index)


async def picked(redis: Redis, token: str) -> set[int]:
    return {int(x) for x in await redis.smembers(_picked_key(token))}


# --- keyboard ------------------------------------------------------------------


def _short(text: str, limit: int = BUTTON_TITLE_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def keyboard(
    token: str, items: list[list[str]], done: set[int], page: int, page_size: int
) -> InlineKeyboardMarkup | None:
    """Buttons for the videos not picked yet, one per row, `page_size` per page.

    Returns None once every video has been picked."""
    remaining = [i for i in range(len(items)) if i not in done]
    if not remaining:
        return None
    size = max(1, page_size)
    pages = math.ceil(len(remaining) / size)
    page = min(max(page, 0), pages - 1)
    rows = [
        [
            InlineKeyboardButton(
                text=_short(f"{i + 1}. {items[i][1]}"),
                callback_data=f"pl:{token}:v:{i}:{page}",
            )
        ]
        for i in remaining[page * size : (page + 1) * size]
    ]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"pl:{token}:p:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"pl:{token}:n"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"pl:{token}:p:{page + 1}"))
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def list_text(lang: str, playlist: Playlist) -> str:
    text = gettext(
        lang,
        "playlist-title",
        title=html.escape(playlist.title[:200]),
        count=str(len(playlist.entries)),
    )
    if playlist.total and playlist.total > len(playlist.entries):
        text += "\n" + gettext(
            lang, "playlist-more", shown=str(len(playlist.entries)), total=str(playlist.total)
        )
    return text


# --- worker job ----------------------------------------------------------------


async def run_playlist(job: LinkJob, *, settings: Settings, redis: Redis, sender: Sender) -> None:
    """List the playlist and turn the ⏳ status into the list message with buttons."""
    target = job.reply_target
    list_id = playlist_id(job.url)
    code: str | None = None
    playlist: Playlist | None = None
    if list_id is None:
        code = "unsupported"
    else:
        try:
            playlist = await fetch_playlist(list_id, settings, settings.playlist_max_items)
        except ExtractError as exc:
            code = exc.code
            log.warning("playlist %s failed code=%s: %s", list_id, code, str(exc)[:300])
        except Exception:
            code = "generic"
            log.exception("playlist %s crashed", list_id)
    if playlist is not None and not playlist.entries:
        await _show(sender, job, gettext(job.lang, "playlist-empty"))
        return
    if playlist is None:
        code = code if code in KNOWN_ERRORS else "generic"
        await _show(sender, job, gettext(job.lang, f"err-{code}"))
        return

    token = new_token()
    text = list_text(job.lang, playlist)
    state = {
        "list_id": playlist.list_id,
        "text": text,
        "lang": job.lang,
        "items": [[e.video_id, e.title] for e in playlist.entries],
    }
    await save(redis, token, state, settings.playlist_ttl_days * 86400)
    markup = keyboard(token, state["items"], set(), 0, settings.playlist_page_size)
    log.info("playlist %s listed: %d videos token=%s", list_id, len(playlist.entries), token)
    if not await sender.edit_status(
        text, chat_id=target.chat_id, message_id=job.status_message_id, reply_markup=markup
    ):
        await sender.text(target, text, reply_markup=markup)


async def _show(sender: Sender, job: LinkJob, text: str) -> None:
    target = job.reply_target
    if not await sender.edit_status(text, chat_id=target.chat_id, message_id=job.status_message_id):
        await sender.text(target, text)
