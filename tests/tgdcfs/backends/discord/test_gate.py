"""The Discord gate: a ban stops every request and is not retried."""

import asyncio
from typing import List
from unittest.mock import AsyncMock, Mock

import pytest

from tgdcfs.backends.discord import factory
from tgdcfs.backends.discord.client import is_transient, login_as_bot
from tgdcfs.backends.discord.gate import (
    BAN_BACKOFF_SECONDS,
    DiscordBlocked,
    DiscordGate,
    is_ban,
    retry_after,
)
from tgdcfs.backends.discord.store import DiscordStore
from tgdcfs.errors import TechnicalError
from tgdcfs.utils.message_cache import channel_cache
from tests.tgdcfs.backends.discord.test_client import make_bot
from tests.tgdcfs.backends.discord.test_store import CHANNEL, FakeBot, RateLimited


class Banned(Exception):
    """What discord.py raises for Cloudflare's ban of the address."""

    status = 429

    def __init__(self, retry: str = ""):
        super().__init__(
            "429 Too Many Requests (error code: 0): You are being blocked from "
            "accessing our API temporarily due to exceeding our rate limits "
            "frequently."
        )
        self.response = Mock()
        self.response.headers = {"Retry-After": retry} if retry else {}


@pytest.fixture(autouse=True)
def clear_cache():
    channel_cache(CHANNEL).id._lru.clear()
    yield
    channel_cache(CHANNEL).id._lru.clear()


@pytest.fixture
def clock(mocker):
    return mocker.patch(
        "tgdcfs.backends.discord.gate.time.monotonic", return_value=1000.0
    )


class TestBanDetection:
    def test_a_ban_is_told_from_a_rate_limit(self):
        assert is_ban(Banned())
        assert not is_ban(RateLimited())
        assert not is_ban(Exception("blocked from accessing our API"))

    def test_a_ban_is_not_transient(self):
        assert not is_transient(Banned())
        assert not is_transient(DiscordBlocked("shut"))
        assert is_transient(RateLimited())

    def test_retry_after(self):
        assert retry_after(Banned("120")) == 120.0
        assert retry_after(Banned()) is None
        assert retry_after(RateLimited()) is None


class TestGate:
    def test_a_ban_shuts_the_gate_for_the_retry_after(self, clock):
        gate = DiscordGate()
        gate.trip(Banned("300"))
        assert gate.blocked_for() == 300.0
        with pytest.raises(DiscordBlocked):
            gate.check()
        clock.return_value = 1301.0
        gate.check()

    def test_the_backoff_doubles_and_resets_after_a_success(self, clock):
        gate = DiscordGate()
        gate.trip(Banned())
        assert gate.blocked_for() == BAN_BACKOFF_SECONDS
        clock.return_value += BAN_BACKOFF_SECONDS + 1
        gate.trip(Banned())
        assert gate.blocked_for() == 2 * BAN_BACKOFF_SECONDS

        clock.return_value += 2 * BAN_BACKOFF_SECONDS + 1
        gate.succeeded()
        gate.trip(Banned())
        assert gate.blocked_for() == BAN_BACKOFF_SECONDS

    def test_bans_of_requests_in_flight_do_not_extend_it(self, clock):
        gate = DiscordGate()
        gate.trip(Banned())
        clock.return_value += 10
        gate.trip(Banned())
        assert gate.blocked_for() == BAN_BACKOFF_SECONDS - 10

    async def test_requests_in_flight_are_capped(self):
        gate = DiscordGate(max_concurrent_requests=2)
        running: List[int] = []
        peak = 0
        release = asyncio.Event()

        async def one():
            nonlocal peak
            async with gate.request():
                running.append(1)
                peak = max(peak, len(running))
                await release.wait()
                running.pop()

        tasks = [asyncio.create_task(one()) for _ in range(5)]
        for _ in range(10):
            await asyncio.sleep(0)
        assert peak == 2
        release.set()
        await asyncio.gather(*tasks)

    async def test_a_ban_inside_a_request_shuts_the_gate(self):
        gate = DiscordGate()
        with pytest.raises(DiscordBlocked):
            async with gate.request():
                raise Banned()
        assert gate.blocked_for() > 0


class TestStore:
    @pytest.fixture
    def store(self, bot):
        return DiscordStore(
            [bot], CHANNEL, max_part_bytes=10, retry_interval=0.0, max_retries=3
        )

    @pytest.fixture
    def bot(self):
        return FakeBot()

    async def test_a_ban_is_not_retried(self, store, bot):
        mid = bot._add(data=b"0123456789", name="f")
        bot.fail_next["get_messages"] = [Banned()] * 3
        with pytest.raises(DiscordBlocked):
            await store.get_messages([mid])
        assert bot.calls.count("get_messages") == 1

    async def test_nothing_is_sent_while_the_gate_is_shut(self, store, bot):
        mid = bot._add(data=b"0123456789", name="f")
        bot.fail_next["get_messages"] = [Banned()]
        with pytest.raises(DiscordBlocked):
            await store.get_messages([mid])
        bot.calls.clear()

        with pytest.raises(DiscordBlocked):
            await store.download_file(mid, 0, -1)
        assert bot.calls == []

    async def test_a_store_without_bots_fails_fast(self):
        store = DiscordStore([], CHANNEL, retry_interval=0.0, max_retries=3)
        with pytest.raises(TechnicalError, match="no bot is logged in"):
            await store.get_messages([1])

    async def test_bots_that_log_in_late_are_used(self, bot):
        bots: list = []
        store = DiscordStore(bots, CHANNEL, retry_interval=0.0, max_retries=3)
        mid = bot._add(data=b"0123456789", name="f")
        bots.append(bot)
        assert (await store.get_messages([mid]))[0] is not None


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

    async def test_a_banned_login_is_not_retried(self, clients):
        failing = make_bot(login_error=Banned())
        clients.extend([failing, make_bot()])
        with pytest.raises(DiscordBlocked):
            await login_as_bot("token")
        failing.close.assert_awaited_once()
        assert len(clients) == 1


def make_config(tokens: int = 2) -> Mock:
    config = Mock()
    config.discord.bot_tokens = [f"t{i}" for i in range(tokens)]
    config.discord.max_concurrent_requests = 4
    config.proxy.discord = None
    return config


class TestDeferredLogin:
    @pytest.fixture
    def logins(self, mocker):
        """Tokens whose login fails; the others log in."""
        failing: dict = {}

        async def fake_login(token, proxy=None):
            if (error := failing.get(token)) is not None:
                raise error
            client = Mock()
            client.user.name = token
            return client

        mocker.patch.object(factory, "login_as_bot", side_effect=fake_login)
        return failing

    async def test_without_defer_a_failed_login_is_raised(self, logins):
        logins["t0"] = TechnicalError("down")
        with pytest.raises(TechnicalError):
            await factory.login(make_config())

    async def test_an_invalid_token_is_raised_even_with_defer(self, logins):
        logins["t0"] = ValueError("Improper token")
        with pytest.raises(ValueError):
            await factory.login(make_config(), defer=True)

    async def test_a_ban_starts_without_bots_and_logs_in_later(
        self, logins, mocker, clock
    ):
        sleeps: List[float] = []

        async def no_sleep(seconds):
            sleeps.append(seconds)
            clock.return_value += seconds
            logins.clear()

        mocker.patch.object(factory.asyncio, "sleep", side_effect=no_sleep)
        logins["t0"] = DiscordBlocked("banned")
        logins["t0"].__cause__ = Banned("90")

        pool = await factory.login(make_config(), defer=True)

        assert pool.bots == []
        assert pool.gate.blocked_for() > 0
        assert pool.pending is not None
        await pool.pending
        assert [bot.name for bot in pool.bots] == ["t0", "t1"]
        assert sleeps[0] == 90

    async def test_bots_that_made_it_are_kept(self, logins, mocker):
        mocker.patch.object(factory.asyncio, "sleep", AsyncMock())
        logins["t1"] = TechnicalError("down")
        pool = await factory.login(make_config(), defer=True)
        assert [bot.name for bot in pool.bots] == ["t0"]
        await pool.close()
