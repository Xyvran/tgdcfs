"""Several instances on one ``github_repo`` tree: ``metadata.watch`` and
``metadata.announce_changes``, through the real PyGithub against a small
GitHub on localhost."""

import asyncio
import datetime
import json
import logging
from typing import Any

import github
import pytest
from aiohttp import web

from tests.fakes.github_server import FakeGithub
from tests.fakes.store import FakeStore
from tgdcfs.backends.discord.store import DiscordStore
from tgdcfs.backends.telegram.store import TelegramStore
from tgdcfs.config import (
    ChangeWebhookConfig,
    Config,
    GithubRepoConfig,
    MetadataWatchConfig,
)
from tgdcfs.core.client import Client
from tgdcfs.core.model import TreeChanges
from tgdcfs.core.ops import Ops
from tgdcfs.core.repository.impl.metadata import github_repo
from tgdcfs.core.repository.impl.metadata.github_repo import tree_sync
from tgdcfs.core.watch import ChangeNotifier, MetadataWatcher
from tgdcfs.reqres import MessageResp
from tgdcfs.utils.message_cache import channel_cache


@pytest.fixture
def gh(monkeypatch, tmp_path):
    fake = FakeGithub()
    paths = iter(range(100))
    monkeypatch.setattr(
        github_repo,
        "Github",
        lambda token: github.Github(
            base_url=fake.url,
            retry=None,
            seconds_between_requests=0,
            seconds_between_writes=0,
        ),
    )
    # Every instance has a data directory of its own.
    monkeypatch.setattr(
        github_repo, "expand_path", lambda p: str(tmp_path / f"{next(paths)}-{p}")
    )
    monkeypatch.setattr(tree_sync, "ANNOUNCE_QUIET", 0.01)
    monkeypatch.setattr(tree_sync, "ANNOUNCE_BACKOFF", 0.0)
    yield fake
    fake.close()


def make_config(metadata=None, listing=None):
    return Config.from_dict(
        {
            "backends": {
                "telegram": {
                    "api_id": 1,
                    "api_hash": "h",
                    "bot": {"token": "t", "session_file": "s"},
                }
            },
            "stores": {"main": {"backend": "telegram", "channel": "1"}},
            "filesystems": {
                "media": {
                    "primary": "main",
                    "metadata": {
                        "type": "github_repo",
                        "github_repo": {
                            "repo": "owner/meta",
                            "commit": "main",
                            "access_token": "x",
                        },
                        **(metadata or {}),
                    },
                }
            },
            "tgdcfs": {
                "users": {},
                "jwt": {"secret": "s", "algorithm": "HS256", "life": 1},
                "server": {"host": "h", "port": 1},
                "listing": {"descriptor_cache": False, **(listing or {})},
            },
        }
    )


class CachingStore(FakeStore):
    """Remembers every message it read, as the real stores do."""

    def __post_init__(self):
        super().__post_init__()
        self.cache = {}

    async def get_messages(self, ids):
        missing = [i for i in ids if i not in self.cache]
        for i, message in zip(missing, await super().get_messages(missing)):
            self.cache[i] = message
        return [self.cache[i] for i in ids]

    async def edit_message_text(self, message_id, message):
        self.cache.pop(message_id, None)
        return await super().edit_message_text(message_id, message)

    def forget_cached(self, message_ids):
        for message_id in message_ids:
            self.cache.pop(message_id, None)


async def start(channel, metadata=None, listing=None):
    config = make_config(metadata, listing)
    store = CachingStore(key="tg:1")
    store.messages = channel  # one channel, a cache per instance

    async def factory(_):
        return store

    return await Client.create(config.filesystems["media"], config, factory)


@pytest.fixture
async def pair(gh):
    """A writing instance and one that follows it."""
    channel: dict = {}
    writer = await start(channel, {"announce_changes": True})
    reader = await start(channel, {"watch": True})
    watcher = MetadataWatcher(reader, MetadataWatchConfig())
    yield writer, reader, watcher
    await writer.metadata_api.close()


async def read(client, path):
    chunks = await Ops(client).download(path, 0, -1, "x")
    return b"".join([c async for c in chunks])


def tree(client):
    res = []

    def walk(directory):
        res.append(directory.absolute_path + "/")
        res.extend(f"{directory.absolute_path}/{f.name}" for f in directory.files)
        for child in directory.children:
            walk(child)

    walk(client.dir_api.root)
    return sorted(res)


async def announced(client):
    await client.metadata_api.close()


class TestFollowing:
    async def test_files_and_folders_of_another_instance_appear(self, pair):
        writer, reader, watcher = pair
        ops = Ops(writer)
        await ops.mkdir("/Films", False)
        await ops.mkdir("/Films/Heat (1995)", False)
        await ops.upload_from_bytes(b"video", "/Films/Heat (1995)/Heat.mkv")

        changes = await watcher.check()

        assert tree(reader) == tree(writer)
        assert await read(reader, "/Films/Heat (1995)/Heat.mkv") == b"video"
        assert changes.added == ["/Films/Heat (1995)/Heat.mkv"]
        assert changes.folders == ["/", "/Films", "/Films/Heat (1995)"]

    async def test_moves_renames_and_deletes(self, pair):
        writer, reader, watcher = pair
        ops = Ops(writer)
        for path in ("/a", "/a/sub", "/b"):
            await ops.mkdir(path, False)
        await ops.upload_from_bytes(b"1", "/a/sub/one.txt")
        await ops.upload_from_bytes(b"2", "/a/two.txt")
        await watcher.check()

        await ops.mv_dir("/a/sub", "/b/moved")
        await ops.mv_file("/a/two.txt", "/b/2.txt")
        await ops.rm_dir("/a", True)
        changes = await watcher.check()

        assert (
            tree(reader)
            == tree(writer)
            == [
                "/",
                "/b/",
                "/b/2.txt",
                "/b/moved/",
                "/b/moved/one.txt",
            ]
        )
        assert await read(reader, "/b/moved/one.txt") == b"1"
        assert changes.removed == ["/a/sub/one.txt", "/a/two.txt"]
        # Only folders that are still there.
        assert changes.folders == ["/", "/b", "/b/moved"]

    async def test_unchanged_objects_survive(self, pair):
        writer, reader, watcher = pair
        ops = Ops(writer)
        await ops.mkdir("/a", False)
        await ops.upload_from_bytes(b"1", "/a/one")
        await watcher.check()
        folder = reader.dir_api.root.find_dir("a")
        ref = folder.find_file("one")

        await ops.upload_from_bytes(b"2", "/a/two")
        await watcher.check()

        assert reader.dir_api.root.find_dir("a") is folder
        assert folder.find_file("one") is ref
        assert [f.name for f in folder.files] == ["one", "two"]

    async def test_a_replaced_file_points_at_the_new_descriptor(self, pair):
        writer, reader, watcher = pair
        ops = Ops(writer)
        await ops.upload_from_bytes(b"old", "/f")
        await watcher.check()

        await ops.rm_file("/f")
        await ops.upload_from_bytes(b"new", "/f")
        await watcher.check()

        assert len(reader.dir_api.root.files) == 1
        assert await read(reader, "/f") == b"new"

    async def test_nothing_new_costs_one_request_answered_304(self, pair, gh):
        _, _, watcher = pair
        await watcher.check()
        await watcher.check()
        gh.requests.clear()

        assert await watcher.check() is None
        assert [(m, s) for m, _, s in gh.requests] == [("GET", 304)]

    async def test_a_change_between_load_and_first_look_is_found(self, gh):
        reader = await start({}, {"watch": True})
        gh.edit({"x/late.7": ""})

        await MetadataWatcher(reader, MetadataWatchConfig()).check()

        assert tree(reader) == ["/", "/x/", "/x/late"]

    async def test_a_file_being_added_here_is_left_alone(self, gh):
        """In the tree before its commit is made, so in neither repo state."""
        reader = await start({}, {"watch": True})
        watcher = MetadataWatcher(reader, MetadataWatchConfig())
        await watcher.check()
        reader.dir_api.root.attach_file_ref("mine", 5)
        gh.edit({"other.6": ""})

        await watcher.check()

        assert tree(reader) == ["/", "/mine", "/other"]

    async def test_folder_dates_are_the_ones_of_the_history(self, pair, gh):
        writer, reader, watcher = pair
        await Ops(writer).mkdir("/a", False)
        await watcher.check()
        created = gh.commits[gh.head]["date"]
        await Ops(writer).upload_from_bytes(b"1", "/a/one")
        added = gh.commits[gh.head]["date"]
        await announced(writer)
        await watcher.check()

        folder = reader.dir_api.root.find_dir("a")
        assert folder.created_at == created
        # The announcement is no change to the folder.
        assert folder.modified_at == added

    async def test_a_gap_is_logged_once_and_closed(self, pair, gh, caplog):
        writer, reader, watcher = pair
        caplog.set_level(logging.INFO)
        await Ops(writer).upload_from_bytes(b"1", "/f")
        gh.down = True
        assert await watcher.check() is None
        assert await watcher.check() is None
        assert watcher.status()["last_error"]
        gh.down = False
        await watcher.check()

        assert tree(reader) == ["/", "/f"]
        assert watcher.status()["last_error"] is None
        warnings = [r for r in caplog.records if "Could not look" in r.message]
        assert len(warnings) == 1

    async def test_a_failed_look_is_repeated_although_the_head_was_seen(
        self, pair, monkeypatch
    ):
        writer, reader, watcher = pair
        await watcher.check()
        await Ops(writer).upload_from_bytes(b"1", "/f")
        follower = reader.metadata_api._MetaDataApi__metadata_repo._follower
        real = follower._read_diff
        monkeypatch.setattr(
            follower, "_read_diff", lambda head: (_ for _ in ()).throw(OSError("cut"))
        )
        await watcher.check()
        monkeypatch.setattr(follower, "_read_diff", real)
        await watcher.check()

        assert tree(reader) == ["/", "/f"]


class TestOverwrites:
    async def test_new_content_reaches_the_follower(self, pair, gh):
        writer, reader, watcher = pair
        ops = Ops(writer)
        await ops.touch("/f")  # what a WebDAV PUT does first
        await watcher.check()
        assert await read(reader, "/f") == b""
        await ops.upload_from_bytes(b"content", "/f")
        assert await read(reader, "/f") == b""  # still cached

        await announced(writer)
        changes = await watcher.check()

        assert changes.modified == ["/f"]
        assert changes.folders == ["/"]
        assert await read(reader, "/f") == b"content"
        # The name is what counts: the ref still loads after a restart.
        assert tree(await start({})) == ["/", "/f"]

    async def test_many_edits_share_one_commit(self, pair, gh):
        writer, _, _ = pair
        ops = Ops(writer)
        for i in range(5):
            await ops.touch(f"/{i}")
        for i in range(5):
            await ops.upload_from_bytes(b"x", f"/{i}")
        await announced(writer)

        marks = [m for m in gh.messages() if m.startswith("Announce")]
        assert marks == ["Announce new content of 5 file(s)"]

    async def test_the_announcement_comes_on_its_own(self, pair, gh):
        writer, _, _ = pair
        await Ops(writer).touch("/f")
        await Ops(writer).upload_from_bytes(b"x", "/f")
        for _ in range(100):
            if gh.messages()[0].startswith("Announce"):
                return
            await asyncio.sleep(0.05)
        pytest.fail("never announced")

    async def test_a_deleted_file_is_not_brought_back(self, pair, gh):
        writer, _, _ = pair
        await Ops(writer).touch("/f")
        await Ops(writer).upload_from_bytes(b"x", "/f")
        gh.edit({p: None for p in gh.paths()})
        await announced(writer)

        assert gh.paths() == []

    async def test_without_the_setting_nothing_is_committed(self, gh):
        client = await start({})
        await Ops(client).touch("/f")
        before = gh.head
        await Ops(client).upload_from_bytes(b"x", "/f")
        await client.metadata_api.close()

        assert gh.head == before

    async def test_a_failed_announcement_is_kept(self, pair, gh):
        writer, _, _ = pair
        await Ops(writer).touch("/f")
        gh.down = True
        await Ops(writer).upload_from_bytes(b"x", "/f")
        await writer.metadata_api.close()  # gives up without raising
        gh.down = False
        await writer.metadata_api.close()

        assert gh.messages()[0] == "Announce new content of 1 file(s)"


class TestStats:
    async def test_stored_stats_follow_along(self, gh):
        listing = {"stat_in_metadata": True}
        channel: dict = {}
        writer = await start(channel, {"announce_changes": True}, listing)
        reader = await start(channel, {"watch": True}, listing)
        watcher = MetadataWatcher(reader, MetadataWatchConfig())

        async def size():
            return (await reader.file_api.stats.get(Ops(reader).stat_file("/f"))).size

        await Ops(writer).touch("/f")
        await Ops(writer).upload_from_bytes(b"123", "/f")
        await writer.file_api.stats.close()
        await announced(writer)
        await watcher.check()
        assert await size() == 3

        await Ops(writer).upload_from_bytes(b"12345", "/f")
        await writer.file_api.stats.close()
        await announced(writer)
        reads = len(reader.store.calls)
        await watcher.check()

        assert await size() == 5
        assert len(reader.store.calls) == reads  # from the metadata
        await reader.file_api.stats.close()


@pytest.fixture
async def hook():
    """A webhook receiver; ``status`` is what it answers."""
    calls: list = []
    state: dict = {"status": 200}

    async def receive(request):
        calls.append((dict(request.headers), await request.json()))
        return web.Response(status=state["status"])

    app = web.Application()
    app.router.add_post("/hook", receive)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    state["url"] = f"http://127.0.0.1:{port}/hook"
    yield calls, state
    await runner.cleanup()


async def until(condition):
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.02)
    pytest.fail("timed out")


class TestWebhook:
    async def test_collected_changes_are_posted_once(self, hook):
        calls, state = hook
        notifier = ChangeNotifier(
            "media",
            ChangeWebhookConfig(
                url=state["url"],
                headers={"Authorization": "Bearer t"},
                quiet_seconds=0.1,
            ),
        )
        notifier.add(TreeChanges(revision="a", added=["/x/1"], folders=["/", "/x"]))
        notifier.add(TreeChanges(revision="b", modified=["/x/1"], folders=["/x"]))
        notifier.add(TreeChanges(revision="c", removed=["/y"], folders=["/"]))
        await until(lambda: calls and not notifier.pending)
        await notifier.stop()

        assert len(calls) == 1
        headers, body = calls[0]
        assert headers["Authorization"] == "Bearer t"
        assert datetime.datetime.fromisoformat(body.pop("sent_at")).tzinfo
        assert body == {
            "event": "changed",
            "filesystem": "media",
            "revision": "c",
            "full": False,
            "folders": ["/media", "/media/x"],
            "added": ["/media/x/1"],
            "removed": ["/media/y"],
            "modified": [],
            "truncated": False,
        }

    async def test_a_refused_call_is_repeated_with_what_came_meanwhile(
        self, hook, monkeypatch, caplog
    ):
        monkeypatch.setattr("tgdcfs.core.watch.WEBHOOK_RETRY_BASE", 0.05)
        calls, state = hook
        state["status"] = 500
        notifier = ChangeNotifier(
            "media",
            ChangeWebhookConfig(url=state["url"] + "?token=geheim", quiet_seconds=0.01),
        )
        notifier.add(TreeChanges(added=["/1"], folders=["/"]))
        await until(lambda: len(calls) >= 1)
        notifier.add(TreeChanges(removed=["/1"], added=["/2"], folders=["/z"]))
        state["status"] = 204
        await until(lambda: not notifier.pending and notifier.last_sent)
        await notifier.stop()

        body = calls[-1][1]
        assert body["added"] == ["/media/2"] and body["removed"] == []
        assert body["folders"] == ["/media", "/media/z"]
        assert "geheim" not in caplog.text

    async def test_from_a_write_to_the_call(self, pair, hook):
        writer, reader, _ = pair
        calls, state = hook
        watcher = MetadataWatcher(
            reader,
            MetadataWatchConfig(
                interval_seconds=0.05,
                webhook=ChangeWebhookConfig(url=state["url"], quiet_seconds=0.05),
            ),
        )
        watcher.start()
        await until(lambda: calls)
        assert calls[0][1]["full"] is True

        await Ops(writer).mkdir("/new", False)
        await until(lambda: len(calls) > 1)
        status = watcher.status()
        await watcher.stop()

        assert calls[1][1]["full"] is False
        assert calls[1][1]["folders"] == ["/media", "/media/new"]
        assert status["last_change"] and json.dumps(status)

    async def test_a_long_list_is_cut_but_not_the_folders(self, hook, monkeypatch):
        monkeypatch.setattr("tgdcfs.core.watch.MAX_LISTED_FILES", 2)
        calls, state = hook
        notifier = ChangeNotifier(
            "m", ChangeWebhookConfig(url=state["url"], quiet_seconds=0.01)
        )
        names = [f"/d{i}/f" for i in range(5)]
        notifier.add(TreeChanges(added=names, folders=[n[:-2] for n in names]))
        await until(lambda: calls)
        await notifier.stop()

        assert len(calls[0][1]["added"]) == 2 and calls[0][1]["truncated"]
        assert len(calls[0][1]["folders"]) == 5


class TestEncryptedNames:
    async def test_encrypted_and_plain_folders(self, gh):
        key = b"k" * 64

        async def load():
            repo = github_repo.GithubRepoMetadataRepository(
                GithubRepoConfig(repo="owner/meta", commit="main", access_token="x"),
                name_key=key,
            )
            await repo.init()
            return repo

        reader, writer = await load(), await load()
        folder = await writer.root().create_dir_async("Geheim")
        fr = await folder.create_file_ref_async("Film.mkv", 9)
        gh.edit({"Plain/old.3": ""})
        changes = await reader.pull_changes()

        assert not any("Geheim" in p for p in gh.paths())
        assert changes.added == ["/Geheim/Film.mkv", "/Plain/old"]
        # The announcement finds the ref under its stored name.
        writer.announce_change(fr)
        await writer.close()
        assert (await reader.pull_changes()).modified == ["/Geheim/Film.mkv"]


class TestStoreCaches:
    """The real stores drop a message another instance edited."""

    @pytest.mark.parametrize("backend", ["telegram", "discord"])
    def test_forget_cached(self, backend):
        channel_id = 987654
        store: Any
        if backend == "telegram":
            store = TelegramStore.__new__(TelegramStore)
            store.private_file_channel = channel_id
        else:
            store = DiscordStore.__new__(DiscordStore)
            store.channel_id = channel_id
        cache = channel_cache(channel_id)
        for i in (1, 2):
            cache.id[i] = MessageResp(message_id=i, text="old", document=None)

        store.forget_cached([1])

        assert cache.id.get(1) is None
        assert cache.id.get(2) is not None
