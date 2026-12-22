"""YouTube playlists: link detection, button list, presses and the listing job."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from aiogram import Bot
from aiogram.types import Update
from test_bot_flow import FORUM, env, feed, topic_update  # noqa: F401

from app.bot.reply_target import ReplyTarget
from app.bot.sender import Sender
from app.config import Settings
from app.delivery import playlist
from app.delivery.jobs import LinkJob
from app.extractors.errors import NotFoundError
from app.extractors.url_utils import playlist_id
from app.extractors.youtube_playlist import Playlist, PlaylistEntry, parse_flat

LIST = "PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG"
PL_URL = f"https://youtube.com/playlist?list={LIST}&si=abc"


def items(n: int) -> list[list[str]]:
    return [[f"vid{i:08d}", f"Video {i + 1}"] for i in range(n)]


# --- detection -------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        PL_URL,
        f"https://www.youtube.com/playlist?list={LIST}",
        f"https://m.youtube.com/playlist?list={LIST}",
        f"https://music.youtube.com/playlist?list={LIST}",
    ],
)
def test_playlist_links_detected(url):
    assert playlist_id(url) == LIST


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&list={LIST}",  # stays a single video
        "https://www.youtube.com/playlist",
        "https://www.youtube.com/playlist?list=x",
        f"https://example.com/playlist?list={LIST}",
    ],
)
def test_non_playlist_links(url):
    assert playlist_id(url) is None


def test_parse_flat_skips_dead_and_duplicate_entries():
    info = {
        "title": "My list",
        "playlist_count": 5,
        "entries": [
            {"id": "dQw4w9WgXcQ", "title": "Song"},
            {"id": "aaaaaaaaaaa", "title": "[Private video]"},
            {"id": "dQw4w9WgXcQ", "title": "Song again"},
            {"id": "bad", "title": "broken id"},
            None,
            {"id": "bbbbbbbbbbb", "title": ""},
        ],
    }
    pl = parse_flat(LIST, info)
    assert pl.title == "My list" and pl.total == 5
    assert [(e.video_id, e.title) for e in pl.entries] == [
        ("dQw4w9WgXcQ", "Song"),
        ("bbbbbbbbbbb", "bbbbbbbbbbb"),
    ]


# --- keyboard --------------------------------------------------------------------


def labels(markup):
    return [[b.text for b in row] for row in markup.inline_keyboard]


def test_keyboard_pages_and_removal():
    data = items(23)
    kb = playlist.keyboard("abcdef0123", data, set(), 0, 10)
    rows = labels(kb)
    assert rows[0] == ["1. Video 1"] and len(rows) == 11
    assert rows[-1] == ["1/3", "▶️"]
    # picked videos disappear; the page fills up from the next ones
    kb = playlist.keyboard("abcdef0123", data, {0, 1}, 0, 10)
    assert labels(kb)[0] == ["3. Video 3"] and labels(kb)[9] == ["12. Video 12"]
    last = playlist.keyboard("abcdef0123", data, set(), 2, 10)
    assert labels(last)[-1] == ["◀️", "3/3"] and labels(last)[0] == ["21. Video 21"]
    for row in kb.inline_keyboard:
        for button in row:
            assert len(button.callback_data.encode()) <= 64


def test_keyboard_clamps_page_and_ends():
    data = items(3)
    kb = playlist.keyboard("abcdef0123", data, {0}, 5, 10)
    assert labels(kb) == [["2. Video 2"], ["3. Video 3"]]  # no nav row for one page
    assert playlist.keyboard("abcdef0123", data, {0, 1, 2}, 0, 10) is None


def test_long_titles_are_shortened():
    kb = playlist.keyboard("abcdef0123", [["x" * 11, "word " * 40]], set(), 0, 10)
    text = kb.inline_keyboard[0][0].text
    assert len(text) <= playlist.BUTTON_TITLE_MAX and text.endswith("…")


def test_parse_callback():
    assert playlist.parse_callback("pl:abcdef0123:v:12:3") == playlist.Press(
        "abcdef0123", "video", 12, 3
    )
    assert playlist.parse_callback("pl:abcdef0123:p:2").action == "page"
    assert playlist.parse_callback("pl:abcdef0123:n").action == "noop"
    assert playlist.parse_callback("pl:ABC:v:1:0") is None
    assert playlist.parse_callback("yv:x") is None


# --- bot flow --------------------------------------------------------------------


async def test_playlist_link_enqueues_listing_job_in_topic(env):  # noqa: F811
    dp, api, redis = env
    redis.enqueue_job = AsyncMock()
    api.send_message.return_value = MagicMock(message_id=321)
    await feed(dp, topic_update(f"bor {PL_URL}", 55))
    (name, payload), kwargs = redis.enqueue_job.call_args.args, redis.enqueue_job.call_args.kwargs
    assert name == "process_playlist" and kwargs["_queue_name"] == "xsaveasbot:worker"
    target = ReplyTarget.from_json(payload["target"])
    assert (target.chat_id, target.message_thread_id) == (FORUM, 55)
    assert payload["url"] == PL_URL and payload["status_message_id"] == 321


def press_update(data: str, update_id: int = 20) -> Update:
    user_link = {
        "message_id": 900,
        "date": datetime.now(UTC),
        "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
        "message_thread_id": 55,
        "is_topic_message": True,
        "text": PL_URL,
    }
    listing = {
        "message_id": 901,
        "date": datetime.now(UTC),
        "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
        "message_thread_id": 55,
        "is_topic_message": True,
        "text": "list",
        "reply_to_message": user_link,
    }
    return Update(
        update_id=update_id,
        callback_query={
            "id": "1",
            "from": {"id": 42, "is_bot": False, "first_name": "Ali"},
            "chat_instance": "ci",
            "message": listing,
            "data": data,
        },
    )


async def press(dp, update):
    bot = Bot("123456:TEST")
    try:
        bot.session.make_request = AsyncMock(return_value=True)  # callback.answer()
        await dp.feed_update(bot, update)
        return bot.session.make_request
    finally:
        await bot.session.close()


async def test_press_sends_video_below_and_drops_button(env):  # noqa: F811
    dp, api, redis = env
    redis.enqueue_job = AsyncMock()
    api.send_message.return_value = MagicMock(message_id=777)
    api.edit_message_reply_markup = AsyncMock()
    token = "abcdef0123"
    await playlist.save(redis, token, {"text": "T", "lang": "uz", "items": items(3)}, 60)

    await press(dp, press_update(f"pl:{token}:v:1:0"))

    name, payload = redis.enqueue_job.call_args.args
    assert name == "process_link"
    assert payload["url"] == "https://www.youtube.com/watch?v=vid00000001"
    assert payload["variant"] == "720p" and payload["status_message_id"] == 777
    target = ReplyTarget.from_json(payload["target"])
    assert (target.message_thread_id, target.reply_to_message_id) == (55, 900)
    status = api.send_message.call_args.kwargs
    assert status["message_thread_id"] == 55  # the ⏳ lands in the same topic
    markup = api.edit_message_reply_markup.call_args.kwargs["reply_markup"]
    assert labels(markup) == [["1. Video 1"], ["3. Video 3"]]
    assert api.edit_message_reply_markup.call_args.kwargs["message_id"] == 901

    # a second tap on the same (already removed) button does nothing
    redis.enqueue_job.reset_mock()
    await press(dp, press_update(f"pl:{token}:v:1:0", 21))
    redis.enqueue_job.assert_not_called()


async def test_last_press_removes_keyboard(env):  # noqa: F811
    dp, api, redis = env
    redis.enqueue_job = AsyncMock()
    api.send_message.return_value = MagicMock(message_id=777)
    api.edit_message_text = AsyncMock()
    token = "abcdef0123"
    await playlist.save(redis, token, {"text": "T", "lang": "uz", "items": items(1)}, 60)
    await press(dp, press_update(f"pl:{token}:v:0:0"))
    kw = api.edit_message_text.call_args.kwargs
    assert kw["reply_markup"] is None and kw["text"].startswith("T\n\n✅")


async def test_page_button_only_swaps_keyboard(env):  # noqa: F811
    dp, api, redis = env
    redis.enqueue_job = AsyncMock()
    api.edit_message_reply_markup = AsyncMock()
    token = "abcdef0123"
    await playlist.save(redis, token, {"text": "T", "lang": "uz", "items": items(15)}, 60)
    await press(dp, press_update(f"pl:{token}:p:1"))
    redis.enqueue_job.assert_not_called()
    markup = api.edit_message_reply_markup.call_args.kwargs["reply_markup"]
    assert labels(markup)[0] == ["11. Video 11"] and labels(markup)[-1] == ["◀️", "2/2"]


async def test_expired_list_shows_alert(env):  # noqa: F811
    dp, _, redis = env
    redis.enqueue_job = AsyncMock()
    calls = await press(dp, press_update("pl:abcdef0123:v:0:0"))
    redis.enqueue_job.assert_not_called()
    answer = calls.call_args.args[1]
    assert answer.show_alert is True and "eskirgan" in answer.text


async def test_rate_limited_press_keeps_button(env):  # noqa: F811
    dp, _, redis = env
    redis.enqueue_job = AsyncMock()
    token = "abcdef0123"
    await playlist.save(redis, token, {"text": "T", "lang": "uz", "items": items(2)}, 60)
    for _ in range(10):  # use up this minute's limit
        await redis.incr(f"xsaveasbot:rl:42:{int(__import__('time').time() // 60)}")
    await press(dp, press_update(f"pl:{token}:v:0:0"))
    redis.enqueue_job.assert_not_called()
    assert await playlist.picked(redis, token) == set()


# --- listing job -----------------------------------------------------------------


def settings() -> Settings:
    return Settings(_env_file=None, bot_token="123456:TEST", storage_channel_default=-100)


def job() -> LinkJob:
    target = ReplyTarget(chat_id=FORUM, message_thread_id=55, reply_to_message_id=900)
    return LinkJob.create(PL_URL, target, "uz", 42, 321)


async def test_listing_job_turns_status_into_list(monkeypatch):
    pl = Playlist(LIST, "Kurs <1>", [PlaylistEntry(f"vid{i:08d}", f"Dars {i}") for i in range(12)])
    pl.total = 40
    monkeypatch.setattr(playlist, "fetch_playlist", AsyncMock(return_value=pl))
    redis = fakeredis.FakeAsyncRedis()
    api = MagicMock()
    api.edit_message_text = AsyncMock()
    await playlist.run_playlist(job(), settings=settings(), redis=redis, sender=Sender(api))
    kw = api.edit_message_text.call_args.kwargs
    assert kw["message_id"] == 321 and "Kurs &lt;1&gt;" in kw["text"]
    assert "12 ta video" in kw["text"] and "jami 40" in kw["text"]
    first = kw["reply_markup"].inline_keyboard[0][0]
    assert first.text == "1. Dars 0"
    token = first.callback_data.split(":")[1]
    state = await playlist.load(redis, token)
    assert state["items"][0] == ["vid00000000", "Dars 0"]
    assert await redis.ttl(f"xsaveasbot:pl:{token}") > 6 * 86400


async def test_listing_job_reports_errors(monkeypatch):
    monkeypatch.setattr(playlist, "fetch_playlist", AsyncMock(side_effect=NotFoundError("gone")))
    api = MagicMock()
    api.edit_message_text = AsyncMock()
    await playlist.run_playlist(
        job(), settings=settings(), redis=fakeredis.FakeAsyncRedis(), sender=Sender(api)
    )
    assert "topilmadi" in api.edit_message_text.call_args.kwargs["text"]


async def test_listing_job_empty_playlist(monkeypatch):
    monkeypatch.setattr(
        playlist, "fetch_playlist", AsyncMock(return_value=Playlist(LIST, "Empty", []))
    )
    api = MagicMock()
    api.edit_message_text = AsyncMock()
    await playlist.run_playlist(
        job(), settings=settings(), redis=fakeredis.FakeAsyncRedis(), sender=Sender(api)
    )
    assert "video topilmadi" in api.edit_message_text.call_args.kwargs["text"]


def test_playlist_variant_setting_is_validated():
    with pytest.raises(ValueError):
        Settings(
            _env_file=None, bot_token="1:T", storage_channel_default=-1, playlist_variant="huge"
        )
    s = Settings(
        _env_file=None, bot_token="1:T", storage_channel_default=-1, playlist_variant="1080P"
    )
    assert s.playlist_variant == "1080p"
