"""DiscordBotAPI against a mocked discord.py client and CDN."""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator, List, Optional
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from tgdcfs.backends.discord.client import DiscordBotAPI, login_as_bot
from tgdcfs.errors import MessageNotFound, TechnicalError

CHANNEL = 77
DISCORD_EPOCH = 1420070400000


def snowflake(at: datetime) -> int:
    ms = int(at.timestamp() * 1000) - DISCORD_EPOCH
    return ms << 22


def make_attachment(size: int, url: str = "https://cdn.example/a?ex=1") -> Mock:
    att = Mock()
    att.size = size
    att.url = url
    att.id = 5
    att.filename = "f.bin"
    att.content_type = "application/octet-stream"
    return att


def make_message(message_id: int, content: str = "", attachments=None) -> Mock:
    message = Mock()
    message.id = message_id
    message.content = content
    message.attachments = attachments or []
    message.edit = AsyncMock()
    message.pin = AsyncMock()
    return message


@pytest.fixture
def channel():
    channel = Mock()
    channel.send = AsyncMock(return_value=make_message(1))
    channel.fetch_message = AsyncMock()
    channel.delete_messages = AsyncMock()
    partial = Mock()
    partial.delete = AsyncMock()
    channel.get_partial_message = Mock(return_value=partial)
    return channel


@pytest.fixture
def api(channel):
    bot = Mock()
    bot.get_channel = Mock(return_value=channel)
    bot.close = AsyncMock()
    bot.user = Mock()
    bot.user.name = "bot"
    return DiscordBotAPI(bot)


class FakeResponse:
    def __init__(self, status: int, body: bytes, chunk: int = 4):
        self.status = status
        self._body = body
        self._chunk = chunk
        self.closed = False
        self.content = self

    async def iter_chunked(self, _: int) -> AsyncIterator[bytes]:
        for i in range(0, len(self._body), self._chunk):
            yield self._body[i : i + self._chunk]

    def close(self):
        self.closed = True


class FakeHistory:
    """``channel.history`` over ``messages``, counting the pages read."""

    def __init__(self, messages, page_size: int = 100):
        self.messages = sorted(messages, key=lambda m: m.id)
        self.page_size = page_size
        self.calls: List[int] = []
        self.pages = 0

    def __call__(self, limit=None, after=None, oldest_first=None):
        assert limit is None and oldest_first is True
        self.calls.append(after.id)
        return self._iterate(after.id)

    async def _iterate(self, after: int):
        newer = [m for m in self.messages if m.id > after]
        for i, message in enumerate(newer):
            if i % self.page_size == 0:
                self.pages += 1
            yield message


GAP = 3600 * 1000 << 22  # an hour apart, beyond HISTORY_CLUSTER_GAP


class TestGetMessages:
    async def test_parts_of_one_upload_take_one_request_per_page(self, api, channel):
        ids = list(range(1000, 1250))
        channel.history = history = FakeHistory([make_message(i) for i in ids])
        got = await api.get_messages(CHANNEL, ids)
        assert [m.message_id for m in got] == ids
        assert history.calls == [999]
        assert history.pages == 3
        channel.fetch_message.assert_not_awaited()

    async def test_keeps_the_order_and_repeats_of_the_request(self, api, channel):
        channel.history = FakeHistory([make_message(i) for i in (5, 6, 7)])
        got = await api.get_messages(CHANNEL, [7, 5, 7])
        assert [m.message_id for m in got] == [7, 5, 7]

    async def test_deleted_message_inside_the_range_is_none(self, api, channel):
        channel.history = FakeHistory([make_message(i) for i in (10, 12, 13)])
        got = await api.get_messages(CHANNEL, [10, 11, 12])
        assert got[1] is None
        assert got[0].message_id == 10 and got[2].message_id == 12
        channel.fetch_message.assert_not_awaited()

    async def test_message_after_the_end_of_the_channel_is_none(self, api, channel):
        channel.history = FakeHistory([make_message(10)])
        first, second = await api.get_messages(CHANNEL, [10, 11])
        assert first.message_id == 10
        assert second is None
        channel.fetch_message.assert_not_awaited()

    async def test_ids_far_apart_are_separate_ranges(self, api, channel):
        a, b = 10, 10 + GAP
        channel.history = history = FakeHistory(
            [make_message(a)]
            + [make_message(a + i) for i in range(1, 500)]
            + [make_message(b)]
        )
        got = await api.get_messages(CHANNEL, [a, b])
        assert [m.message_id for m in got] == [a, b]
        assert history.calls == [a - 1, b - 1]
        assert history.pages == 2

    async def test_crowded_range_falls_back_to_single_fetches(self, api, channel):
        # Other uploads fill the range: the read stops after its budget
        # and the rest is fetched by id, one after another.
        a, b = 1, 1000
        channel.history = history = FakeHistory(
            [make_message(i) for i in range(a, b + 1)]
        )
        channel.fetch_message.side_effect = lambda mid: make_message(mid)
        got = await api.get_messages(CHANNEL, [a, b])
        assert [m.message_id for m in got] == [a, b]
        assert history.pages == 1
        channel.fetch_message.assert_awaited_once_with(b)

    async def test_no_request_without_ids(self, api, channel):
        channel.history = history = FakeHistory([])
        assert await api.get_messages(CHANNEL, []) == []
        assert history.calls == []


class TestMessages:
    async def test_send_text(self, api, channel):
        channel.send.return_value = make_message(11)
        assert (await api.send_text(CHANNEL, "hi")).message_id == 11
        channel.send.assert_awaited_once_with("hi")

    async def test_send_file(self, api, channel):
        channel.send.return_value = make_message(12)
        sent = await api.send_file(CHANNEL, b"data", "f.bin", caption="cap")
        assert sent.message_id == 12
        kwargs = channel.send.call_args.kwargs
        assert kwargs["content"] == "cap"
        assert isinstance(kwargs["file"], discord.File)
        assert kwargs["file"].filename == "f.bin"

    async def test_send_file_without_caption(self, api, channel):
        await api.send_file(CHANNEL, b"data", "f.bin")
        assert channel.send.call_args.kwargs["content"] is None

    async def test_edit_text_drops_attachments(self, api, channel):
        message = make_message(13)
        channel.fetch_message.return_value = message
        assert await api.edit_text(CHANNEL, 13, "new") == 13
        message.edit.assert_awaited_once_with(content="new", attachments=[])

    async def test_edit_file(self, api, channel):
        message = make_message(14)
        channel.fetch_message.return_value = message
        await api.edit_file(CHANNEL, 14, b"x", "o.json", caption="cap")
        kwargs = message.edit.call_args.kwargs
        assert kwargs["content"] == "cap"
        assert kwargs["attachments"][0].filename == "o.json"

    async def test_missing_message(self, api, channel):
        channel.fetch_message.side_effect = discord.NotFound(Mock(status=404), "nope")
        with pytest.raises(MessageNotFound):
            await api.edit_text(CHANNEL, 1, "x")
        assert await api.get_message(CHANNEL, 1) is None
        with pytest.raises(MessageNotFound):
            await api.get_author_id(CHANNEL, 1)

    async def test_author_of_a_message(self, api, channel):
        message = make_message(15)
        message.author.id = 777
        channel.fetch_message.return_value = message
        assert await api.get_author_id(CHANNEL, 15) == 777
        channel.fetch_message.assert_awaited_once_with(15)

    def test_user_id(self, api):
        api._bot.user.id = 42
        assert api.user_id == 42
        api._bot.user = None
        assert api.user_id is None

    async def test_get_messages_maps_attachments(self, api, channel):
        history = FakeHistory(
            [make_message(1, "text", [make_attachment(9)]), make_message(2, "plain")]
        )
        channel.history = history
        first, second = await api.get_messages(CHANNEL, [1, 2])
        assert first.document.size == 9
        assert first.text == "text"
        assert second.document is None

    async def test_channel_lookup_falls_back_to_fetch(self, channel):
        bot = Mock()
        bot.get_channel = Mock(return_value=None)
        bot.fetch_channel = AsyncMock(return_value=channel)
        api = DiscordBotAPI(bot)
        channel.send.return_value = make_message(3)
        await api.send_text(CHANNEL, "x")
        bot.fetch_channel.assert_awaited_once_with(CHANNEL)

    async def test_unknown_channel(self):
        bot = Mock()
        bot.get_channel = Mock(return_value=None)
        bot.fetch_channel = AsyncMock(
            side_effect=discord.NotFound(Mock(status=404), "nope")
        )
        with pytest.raises(TechnicalError, match="not found"):
            await DiscordBotAPI(bot).send_text(CHANNEL, "x")

    async def test_pins_iterate(self, api, channel):
        async def pins():
            yield make_message(1, "a")
            yield make_message(2, "b", [make_attachment(3)])

        channel.pins = Mock(return_value=pins())
        result = await api.get_pinned_messages(CHANNEL)
        assert [m.message_id for m in result] == [1, 2]
        assert result[1].document.size == 3

    async def test_pin(self, api, channel):
        message = make_message(4)
        channel.fetch_message.return_value = message
        await api.pin_message(CHANNEL, 4)
        message.pin.assert_awaited_once()


class TestDelete:
    async def test_recent_messages_are_bulk_deleted(self, api, channel):
        now = datetime.now(timezone.utc)
        recent = [
            snowflake(now - timedelta(days=1)),
            snowflake(now - timedelta(days=2)),
        ]
        await api.delete_messages(CHANNEL, recent)
        channel.delete_messages.assert_awaited_once()
        ids = [obj.id for obj in channel.delete_messages.call_args.args[0]]
        assert ids == recent

    async def test_old_messages_are_deleted_one_by_one(self, api, channel):
        now = datetime.now(timezone.utc)
        old = [snowflake(now - timedelta(days=20)), snowflake(now - timedelta(days=15))]
        await api.delete_messages(CHANNEL, old)
        channel.delete_messages.assert_not_awaited()
        assert channel.get_partial_message.call_count == 2

    async def test_single_recent_message_is_not_bulk_deleted(self, api, channel):
        now = datetime.now(timezone.utc)
        await api.delete_messages(CHANNEL, [snowflake(now)])
        channel.delete_messages.assert_not_awaited()
        assert channel.get_partial_message.call_count == 1

    async def test_bulk_batches_of_100(self, api, channel):
        now = datetime.now(timezone.utc)
        ids = [snowflake(now - timedelta(seconds=i)) for i in range(150)]
        await api.delete_messages(CHANNEL, ids)
        assert channel.delete_messages.await_count == 2

    async def test_bulk_not_found_falls_back_to_single_deletes(self, api, channel):
        now = datetime.now(timezone.utc)
        ids = [snowflake(now), snowflake(now - timedelta(seconds=1))]
        channel.delete_messages.side_effect = discord.NotFound(Mock(status=404), "gone")
        await api.delete_messages(CHANNEL, ids)
        assert channel.get_partial_message.call_count == 2

    async def test_single_delete_of_a_gone_message(self, api, channel):
        channel.get_partial_message.return_value.delete.side_effect = discord.NotFound(
            Mock(status=404), "gone"
        )
        await api.delete_messages(CHANNEL, [snowflake(datetime.now(timezone.utc))])


class TestDownload:
    @pytest.fixture
    def session(self, api, mocker):
        session = Mock()
        session.closed = False
        session.get = AsyncMock()
        mocker.patch.object(api, "_session", AsyncMock(return_value=session))
        return session

    async def collect(self, chunks) -> bytes:
        return b"".join([c async for c in chunks])

    async def test_full_download(self, api, channel, session):
        body = b"0123456789"
        channel.fetch_message.return_value = make_message(1, "", [make_attachment(10)])
        session.get.return_value = FakeResponse(200, body)

        chunks, size = await api.download(CHANNEL, 1, 0, -1)

        assert size == 10
        assert await self.collect(chunks) == body
        assert "Range" not in session.get.call_args.kwargs["headers"]

    async def test_range_honoured(self, api, channel, session):
        channel.fetch_message.return_value = make_message(1, "", [make_attachment(10)])
        session.get.return_value = FakeResponse(206, b"2345")

        chunks, size = await api.download(CHANNEL, 1, 2, 5)

        assert size == 4
        assert await self.collect(chunks) == b"2345"
        assert session.get.call_args.kwargs["headers"]["Range"] == "bytes=2-5"

    async def test_range_ignored_is_sliced(self, api, channel, session):
        channel.fetch_message.return_value = make_message(1, "", [make_attachment(10)])
        response = FakeResponse(200, b"0123456789", chunk=3)
        session.get.return_value = response

        chunks, size = await api.download(CHANNEL, 1, 2, 7)

        assert size == 6
        assert await self.collect(chunks) == b"234567"
        assert response.closed

    async def test_end_is_clamped(self, api, channel, session):
        channel.fetch_message.return_value = make_message(1, "", [make_attachment(10)])
        session.get.return_value = FakeResponse(206, b"89")
        _, size = await api.download(CHANNEL, 1, 8, 100)
        assert size == 2
        assert session.get.call_args.kwargs["headers"]["Range"] == "bytes=8-9"

    async def test_cdn_error(self, api, channel, session):
        channel.fetch_message.return_value = make_message(1, "", [make_attachment(10)])
        session.get.return_value = FakeResponse(403, b"")
        with pytest.raises(TechnicalError, match="403"):
            await api.download(CHANNEL, 1, 0, -1)

    async def test_no_attachment(self, api, channel, session):
        channel.fetch_message.return_value = make_message(1, "text only")
        with pytest.raises(TechnicalError, match="no attachment"):
            await api.download(CHANNEL, 1, 0, -1)

    async def test_bad_range(self, api, channel, session):
        channel.fetch_message.return_value = make_message(1, "", [make_attachment(10)])
        with pytest.raises(TechnicalError, match="Invalid range"):
            await api.download(CHANNEL, 1, 5, 2)

    async def test_url_is_taken_from_the_fresh_message(self, api, channel, session):
        # Signed CDN URLs expire; the download must use the URL of the
        # message it just fetched, never a stored one.
        channel.fetch_message.return_value = make_message(
            1, "", [make_attachment(4, url="https://cdn.example/fresh?ex=2")]
        )
        session.get.return_value = FakeResponse(200, b"abcd")
        await api.download(CHANNEL, 1, 0, -1)
        assert session.get.call_args.args[0] == "https://cdn.example/fresh?ex=2"


class TestClose:
    async def test_close(self, api):
        await api.close()
        api._bot.close.assert_awaited_once()


def server_error(status: int = 503) -> discord.DiscordServerError:
    response = Mock()
    response.status = status
    response.reason = "Service Unavailable"
    return discord.DiscordServerError(response, "upstream connect error")


def make_bot(
    login_error: Optional[Exception] = None, connect_error: Optional[Exception] = None
) -> Mock:
    """A discord.Client stand-in whose gateway session stays open."""
    bot = Mock()
    bot.event = lambda fn: fn
    bot.user = Mock()
    bot.user.name = "dcfs"
    bot.login = AsyncMock(side_effect=login_error)
    bot.close = AsyncMock()

    async def connect():
        if connect_error is not None:
            raise connect_error
        await asyncio.Event().wait()

    async def wait_until_ready():
        if connect_error is not None:
            await asyncio.Event().wait()

    bot.connect = connect
    bot.wait_until_ready = wait_until_ready
    return bot


class TestLogin:
    @pytest.fixture
    def clients(self, mocker):
        bots: List[Mock] = []
        mocker.patch(
            "tgdcfs.backends.discord.client.discord.Client",
            side_effect=lambda **_: bots.pop(0),
        )
        mocker.patch("tgdcfs.backends.discord.client.asyncio.sleep", AsyncMock())
        return bots

    async def test_logs_in(self, clients):
        bot = make_bot()
        clients.append(bot)
        assert await login_as_bot("token") is bot
        bot.login.assert_awaited_once_with("token")
        bot.close.assert_not_awaited()

    async def test_retries_a_server_error(self, clients):
        failing = make_bot(login_error=server_error())
        bot = make_bot()
        clients.extend([failing, bot])
        assert await login_as_bot("token", retry_interval=0) is bot
        failing.close.assert_awaited_once()

    async def test_retries_a_refused_connection(self, clients):
        failing = make_bot(login_error=ConnectionRefusedError("refused"))
        bot = make_bot()
        clients.extend([failing, bot])
        assert await login_as_bot("token", retry_interval=0) is bot

    async def test_invalid_token_is_not_retried(self, clients):
        failing = make_bot(login_error=discord.LoginFailure("Improper token"))
        clients.extend([failing, make_bot()])
        with pytest.raises(discord.LoginFailure):
            await login_as_bot("token")
        failing.close.assert_awaited_once()
        assert len(clients) == 1

    async def test_gives_up_after_max_attempts(self, clients):
        bots = [make_bot(login_error=server_error()) for _ in range(3)]
        clients.extend(bots)
        with pytest.raises(TechnicalError, match="after 3 attempts"):
            await login_as_bot("token", max_attempts=3, retry_interval=0)
        for bot in bots:
            bot.close.assert_awaited_once()

    async def test_failed_gateway_connection_is_raised(self, clients):
        failing = make_bot(connect_error=discord.LoginFailure("gateway"))
        clients.append(failing)
        with pytest.raises(discord.LoginFailure):
            await login_as_bot("token")
        failing.close.assert_awaited_once()
