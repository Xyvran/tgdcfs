"""Every place that opens a connection receives the configured proxy."""

import socket
from typing import List
from unittest.mock import AsyncMock, Mock

import discord
import pytest
import requests
from aiohttp_socks import ProxyConnector
from github import Auth, Github
from github.Requester import (
    HTTPRequestsConnectionClass,
    HTTPSRequestsConnectionClass,
    Requester,
)
from python_socks import ProxyError

from tgdcfs.backends.discord import client as discord_client
from tgdcfs.backends.discord.client import DiscordBotAPI, login_as_bot
from tgdcfs.backends.telegram import factory as telegram_factory
from tgdcfs.backends.telegram.impl import pyrogram as pyro_impl
from tgdcfs.backends.telegram.impl import telethon as tl_impl
from tgdcfs.config import BotConfig, Config, TelegramConfig, TransferConfig
from tgdcfs.errors import TechnicalError
from tgdcfs.net import github_proxy
from tgdcfs.net.github_proxy import install_github_proxy
from tgdcfs.net.proxy import ProxiesConfig, parse_proxy

SOCKS = parse_proxy("socks5h://user:secret@proxy.example:1080", "proxy.test")


def telegram_config(lib: str = "telethon", proxy=SOCKS) -> Config:
    return Config(
        telegram=TelegramConfig(
            api_id=1,
            api_hash="hash",
            account=None,
            bot=BotConfig(token="11:a", tokens=["11:a", "22:b"], session_file="s"),
            private_file_channel=[],
            lib=lib,  # type: ignore[arg-type]
            delete_messages_on_remove=False,
            redundancy=None,
        ),
        tgdcfs=Mock(),
        proxy=ProxiesConfig(telegram=proxy),
    )


def fake_telegram_client(mocker, *_args, **_kwargs):
    client = mocker.MagicMock()
    client.connect = AsyncMock()
    client.start = AsyncMock()
    client.get_me = AsyncMock(return_value=None)
    client.session.save.return_value = "session"
    return client


class TestTelethon:
    async def test_bots_get_the_proxy(self, mocker, tmp_path):
        config = telegram_config()
        config.telegram.bot.session_file = str(tmp_path)
        built = mocker.patch.object(
            tl_impl,
            "TelegramClient",
            side_effect=lambda *a, **kw: fake_telegram_client(mocker),
        )
        await tl_impl.login_as_bots(config)
        assert built.call_count == 2
        for call in built.call_args_list:
            assert call.kwargs["proxy"]["addr"] == "proxy.example"
            assert call.kwargs["proxy"]["rdns"] is True

    async def test_stored_bot_session_gets_the_proxy(self, mocker, tmp_path):
        config = telegram_config()
        config.telegram.bot.session_file = str(tmp_path)
        (tmp_path / "11.session").write_text("stored")
        (tmp_path / "22.session").write_text("stored")
        mocker.patch.object(tl_impl, "StringSession")
        built = mocker.patch.object(
            tl_impl,
            "TelegramClient",
            side_effect=lambda *a, **kw: fake_telegram_client(mocker),
        )
        await tl_impl.login_as_bots(config)
        assert all("proxy" in call.kwargs for call in built.call_args_list)

    async def test_extra_connections_get_the_proxy(self, mocker):
        config = telegram_config()
        app = Mock()
        app.tgdcfs.transfer = TransferConfig.from_dict({"connection_pool_size": 3})
        mocker.patch.object(tl_impl, "get_config", return_value=app)
        mocker.patch.object(tl_impl, "StringSession")
        built = mocker.patch.object(
            tl_impl,
            "TelegramClient",
            side_effect=lambda *a, **kw: fake_telegram_client(mocker),
        )
        client = Mock()
        client.session.save.return_value = "session"
        assert len(await tl_impl.open_extra_connections(config, client)) == 2
        for call in built.call_args_list:
            assert call.kwargs["proxy"]["addr"] == "proxy.example"

    async def test_direct_without_proxy(self, mocker, tmp_path):
        config = telegram_config(proxy=None)
        config.telegram.bot.session_file = str(tmp_path)
        built = mocker.patch.object(
            tl_impl,
            "TelegramClient",
            side_effect=lambda *a, **kw: fake_telegram_client(mocker),
        )
        await tl_impl.login_as_bots(config)
        assert all(call.kwargs == {} for call in built.call_args_list)


class TestPyrofork:
    async def test_bots_get_the_proxy(self, mocker, tmp_path):
        config = telegram_config(lib="pyrogram")
        config.telegram.bot.session_file = str(tmp_path)

        def client(*_a, **_kw):
            c = mocker.MagicMock()
            c.start = AsyncMock()
            c.get_me = AsyncMock(return_value=None)
            c.export_session_string = AsyncMock(return_value="session")
            return c

        built = mocker.patch.object(pyro_impl, "Client", side_effect=client)
        await pyro_impl.login_as_bots(config)
        assert built.call_count == 2
        for call in built.call_args_list:
            assert call.kwargs["proxy"] == {
                "scheme": "socks5",
                "hostname": "proxy.example",
                "port": 1080,
                "username": "user",
                "password": "secret",
            }


class TestTelegramLoginErrors:
    async def test_error_names_the_masked_proxy(self, mocker):
        mocker.patch.object(
            telegram_factory, "_login", AsyncMock(side_effect=ConnectionError("boom"))
        )
        with pytest.raises(TechnicalError) as info:
            await telegram_factory.login(telegram_config())
        message = str(info.value)
        assert "socks5h://user:***@proxy.example:1080" in message
        assert "boom" in message
        assert "secret" not in message

    async def test_loopback_proxy_error_explains_containers(self, mocker):
        mocker.patch.object(
            telegram_factory, "_login", AsyncMock(side_effect=ConnectionError("boom"))
        )
        config = telegram_config(
            proxy=parse_proxy("socks5h://127.0.0.1:40000", "proxy.test")
        )
        with pytest.raises(TechnicalError, match="boom.*is the container itself"):
            await telegram_factory.login(config)

    async def test_non_network_error_is_not_blamed_on_the_proxy(self, mocker):
        mocker.patch.object(
            telegram_factory,
            "_login",
            AsyncMock(side_effect=ValueError("Account configuration is missing")),
        )
        with pytest.raises(ValueError, match="Account configuration"):
            await telegram_factory.login(telegram_config())

    async def test_proxy_error_names_the_proxy(self, mocker):
        mocker.patch.object(
            telegram_factory,
            "_login",
            AsyncMock(side_effect=ProxyError("Connection refused by proxy")),
        )
        with pytest.raises(TechnicalError, match="through proxy"):
            await telegram_factory.login(telegram_config())

    async def test_error_unchanged_without_proxy(self, mocker):
        mocker.patch.object(
            telegram_factory, "_login", AsyncMock(side_effect=ConnectionError("boom"))
        )
        with pytest.raises(ConnectionError):
            await telegram_factory.login(telegram_config(proxy=None))

    async def test_file_error_is_not_blamed_on_the_proxy(self, mocker):
        mocker.patch.object(
            telegram_factory,
            "_login",
            AsyncMock(
                side_effect=PermissionError(13, "Permission denied", "bot.session")
            ),
        )
        with pytest.raises(PermissionError):
            await telegram_factory.login(telegram_config())


def make_bot() -> Mock:
    bot = Mock()
    bot.login = AsyncMock()
    bot.close = AsyncMock()
    bot.connect = AsyncMock()
    bot.wait_until_ready = AsyncMock()
    return bot


class TestDiscord:
    @pytest.fixture
    def clients(self, mocker):
        made: List[dict] = []
        bots: List[Mock] = []

        def build(**kwargs):
            made.append(kwargs)
            return bots.pop(0)

        mocker.patch.object(discord_client.discord, "Client", side_effect=build)
        mocker.patch.object(discord_client.asyncio, "sleep", AsyncMock())
        return bots, made

    async def test_gateway_and_api_use_the_proxy(self, clients):
        bots, made = clients
        bots.append(make_bot())
        await login_as_bot("token", proxy=SOCKS)
        connector = made[0]["connector"]
        try:
            assert isinstance(connector, ProxyConnector)
            assert connector._proxy_host == "proxy.example"
            # Same as discord.py's own connector: no connection cap, IPv4.
            assert connector.limit == 0
            assert connector._family == socket.AF_INET
        finally:
            await connector.close()

    async def test_every_retry_gets_a_fresh_connector(self, clients):
        bots, made = clients
        failing = make_bot()
        failing.login.side_effect = ConnectionRefusedError("refused")
        bots.extend([failing, make_bot()])
        await login_as_bot("token", retry_interval=0, proxy=SOCKS)
        assert made[0]["connector"] is not made[1]["connector"]
        for kwargs in made:
            await kwargs["connector"].close()

    async def test_no_connector_without_proxy(self, clients):
        bots, made = clients
        bots.append(make_bot())
        await login_as_bot("token")
        assert "connector" not in made[0]

    async def test_rejected_token_is_not_blamed_on_the_proxy(self, clients):
        bots, made = clients
        failing = make_bot()
        failing.login.side_effect = discord.LoginFailure("Improper token")
        bots.append(failing)
        with pytest.raises(discord.LoginFailure, match="Improper token"):
            await login_as_bot("token", proxy=SOCKS)
        await made[0]["connector"].close()

    async def test_rejecting_proxy_is_named(self, clients):
        bots, made = clients
        failing = make_bot()
        failing.login.side_effect = ProxyError("Connection refused by proxy")
        bots.append(failing)
        with pytest.raises(TechnicalError, match=r"user:\*\*\*@proxy\.example"):
            await login_as_bot("token", proxy=SOCKS)
        await made[0]["connector"].close()

    async def test_gives_up_naming_the_proxy(self, clients):
        bots, made = clients
        for _ in range(2):
            bot = make_bot()
            bot.login.side_effect = ConnectionRefusedError("refused")
            bots.append(bot)
        with pytest.raises(TechnicalError, match="through proxy .* after 2 attempts"):
            await login_as_bot("token", max_attempts=2, retry_interval=0, proxy=SOCKS)
        for kwargs in made:
            await kwargs["connector"].close()

    async def test_cdn_downloads_use_the_proxy(self):
        api = DiscordBotAPI(Mock(), proxy=SOCKS)
        session = await api._session()
        try:
            assert isinstance(session.connector, ProxyConnector)
        finally:
            await session.close()

    async def test_cdn_downloads_direct_without_proxy(self):
        api = DiscordBotAPI(Mock())
        session = await api._session()
        try:
            assert not isinstance(session.connector, ProxyConnector)
        finally:
            await session.close()


class TestGithub:
    @pytest.fixture(autouse=True)
    def reset(self):
        yield
        install_github_proxy(None)

    @staticmethod
    def connection_classes():
        return (
            Requester._Requester__httpConnectionClass,  # type: ignore[attr-defined]
            Requester._Requester__httpsConnectionClass,  # type: ignore[attr-defined]
        )

    def test_without_proxy_pygithub_is_untouched(self):
        install_github_proxy(None)
        assert self.connection_classes() == (
            HTTPRequestsConnectionClass,
            HTTPSRequestsConnectionClass,
        )

    def test_connections_share_one_proxied_session(self):
        install_github_proxy(SOCKS)
        _, https_cls = self.connection_classes()
        first = https_cls("api.github.com", 443, retry=3, pool_size=4)
        second = https_cls("api.github.com", 443, retry=3, pool_size=4)
        assert first.session is second.session
        session = first.session
        assert session.trust_env is False
        assert session.proxies == {
            "http": "socks5h://user:secret@proxy.example:1080",
            "https": "socks5h://user:secret@proxy.example:1080",
        }
        assert session.get_adapter("https://api.github.com").max_retries.total == 3
        # PyGithub closes connection objects after every request; the
        # shared session must survive that.
        first.close()
        assert github_proxy._session is session

    @pytest.mark.parametrize("var", ["REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"])
    def test_ca_bundle_variables_are_honoured(self, monkeypatch, var):
        monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
        monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
        monkeypatch.setenv(var, "/etc/corp-ca.pem")
        install_github_proxy(SOCKS)
        _, https_cls = self.connection_classes()
        connection = https_cls("api.github.com", 443)
        # PyGithub sends verify=connection.verify with every request, which
        # wins over session.verify, so the bundle must be on the connection.
        assert connection.verify == "/etc/corp-ca.pem"

    def test_explicit_verify_wins_over_ca_bundle(self, monkeypatch):
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/corp-ca.pem")
        install_github_proxy(SOCKS)
        _, https_cls = self.connection_classes()
        assert https_cls("api.github.com", 443, verify=False).verify is False

    def test_default_verification_without_ca_bundle(self, monkeypatch):
        monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
        monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
        install_github_proxy(SOCKS)
        _, https_cls = self.connection_classes()
        assert https_cls("api.github.com", 443).verify is True

    def test_requests_go_to_the_proxy(self, mocker):
        install_github_proxy(SOCKS)
        sent = mocker.patch.object(
            requests.Session,
            "send",
            side_effect=requests.exceptions.ProxyError("no proxy here"),
        )
        gh = Github(auth=Auth.Token("token"), retry=None)
        with pytest.raises(requests.exceptions.ProxyError):
            gh.get_repo("owner/repo")
        assert sent.call_args.kwargs["proxies"]["https"].startswith("socks5h://")

    def test_reset_and_change(self):
        install_github_proxy(SOCKS)
        _, https_cls = self.connection_classes()
        old = https_cls("api.github.com", 443).session
        other = parse_proxy("http://other:3128", "proxy.github")
        install_github_proxy(other)
        _, https_cls = self.connection_classes()
        new = https_cls("api.github.com", 443).session
        assert new is not old
        assert new.proxies["https"] == "http://other:3128"
        install_github_proxy(None)
        assert github_proxy._session is None
