"""Reads while both Telegram stores flood, with a Discord replica left.

The shape of a restart in a flood storm: the primary and its Telegram
mirror share the bots and stop answering together, the descriptor's
mirror copies are not referenced (``github_repo`` metadata keeps no
``mirrors`` on the file ref), and only the Discord replica can serve.
"""

from typing import cast

import pytest

from tgdcfs.backends.base import IStore
from tgdcfs.core.api import FileApi, FileDescApi, MetaDataApi
from tgdcfs.core.mirror import MirrorGroup, MirrorStore
from tgdcfs.core.model import TGFSDirectory
from tgdcfs.core.repository.impl import (
    PinnedMessageMetadataRepository,
    StoreFDRepository,
    StoreFileContentRepository,
)
from tgdcfs.core.repository.impl.fd.text_cache import FDTextCache
from tgdcfs.reqres import FileMessageFromBuffer
from tests.fakes.store import FakeStore

DATA = b"abcdefghijklmnopqrstuvwxyz0123456789" * 100  # 3600 bytes


class Stack:
    """One tgdcfs process over shared stores; a new one is a restart."""

    def __init__(self, primary: FakeStore, mirrors: list, cache_path: str):
        self.primary = primary
        self.group = MirrorGroup(
            primary=primary,
            stores=[MirrorStore(key=m.key, store=m) for m in mirrors],
            mode="auto",
            strict=True,
        )
        self.text_cache = FDTextCache(cache_path)
        self.fc_repo = StoreFileContentRepository(primary, mirror_group=self.group)
        self.fd_repo = StoreFDRepository(
            primary, mirror_group=self.group, text_cache=self.text_cache
        )
        self.metadata_api = MetaDataApi(
            PinnedMessageMetadataRepository(
                primary, self.fc_repo, mirror_group=self.group
            )
        )
        self.file_api = FileApi(
            self.metadata_api,
            FileDescApi(self.fd_repo, self.fc_repo),
            cast(IStore, primary),
            mirror_group=self.group,
        )

    async def init(self) -> "Stack":
        await self.metadata_api.init()
        return self

    @property
    def root(self) -> TGFSDirectory:
        return self.metadata_api.get_root_directory()

    async def read(self, name: str) -> bytes:
        fr = self.root.find_file(name)
        # ``github_repo`` metadata does not keep the descriptor's mirrors.
        fr.mirrors = {}
        stream = await self.file_api.retrieve(fr, 0, -1, name)
        return b"".join([chunk async for chunk in stream])


@pytest.fixture
def stores():
    primary = FakeStore(key="tg:1", backend_name="telegram", max_part_bytes=2048)
    tg_mirror = FakeStore(key="tg:2", backend_name="telegram", max_part_bytes=2048)
    # Smaller parts than the primary's: the Discord copy is a replica.
    discord = FakeStore(
        key="dc:9", backend_name="discord", max_part_bytes=1024, server_copy=False
    )
    return primary, tg_mirror, discord


async def written(stores, cache_path) -> Stack:
    primary, tg_mirror, discord = stores
    stack = await Stack(primary, [tg_mirror, discord], cache_path).init()
    await stack.file_api.upload(
        stack.root, FileMessageFromBuffer.new(buffer=DATA, name="a.bin")
    )
    return stack


def flood(*stores: FakeStore) -> None:
    for store in stores:
        store.fail.update({"get_messages", "download_file"})


class TestFloodAfterRestart:
    async def test_cached_descriptor_leads_to_the_discord_replica(
        self, stores, tmp_path
    ):
        primary, tg_mirror, discord = stores
        path = str(tmp_path / "fd.sqlite")
        first = await written(stores, path)
        fd = await first.fd_repo.get(first.root.find_file("a.bin"))
        assert "dc:9" in fd.get_latest_version().replicas
        assert await first.read("a.bin") == DATA
        first.text_cache.close()

        restarted = await Stack(primary, [tg_mirror, discord], path).init()
        flood(primary, tg_mirror)

        assert await restarted.read("a.bin") == DATA
        assert restarted.group.primary_dead()

    async def test_without_a_cached_descriptor_the_file_is_not_found(
        self, stores, tmp_path
    ):
        primary, tg_mirror, discord = stores
        await written(stores, str(tmp_path / "first.sqlite"))

        restarted = await Stack(
            primary, [tg_mirror, discord], str(tmp_path / "empty.sqlite")
        ).init()
        flood(primary, tg_mirror)
        fr = restarted.root.find_file("a.bin")
        fr.mirrors = {}

        fd = await restarted.fd_repo.get(fr)
        assert not fd.versions
        assert not fd.complete

    async def test_a_dead_primary_is_not_asked_for_a_cached_descriptor(
        self, stores, tmp_path
    ):
        primary, tg_mirror, _ = stores
        stack = await written(stores, str(tmp_path / "fd.sqlite"))
        assert await stack.read("a.bin") == DATA

        flood(primary, tg_mirror)
        stack.group.mark_dead(primary.key)
        stack.group.mark_dead(tg_mirror.key)
        primary.calls.clear()

        assert await stack.read("a.bin") == DATA
        assert "get_messages" not in primary.calls
        assert "download_file" not in primary.calls

    async def test_a_failing_telegram_mirror_is_marked_dead(self, stores, tmp_path):
        primary, tg_mirror, discord = stores
        stack = await written(stores, str(tmp_path / "fd.sqlite"))

        primary.fail.add("download_file")
        tg_mirror.fail.add("download_file")

        assert await stack.read("a.bin") == DATA
        assert stack.group.dead(primary.key)
        assert stack.group.dead(tg_mirror.key)
        assert not stack.group.dead(discord.key)

    async def test_layouts_put_the_live_replica_first(self, stores, tmp_path):
        primary, tg_mirror, _ = stores
        stack = await written(stores, str(tmp_path / "fd.sqlite"))
        fd = await stack.fd_repo.get(stack.root.find_file("a.bin"))
        version = fd.get_latest_version()

        assert stack.fc_repo._layouts(version)[0].label == "primary"

        stack.group.mark_dead(primary.key)
        layouts = stack.fc_repo._layouts(version)
        # The Telegram mirror is still alive: the primary layout stays
        # first, with the mirror ahead of the dead primary for every part.
        assert layouts[0].label == "primary"
        assert all(
            sources[0][0].key == tg_mirror.key for sources in layouts[0].candidates
        )

        stack.group.mark_dead(tg_mirror.key)
        assert stack.fc_repo._layouts(version)[0].label == "replica dc:9"


class TestStoreBreaker:
    def test_stores_are_marked_dead_one_by_one(self, stores):
        primary, tg_mirror, discord = stores
        group = MirrorGroup(
            primary=primary,
            stores=[MirrorStore(key=m.key, store=m) for m in (tg_mirror, discord)],
        )

        group.mark_dead(tg_mirror.key)

        assert group.dead(tg_mirror.key)
        assert not group.dead(discord.key)
        assert not group.primary_dead()

        group.mark_primary_dead()
        assert group.primary_dead()
        assert group.dead(primary.key)

    def test_a_dead_mark_expires(self, stores, mocker):
        primary, tg_mirror, _ = stores
        group = MirrorGroup(
            primary=primary, stores=[MirrorStore(key=tg_mirror.key, store=tg_mirror)]
        )
        clock = mocker.patch("tgdcfs.core.mirror.time.monotonic", return_value=100.0)

        group.mark_dead(tg_mirror.key)
        clock.return_value = 159.0
        assert group.dead(tg_mirror.key)
        clock.return_value = 161.0
        assert not group.dead(tg_mirror.key)
