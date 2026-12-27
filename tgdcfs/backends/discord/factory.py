"""Logins and store construction for the Discord backend."""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import List, Optional

from tgdcfs.config import Config, StoreConfig
from tgdcfs.errors import TechnicalError

from .client import DiscordBotAPI, login_as_bot
from .gate import DiscordBlocked, DiscordGate
from .store import DiscordStore

logger = logging.getLogger(__name__)

# Waits between background logins of the bots that failed at the start;
# doubled after every failed round up to the maximum.
LOGIN_RETRY_SECONDS = 60.0
LOGIN_RETRY_MAX_SECONDS = 1800.0


@dataclass
class DiscordPool:
    """The bots of the process and the gate all their requests pass.

    ``bots`` is shared with every store, so a bot that logs in late is
    used by all of them from then on.
    """

    gate: DiscordGate
    bots: List[DiscordBotAPI] = field(default_factory=list)
    pending: Optional["asyncio.Task[None]"] = None

    async def close(self) -> None:
        if self.pending is not None:
            self.pending.cancel()


async def _login(token: str, config: Config, gate: DiscordGate) -> DiscordBotAPI:
    proxy = config.proxy.discord
    gate.check()
    try:
        client = await login_as_bot(token, proxy=proxy)
    except DiscordBlocked as ex:
        gate.trip(ex.__cause__ or ex)
        raise
    return DiscordBotAPI(
        client, name=client.user.name if client.user else "", proxy=proxy
    )


async def login(config: Config, defer: bool = False) -> DiscordPool:
    """Log every configured bot in.

    With ``defer`` a bot that cannot log in for now (Discord unreachable
    or banning the address) does not stop the start: the pool is returned
    with the bots that made it and the others keep trying in the
    background. An invalid token is raised either way.
    """
    if config.discord is None:
        raise ValueError("configuration block 'backends.discord' is missing")
    pool = DiscordPool(gate=DiscordGate(config.discord.max_concurrent_requests))
    failed: List[str] = []
    for token in config.discord.bot_tokens:
        if failed:
            # The cause of the first failure holds for the next bots too;
            # asking again would only add requests.
            failed.append(token)
            continue
        try:
            pool.bots.append(await _login(token, config, pool.gate))
        except TechnicalError as ex:
            if not defer:
                await _close_all(pool.bots)
                raise
            logger.warning(
                f"Discord login failed ({ex}); starting without "
                f"{len(config.discord.bot_tokens) - len(pool.bots)} Discord bot(s), "
                f"retrying in the background"
            )
            failed.append(token)
        except Exception:
            # Do not leave the bots that already made it logged in.
            await _close_all(pool.bots)
            raise
    if failed:
        pool.pending = asyncio.get_running_loop().create_task(
            _login_later(failed, config, pool)
        )
    return pool


async def _login_later(tokens: List[str], config: Config, pool: DiscordPool) -> None:
    delay = LOGIN_RETRY_SECONDS
    while tokens:
        await asyncio.sleep(max(delay, pool.gate.blocked_for()))
        await pool.gate.wait_open()
        while tokens:
            try:
                bot = await _login(tokens[0], config, pool.gate)
            except TechnicalError as ex:
                logger.warning(f"Discord login failed again ({ex})")
                delay = min(delay * 2, LOGIN_RETRY_MAX_SECONDS)
                break
            except Exception as ex:
                logger.error(f"Discord login failed for good ({ex}); giving up")
                return
            tokens.pop(0)
            pool.bots.append(bot)
            logger.info(
                f"Discord: {bot.name} joined late ({len(tokens)} still logged out)"
            )


async def _close_all(bots: List[DiscordBotAPI]) -> None:
    for bot in bots:
        await bot.close()


async def create_store(
    store_cfg: StoreConfig, config: Config, pool: DiscordPool
) -> DiscordStore:
    """Bind a store config to a Discord channel through the logged-in bots."""
    if config.discord is None:
        raise ValueError("configuration block 'backends.discord' is missing")
    try:
        channel_id = int(store_cfg.channel)
    except ValueError:
        raise ValueError(
            f"stores.{store_cfg.name}: Discord channel ids are numeric, "
            f"got '{store_cfg.channel}'"
        )
    discord_cfg = config.discord
    return DiscordStore(
        pool.bots,
        channel_id,
        key=store_cfg.key,
        max_part_bytes=discord_cfg.max_file_size_bytes,
        delete_on_remove=discord_cfg.delete_messages_on_remove,
        max_retries=discord_cfg.upload_max_retries,
        retry_interval=discord_cfg.upload_retry_interval,
        max_concurrent_uploads=discord_cfg.max_concurrent_uploads,
        max_concurrent_downloads=discord_cfg.max_concurrent_downloads,
        gate=pool.gate,
    )
