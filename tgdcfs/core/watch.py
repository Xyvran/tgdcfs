"""Follow the changes other instances make to a file system
(``metadata.watch``).

A :class:`MetadataWatcher` per file system asks its metadata backend every
few seconds for changes, drops what is cached of descriptors edited
elsewhere, and hands the changes to a :class:`ChangeNotifier`, which posts
them to a webhook so a media server or a mount can refresh exactly the
folders that changed.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import time
from typing import TYPE_CHECKING, Any, Dict, Optional, Set
from urllib.parse import urlsplit

import aiohttp

from tgdcfs.config import ChangeWebhookConfig, MetadataWatchConfig
from tgdcfs.core.model import TreeChanges

if TYPE_CHECKING:
    from tgdcfs.core.client import Client

logger = logging.getLogger(__name__)

# Longest pause between two looks while the backend does not answer.
MAX_POLL_BACKOFF = 300.0

# Changes that keep coming in are reported after this many quiet periods
# at the latest.
MAX_QUIET_PERIODS = 6
WEBHOOK_TIMEOUT = 60.0
WEBHOOK_RETRY_BASE = 5.0
WEBHOOK_RETRY_MAX = 300.0
# A call lists this many files at most; the folders are always complete.
MAX_LISTED_FILES = 1000


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


class ChangeNotifier:
    """Collects changes and posts them to the configured webhook.

    Nothing is dropped while the receiver is down: the changes wait, merged
    with whatever comes in meanwhile, until a call is answered with 2xx.
    They are kept in memory only; the call made after a start therefore
    says ``full``, as nobody knows what changed while the server was down.
    """

    def __init__(self, filesystem: str, config: ChangeWebhookConfig):
        self._filesystem = filesystem
        self._config = config
        # The address may carry a token; only the host goes into the log.
        self._where = urlsplit(config.url).hostname
        self._full = False
        self._files: Dict[str, str] = {}
        self._folders: Set[str] = set()
        self._revision = ""
        self._first = self._last = 0.0
        self._task: Optional["asyncio.Task[None]"] = None
        self.last_error: Optional[str] = None
        self.last_sent: Optional[str] = None

    @property
    def pending(self) -> bool:
        return self._full or bool(self._files or self._folders)

    def add_full(self) -> None:
        self._touch()
        self._full = True
        self._schedule()

    def add(self, changes: TreeChanges) -> None:
        self._touch()
        self._revision = changes.revision
        for path in changes.removed:
            if self._files.get(path) == "added":
                # Came and went before anybody was told.
                del self._files[path]
            else:
                self._files[path] = "removed"
        for path in changes.added:
            known = self._files.get(path)
            self._files[path] = "modified" if known == "removed" else "added"
        for path in changes.modified:
            self._files.setdefault(path, "modified")
        self._folders.update(changes.folders)
        self._schedule()

    def _touch(self) -> None:
        self._last = time.monotonic()
        if not self.pending:
            self._first = self._last

    def _schedule(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        quiet = self._config.quiet_seconds
        failures = 0
        while self.pending:
            due = min(self._last + quiet, self._first + quiet * MAX_QUIET_PERIODS)
            if (wait := due - time.monotonic()) > 0:
                await asyncio.sleep(wait)
                continue
            payload = self._take()
            try:
                await self._post(payload["body"])
            except Exception as ex:
                self._put_back(payload)
                failures += 1
                self.last_error = f"{type(ex).__name__}: {ex}"
                pause = min(WEBHOOK_RETRY_BASE * 2 ** (failures - 1), WEBHOOK_RETRY_MAX)
                log = logger.warning if failures == 1 else logger.debug
                log(
                    f"Change webhook of {self._filesystem} at {self._where} "
                    f"failed, retrying: {self.last_error}"
                )
                await asyncio.sleep(pause)
                continue
            if failures:
                logger.info(
                    f"Change webhook of {self._filesystem} at {self._where} "
                    f"answers again"
                )
            failures = 0
            self.last_error = None
            self.last_sent = _utc_now()

    def _take(self) -> Dict[str, Any]:
        full, files, folders = self._full, self._files, self._folders
        self._full, self._files, self._folders = False, {}, set()
        return {
            "full": full,
            "files": files,
            "folders": folders,
            "body": self._body(full, files, folders),
        }

    def _put_back(self, taken: Dict[str, Any]) -> None:
        self._full |= taken["full"]
        merged: Dict[str, str] = dict(taken["files"])
        for path, kind in self._files.items():
            before = merged.get(path)
            if before == "added" and kind == "removed":
                del merged[path]
            elif before == "added":
                continue
            elif before == "removed" and kind == "added":
                merged[path] = "modified"
            else:
                merged[path] = kind
        self._files = merged
        self._folders |= taken["folders"]

    def _body(
        self, full: bool, files: Dict[str, str], folders: Set[str]
    ) -> Dict[str, Any]:
        def rooted(path: str) -> str:
            # As a WebDAV or SFTP client sees it.
            return f"/{self._filesystem}{path if path != '/' else ''}"

        listed = sorted(files.items())[:MAX_LISTED_FILES]
        return {
            "event": "changed",
            "filesystem": self._filesystem,
            "revision": self._revision,
            "sent_at": _utc_now(),
            "full": full,
            "folders": sorted(rooted(f) for f in folders),
            **{
                kind: [rooted(path) for path, k in listed if k == kind]
                for kind in ("added", "removed", "modified")
            },
            "truncated": len(files) > len(listed),
        }

    async def _post(self, body: Dict[str, Any]) -> None:
        timeout = aiohttp.ClientTimeout(total=WEBHOOK_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                self._config.url,
                json=body,
                headers=self._config.headers,
                # A redirect would turn the POST into a GET.
                allow_redirects=False,
            ) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError(f"HTTP {response.status}")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                logger.debug("Change webhook stopped")
        self._task = None


class MetadataWatcher:
    def __init__(self, client: "Client", config: MetadataWatchConfig):
        self._client = client
        self._config = config
        self.notifier = (
            ChangeNotifier(client.name, config.webhook) if config.webhook else None
        )
        self._task: Optional["asyncio.Task[None]"] = None
        self._failures = 0
        self._last_error: Optional[str] = None
        self._last_check: Optional[str] = None
        self._last_change: Optional[str] = None
        self._revision: Optional[str] = None

    def start(self) -> None:
        if self._task is not None:
            return
        if self.notifier is not None and self._config.webhook is not None:
            if self._config.webhook.on_start:
                self.notifier.add_full()
        self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                logger.debug("Metadata watcher stopped")
            self._task = None
        if self.notifier is not None:
            await self.notifier.stop()

    def status(self) -> Dict[str, Any]:
        """For the manager API; times are UTC."""
        res: Dict[str, Any] = {
            "interval_seconds": self._config.interval_seconds,
            "revision": self._revision,
            "last_check": self._last_check,
            "last_change": self._last_change,
            "last_error": self._last_error,
        }
        if self.notifier is not None:
            res["webhook"] = {
                "pending": self.notifier.pending,
                "last_sent": self.notifier.last_sent,
                "last_error": self.notifier.last_error,
            }
        return res

    async def _run(self) -> None:
        while True:
            await self.check()
            pause = self._config.interval_seconds
            if self._failures:
                pause = max(
                    pause, min(pause * 2 ** min(self._failures, 10), MAX_POLL_BACKOFF)
                )
            await asyncio.sleep(pause)

    async def check(self) -> Optional[TreeChanges]:
        """Take over what changed since the last look; never raises."""
        metadata_api = self._client.metadata_api
        if metadata_api is None:
            return None
        try:
            changes = await metadata_api.pull_changes()
        except Exception as ex:
            self._failures += 1
            self._last_error = f"{type(ex).__name__}: {ex}"
            log = logger.warning if self._failures == 1 else logger.debug
            log(
                f"Could not look for metadata changes of {self._client.name}, "
                f"trying again: {self._last_error}"
            )
            return None
        if self._failures:
            logger.info(f"Following the metadata of {self._client.name} again")
        self._failures = 0
        self._last_error = None
        self._last_check = _utc_now()
        if changes is None:
            return None
        self._revision = changes.revision
        if changes.stale_descriptors:
            self._client.store.forget_cached(changes.stale_descriptors)
        if changes:
            self._last_change = self._last_check
            logger.info(
                f"Metadata of {self._client.name} changed: {len(changes.added)} "
                f"file(s) added, {len(changes.removed)} removed, "
                f"{len(changes.modified)} modified in {len(changes.folders)} folder(s)"
            )
            if self.notifier is not None:
                self.notifier.add(changes)
        return changes
