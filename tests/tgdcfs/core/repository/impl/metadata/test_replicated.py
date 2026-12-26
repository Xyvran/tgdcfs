import asyncio
import json

import pytest

from tgdcfs.core.model import MetadataGeneration, TGFSDirectory
from tgdcfs.core.repository.impl.metadata.replicated import (
    BackendState,
    ReplicatedMetadataRepository,
    _graft,
)
from tgdcfs.errors import TechnicalError

from .fake_backend import (
    FakeBackend,
    FakeOwningBackend,
    file_names,
    stamp_of,
    tree_with,
)

FLUSH = 0.02


def gen(n: int, writer: str = "a") -> MetadataGeneration:
    return MetadataGeneration(generation=n, written_at=0, writer=writer)


def group(*backends, **kwargs) -> ReplicatedMetadataRepository:
    states = [
        BackendState(name=name, repo=repo, kind="fake")
        for name, repo in zip("abcdef", backends)
    ]
    kwargs.setdefault("flush_interval", FLUSH)
    kwargs.setdefault("health_interval", 3600)
    kwargs.setdefault("call_timeout", 1.0)
    return ReplicatedMetadataRepository("fs", states, **kwargs)


async def settle() -> None:
    await asyncio.sleep(FLUSH * 5)


@pytest.fixture
async def cleanup():
    repos: list = []
    yield repos
    for repo in repos:
        await repo.close()


class TestStartup:
    @pytest.mark.asyncio
    async def test_unstamped_backends_take_the_writers_tree(self, cleanup):
        writer = FakeBackend(tree_with("w.txt"))
        replica = FakeBackend()
        repo = group(writer, replica)
        cleanup.append(repo)

        await repo.init()
        await settle()

        assert [f.name for f in repo.root().files] == ["w.txt"]
        assert file_names(replica.stored) == ["w.txt"]
        assert stamp_of(replica).generation == stamp_of(writer).generation
        assert repo.status()["generation"] == 1

    @pytest.mark.asyncio
    async def test_an_empty_writer_does_not_wipe_a_filled_replica(self, cleanup):
        writer = FakeBackend()
        replica = FakeBackend(tree_with("keep.txt"))
        repo = group(writer, replica)
        cleanup.append(repo)

        await repo.init()
        await settle()

        assert [f.name for f in repo.root().files] == ["keep.txt"]
        assert file_names(writer.stored) == ["keep.txt"]
        assert file_names(replica.stored) == ["keep.txt"]

    @pytest.mark.asyncio
    async def test_a_writer_behind_is_caught_up_first(self, cleanup, tmp_path):
        writer = FakeBackend(tree_with("old.txt"), gen(3))
        replica = FakeBackend(tree_with("new.txt"), gen(5))
        repo = group(writer, replica, conflict_dir=str(tmp_path))
        cleanup.append(repo)

        await repo.init()

        assert [f.name for f in repo.root().files] == ["new.txt"]
        assert file_names(writer.stored) == ["new.txt"]
        assert stamp_of(writer).generation == 5
        assert repo.writer.name == "a"

    @pytest.mark.asyncio
    async def test_the_fastest_current_backend_serves_the_tree(self, cleanup):
        writer = FakeBackend(tree_with("x"), gen(4), delay=0.05)
        fast = FakeBackend(tree_with("x"), gen(4))
        stale = FakeBackend(tree_with("old"), gen(2))
        repo = group(writer, fast, stale)
        cleanup.append(repo)

        await repo.init()

        assert fast.gets == 1
        assert writer.gets == 0
        assert stale.gets == 0
        assert [f.name for f in repo.root().files] == ["x"]
        # The writer writes the tree it did not load itself.
        assert repo.writer.repo.metadata is repo.metadata

    @pytest.mark.asyncio
    async def test_on_a_tie_an_owning_writer_loads_its_own_tree(self, cleanup):
        writer = FakeOwningBackend(tree_with("x"), gen(4), delay=0.05)
        fast = FakeBackend(tree_with("x"), gen(4))
        repo = group(writer, fast)
        cleanup.append(repo)

        await repo.init()

        assert writer.gets == 1
        assert fast.gets == 0

    @pytest.mark.asyncio
    async def test_stale_replicas_are_caught_up(self, cleanup, tmp_path):
        writer = FakeBackend(tree_with("x"), gen(4))
        stale = FakeBackend(tree_with("old"), gen(2))
        repo = group(writer, stale, conflict_dir=str(tmp_path))
        cleanup.append(repo)

        await repo.init()
        assert repo.status()["backends"][1]["behind"] is True
        await settle()

        assert file_names(stale.stored) == ["x"]
        assert stamp_of(stale).generation == 5

    @pytest.mark.asyncio
    async def test_an_unreachable_writer_is_replaced(self, cleanup):
        writer = FakeBackend(tree_with("x"), gen(4))
        writer.fail = True
        replica = FakeBackend(tree_with("x"), gen(4))
        repo = group(writer, replica)
        cleanup.append(repo)

        await repo.init()

        assert repo.writer.name == "b"
        assert [f.name for f in repo.root().files] == ["x"]

    @pytest.mark.asyncio
    async def test_without_auto_promote_an_unreachable_writer_stops_the_start(self):
        writer = FakeBackend(tree_with("x"), gen(4))
        writer.fail = True
        repo = group(writer, FakeBackend(), auto_promote=False)

        with pytest.raises(TechnicalError, match="auto_promote"):
            await repo.init()

    @pytest.mark.asyncio
    async def test_nothing_reachable(self):
        a, b = FakeBackend(), FakeBackend()
        a.fail = b.fail = True

        with pytest.raises(TechnicalError, match="no backend"):
            await group(a, b).init()


class TestWrites:
    @pytest.mark.asyncio
    async def test_pushes_are_bundled_into_one_replication(self, cleanup):
        writer = FakeBackend(tree_with("x"), gen(1))
        replica = FakeBackend(tree_with("x"), gen(1))
        repo = group(writer, replica)
        cleanup.append(repo)
        await repo.init()

        for i in range(5):
            repo.root().create_file_ref(f"n{i}", 200 + i)
            await repo.push()
        await settle()

        assert writer.pushes == 5
        assert writer.stamps == 1
        assert replica.applied == 1
        assert len(replica.stored["dir"]["files"]) == 6
        assert stamp_of(replica).generation == 2

    @pytest.mark.asyncio
    async def test_the_writer_is_stamped_before_the_replicas(self, cleanup):
        order = []
        writer = FakeBackend(tree_with("x"), gen(1))
        replica = FakeBackend(tree_with("x"), gen(1))
        original_stamp, original_apply = writer.write_generation, replica.apply_snapshot

        async def stamp(g):
            order.append("writer")
            await original_stamp(g)

        async def apply(s, g):
            order.append("replica")
            await original_apply(s, g)

        writer.write_generation = stamp  # type: ignore[method-assign]
        replica.apply_snapshot = apply  # type: ignore[method-assign]
        repo = group(writer, replica)
        cleanup.append(repo)
        await repo.init()

        repo.root().create_file_ref("n", 9)
        await repo.push()
        await settle()

        assert order == ["writer", "replica"]

    @pytest.mark.asyncio
    async def test_a_failed_replica_is_repaired_later(self, cleanup):
        writer = FakeBackend(tree_with("x"), gen(1))
        replica = FakeBackend(tree_with("x"), gen(1))
        repo = group(writer, replica, health_interval=FLUSH * 2)
        cleanup.append(repo)
        await repo.init()

        replica.fail = True
        repo.root().create_file_ref("n", 9)
        await repo.push()
        await settle()
        assert repo.status()["backends"][1]["behind"] is True

        replica.fail = False
        await asyncio.sleep(FLUSH * 6)

        assert file_names(replica.stored) == ["n", "x"]
        assert repo.status()["backends"][1]["behind"] is False

    @pytest.mark.asyncio
    async def test_close_writes_what_is_pending(self):
        writer = FakeBackend(tree_with("x"), gen(1))
        replica = FakeBackend(tree_with("x"), gen(1))
        repo = group(writer, replica, flush_interval=3600)
        await repo.init()

        repo.root().create_file_ref("n", 9)
        await repo.push()
        await repo.close()

        assert file_names(replica.stored) == ["n", "x"]


class TestPromotion:
    @pytest.mark.asyncio
    async def test_a_failed_push_hands_the_tree_to_a_replica(self, cleanup):
        writer = FakeBackend(tree_with("x"), gen(3))
        replica = FakeBackend(tree_with("x"), gen(3))
        repo = group(writer, replica)
        cleanup.append(repo)
        await repo.init()
        tree = repo.metadata

        writer.fail = True
        repo.root().create_file_ref("n", 9)
        await repo.push()

        assert repo.writer.name == "b"
        assert repo.metadata is tree
        assert file_names(replica.stored) == ["n", "x"]
        assert stamp_of(replica).generation == 4
        assert stamp_of(replica).writer == "b"

    @pytest.mark.asyncio
    async def test_the_old_writer_is_behind_when_it_returns(self, cleanup):
        writer = FakeBackend(tree_with("x"), gen(3))
        replica = FakeBackend(tree_with("x"), gen(3))
        repo = group(writer, replica)
        cleanup.append(repo)
        await repo.init()

        writer.fail = True
        repo.root().create_file_ref("n", 9)
        await repo.push()
        writer.fail = False
        await settle()

        # Restart: the old writer is configured first again.
        restarted = group(writer, replica)
        cleanup.append(restarted)
        await restarted.init()

        assert sorted(f.name for f in restarted.root().files) == ["n", "x"]
        assert file_names(writer.stored) == ["n", "x"]

    @pytest.mark.asyncio
    async def test_without_auto_promote_the_push_fails(self, cleanup):
        writer = FakeBackend(tree_with("x"), gen(3))
        repo = group(writer, FakeBackend(tree_with("x"), gen(3)), auto_promote=False)
        cleanup.append(repo)
        await repo.init()

        writer.fail = True
        with pytest.raises(ConnectionError):
            await repo.push()

    @pytest.mark.asyncio
    async def test_a_failing_stamp_promotes(self, cleanup):
        writer = FakeOwningBackend(tree_with("x"), gen(3))
        replica = FakeBackend(tree_with("x"), gen(3))
        repo = group(writer, replica)
        cleanup.append(repo)
        await repo.init()

        await repo.push()
        writer.fail = True
        await settle()

        assert repo.writer.name == "b"
        # A writer whose objects wrote through: the new writer's plain
        # tree replaces them.
        assert repo.metadata is replica.metadata

    @pytest.mark.asyncio
    async def test_failed_health_probes_promote_an_owning_writer(self, cleanup):
        writer = FakeOwningBackend(tree_with("x"), gen(3))
        replica = FakeBackend(tree_with("x"), gen(3))
        repo = group(writer, replica, health_interval=FLUSH)
        cleanup.append(repo)
        replaced: list = []
        repo.on_tree_replaced = replaced.append
        await repo.init()

        writer.fail = True
        await asyncio.sleep(FLUSH * 6)

        assert repo.writer.name == "b"
        assert replaced and replaced[-1] is repo.metadata

    @pytest.mark.asyncio
    async def test_no_replica_left(self, cleanup):
        writer = FakeBackend(tree_with("x"), gen(3))
        replica = FakeBackend(tree_with("x"), gen(3))
        repo = group(writer, replica)
        cleanup.append(repo)
        await repo.init()

        writer.fail = replica.fail = True
        with pytest.raises(TechnicalError, match="no replica could take over"):
            await repo.push()


def saved_trees(tmp_path) -> list:
    return [file_names(json.loads(p.read_text())) for p in tmp_path.iterdir()]


class TestUnseenChanges:
    """A backend may come back holding changes nobody else has."""

    @pytest.fixture(params=[FakeBackend, FakeOwningBackend])
    def stale_writer(self, request):
        return request.param(tree_with("old"), gen(10))

    @pytest.fixture
    def newer(self):
        # Was promoted while the writer was down, and is down itself now.
        backend = FakeBackend(tree_with("old", "new"), gen(12, "b"))
        backend.fail = True
        return backend

    @pytest.mark.asyncio
    async def test_a_newer_tree_is_taken_over(
        self, cleanup, tmp_path, stale_writer, newer
    ):
        repo = group(
            stale_writer, newer, health_interval=FLUSH, conflict_dir=str(tmp_path)
        )
        cleanup.append(repo)
        await repo.init()
        root = repo.root()
        await settle()
        assert stamp_of(stale_writer).generation == 10

        newer.fail = False
        await settle()

        assert repo.root() is root
        assert sorted(f.name for f in root.files) == ["new", "old"]
        assert file_names(stale_writer.stored) == ["new", "old"]
        assert file_names(newer.stored) == ["new", "old"]
        assert stamp_of(stale_writer).generation == 13
        assert stamp_of(newer).generation == 13
        assert saved_trees(tmp_path) == []

    @pytest.mark.asyncio
    async def test_restarts_do_not_outrun_a_missing_backend(self, stale_writer, newer):
        for _ in range(3):
            repo = group(stale_writer, newer)
            await repo.init()
            await settle()
            await repo.close()

        assert stamp_of(stale_writer).generation == 10

    @pytest.mark.asyncio
    async def test_after_a_write_the_other_tree_is_saved(
        self, cleanup, tmp_path, stale_writer, newer
    ):
        repo = group(
            stale_writer, newer, health_interval=FLUSH, conflict_dir=str(tmp_path)
        )
        cleanup.append(repo)
        await repo.init()
        repo.root().create_file_ref("mine", 900)
        await repo.push()
        await settle()

        newer.fail = False
        await settle()

        assert file_names(newer.stored) == ["mine", "old"]
        assert saved_trees(tmp_path) == [["new", "old"]]
        assert repo.status()["backends"][1]["behind"] is False

    @pytest.mark.asyncio
    async def test_a_restart_after_a_write_saves_it_too(
        self, cleanup, tmp_path, stale_writer, newer
    ):
        stale_writer.stored = tree_with("old", "mine")
        stale_writer.stored_generation = gen(15)
        newer.stored = tree_with("old", "mine", "new")
        newer.fail = False
        repo = group(stale_writer, newer, conflict_dir=str(tmp_path))
        cleanup.append(repo)

        await repo.init()
        await settle()

        assert file_names(newer.stored) == ["mine", "old"]
        assert saved_trees(tmp_path) == [["mine", "new", "old"]]

    @pytest.mark.asyncio
    async def test_it_is_left_alone_when_it_cannot_be_saved(
        self, cleanup, tmp_path, stale_writer, newer
    ):
        blocked = tmp_path / "file"
        blocked.write_text("")
        repo = group(
            stale_writer, newer, health_interval=FLUSH, conflict_dir=str(blocked)
        )
        cleanup.append(repo)
        await repo.init()
        repo.root().create_file_ref("mine", 900)
        await repo.push()
        newer.fail = False
        await settle()

        assert file_names(newer.stored) == ["new", "old"]
        assert repo.status()["backends"][1]["behind"] is True

    @pytest.mark.asyncio
    async def test_a_write_during_the_takeover_wins(
        self, cleanup, tmp_path, stale_writer, newer
    ):
        repo = group(
            stale_writer, newer, health_interval=FLUSH, conflict_dir=str(tmp_path)
        )
        cleanup.append(repo)
        await repo.init()
        original = stale_writer.apply_snapshot
        wrote: list = []

        async def apply(snapshot, generation):
            await original(snapshot, generation)
            if not wrote:
                wrote.append(True)
                repo.root().create_file_ref("mine", 900)

        stale_writer.apply_snapshot = apply  # type: ignore[method-assign]
        newer.fail = False
        await asyncio.sleep(FLUSH * 10)

        assert sorted(f.name for f in repo.root().files) == ["mine", "old"]
        assert file_names(stale_writer.stored) == ["mine", "old"]
        assert file_names(newer.stored) == ["mine", "old"]
        assert saved_trees(tmp_path) == [["new", "old"]]

    @pytest.mark.asyncio
    async def test_unreplicated_writes_of_a_failed_writer_are_saved(
        self, cleanup, tmp_path
    ):
        writer = FakeBackend(tree_with("x"), gen(3))
        replica = FakeBackend(tree_with("x"), gen(3))
        repo = group(writer, replica, health_interval=FLUSH, conflict_dir=str(tmp_path))
        cleanup.append(repo)
        await repo.init()

        writer.fail = True
        await repo.push()
        assert repo.writer.name == "b"
        writer.stored = tree_with("x", "late")
        writer.fail = False
        await settle()

        assert file_names(writer.stored) == ["x"]
        assert saved_trees(tmp_path) == [["late", "x"]]


class TestGraft:
    def test_objects_both_trees_have_are_kept(self):
        old, new = TGFSDirectory.root_dir(), TGFSDirectory.root_dir()
        kept, gone = old.create_dir("kept"), old.create_dir("gone")
        ref = kept.create_file_ref("same", 1)
        mounted = old.create_dir("holder").create_dir("route")
        setattr(mounted, "route_root", True)
        gone.create_file_ref("f", 2)
        other = new.create_dir("kept")
        other.create_file_ref("same", 1)
        added = other.create_file_ref("added", 3)
        new.create_dir("fresh")

        _graft(old, new)

        assert [c.name for c in old.children] == ["kept", "fresh", "holder"]
        assert old.children[0] is kept
        assert kept.files[0] is ref
        assert added.location is kept
        assert kept.find_files(["added"]) == [added]
        assert old.children[1].parent is old
        assert old.children[2].children[0] is mounted


class TestStatus:
    @pytest.mark.asyncio
    async def test_status(self, cleanup):
        repo = group(
            FakeBackend(tree_with("x"), gen(2)), FakeBackend(tree_with("x"), gen(2))
        )
        cleanup.append(repo)
        await repo.init()

        status = repo.status()

        assert status["writer"] == "a"
        assert status["generation"] == 2
        assert [b["role"] for b in status["backends"]] == ["writer", "replica"]
        assert all(b["reachable"] for b in status["backends"])
