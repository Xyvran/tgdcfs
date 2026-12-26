"""Logins and store construction for the Telegram backend."""

import asyncio
import logging

from python_socks import ProxyError

from tgdcfs.config import Config, StoreConfig
from tgdcfs.errors import TechnicalError
from tgdcfs.net.proxy import is_proxy_network_error, proxy_address_hint

from .impl import pyrogram, telethon
from .interface import TDLibApi
from .store import TelegramStore

logger = logging.getLogger(__name__)


async def login(config: Config) -> TDLibApi:
    """Log the configured bots (and the optional user account) in."""
    proxy = config.proxy.telegram
    if proxy is None:
        return await _login(config)
    try:
        return await _login(config)
    except (OSError, asyncio.TimeoutError, ProxyError) as ex:
        # Only network failures can come from the proxy; config, auth and
        # file errors (such as an unreadable session file) pass through
        # unchanged. The library's own error rarely says that a proxy was
        # involved.
        if not is_proxy_network_error(ex):
            raise
        message = f"Telegram login through proxy {proxy.masked()} failed: {ex}"
        if hint := await proxy_address_hint(proxy):
            message += f". {hint}"
        raise TechnicalError(message) from ex


async def _login(config: Config) -> TDLibApi:
    if config.telegram.lib == "pyrogram":
        return TDLibApi(
            account=(
                pyrogram.PyrogramAPI(await pyrogram.login_as_account(config))
                if config.telegram.account
                else None
            ),
            bots=[
                pyrogram.PyrogramAPI(bot)
                for bot in await pyrogram.login_as_bots(config)
            ],
        )

    account = None
    if config.telegram.account:
        account_client = await telethon.login_as_account(config)
        account = telethon.TelethonAPI(
            account_client,
            await telethon.open_extra_connections(config, account_client),
        )

    bots = []
    for bot in await telethon.login_as_bots(config):
        bots.append(
            telethon.TelethonAPI(
                bot, await telethon.open_extra_connections(config, bot)
            )
        )

    return TDLibApi(account=account, bots=bots)


async def create_store(
    store_cfg: StoreConfig, config: Config, tdlib_api: TDLibApi
) -> TelegramStore:
    """Bind a store config to a live channel through the logged-in bots."""
    resolved = await tdlib_api.next_bot.resolve_channel_id(store_cfg.channel)
    premium_upload = bool(
        config.telegram.account
        and config.telegram.account.used_to_upload
        and tdlib_api.account is not None
        and (await tdlib_api.account.get_me()).is_premium
    )
    return TelegramStore(
        tdlib_api, resolved, key=store_cfg.key, premium_upload=premium_upload
    )
