"""Process-wide guard in front of the Discord API.

Discord answers a client that keeps hitting rate limits with a temporary
ban of its IP address ("You are being blocked from accessing our API
temporarily ..."), a 429 that every bot of the process gets alike. Every
request made while the ban lasts is another invalid request and keeps it
going, so the gate stops all requests until it has passed instead of
letting each caller retry on its own.

The gate also caps how many API requests the process has in flight:
discord.py retries a rate limited request by itself, so a burst of
parallel lookups (a listing right after a restart) turns into many times
as many 429s before a single error reaches tgdcfs.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

from tgdcfs.errors import TechnicalError

logger = logging.getLogger(__name__)

# How long the gate stays shut after a ban without a Retry-After header;
# doubled on every ban that follows within the window, up to the maximum.
BAN_BACKOFF_SECONDS = 60.0
BAN_BACKOFF_MAX_SECONDS = 3600.0

# API requests the process has in flight at most, over all bots.
DEFAULT_MAX_CONCURRENT_REQUESTS = 8

BAN_MARKERS = ("blocked from accessing our api", "error code: 1015")


class DiscordBlocked(TechnicalError):
    """Discord banned this address for now; nothing was sent."""


def is_ban(ex: BaseException) -> bool:
    """Whether ``ex`` is Discord's temporary ban rather than a rate limit.

    A plain rate limit tells the client how long to wait and clears on
    its own; the ban comes from Cloudflare in front of the API, is shared
    by every bot behind the address and is prolonged by every request.
    """
    if getattr(ex, "status", None) != 429:
        return False
    text = str(ex).lower()
    return any(marker in text for marker in BAN_MARKERS)


def retry_after(ex: BaseException) -> Optional[float]:
    """The wait the 429 response asks for, when it names one."""
    response = getattr(ex, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        value = float(headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


class DiscordGate:
    def __init__(self, max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS):
        self._slots = asyncio.Semaphore(max_concurrent_requests)
        self._blocked_until = 0.0
        self._backoff = BAN_BACKOFF_SECONDS

    def blocked_for(self) -> float:
        """Seconds until requests are let through again; 0 when open."""
        return max(0.0, self._blocked_until - time.monotonic())

    def check(self) -> None:
        """Raise :class:`DiscordBlocked` while the gate is shut."""
        if (left := self.blocked_for()) > 0:
            raise DiscordBlocked(
                f"Discord blocked this address; no requests for another {left:.0f}s"
            )

    def trip(self, ex: BaseException) -> None:
        """Shut the gate after the ban ``ex``.

        Bans reported by requests that were already in flight when the
        gate shut do not extend it again.
        """
        if self.blocked_for() > 0:
            return
        wait = retry_after(ex) or self._backoff
        self._blocked_until = time.monotonic() + wait
        self._backoff = min(self._backoff * 2, BAN_BACKOFF_MAX_SECONDS)
        logger.error(
            f"Discord blocked this address ({ex}); "
            f"pausing every Discord request for {wait:.0f}s"
        )

    def succeeded(self) -> None:
        """A request went through: the next ban starts the backoff over."""
        if self.blocked_for() <= 0:
            self._backoff = BAN_BACKOFF_SECONDS

    @asynccontextmanager
    async def request(self) -> AsyncIterator[None]:
        """One API request: refused while shut, otherwise in a slot.

        A ban raised inside shuts the gate and is re-raised as
        :class:`DiscordBlocked`, which callers do not retry.
        """
        self.check()
        async with self._slots:
            # The gate may have shut while this request waited for a slot.
            self.check()
            try:
                yield
            except Exception as ex:
                if is_ban(ex):
                    self.trip(ex)
                    raise DiscordBlocked(f"Discord blocked this address: {ex}") from ex
                raise
        self.succeeded()

    async def wait_open(self) -> None:
        """Sleep until the gate opens."""
        while (left := self.blocked_for()) > 0:
            await asyncio.sleep(left)
