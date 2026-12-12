import asyncio

import pytest

from tgdcfs.core.model import MetadataGeneration, TGFSDirectory, TGFSMetadata
from tgdcfs.core.repository.impl.metadata.replicated import (
    BackendState,
    ReplicatedMetadataRepository,
)
from tgdcfs.core.repository.impl.metadata.routed import (
    Route,
    RoutedMetadataRepository,
    make_filter,
)
from tgdcfs.errors import MetadataRouteProtected

from .fake_backend import FakeBackend, FakeOwningBackend, tree_with

FLUSH = 0.02


def gen(n: int) -> MetadataGeneration:
    return MetadataGeneration(generation=n, written_at=0, writer="x")


def group(label: str, *backends) -> ReplicatedMetadataRepository:
    return ReplicatedMetadataRepository(
        label,
        [BackendState(name=f"{label}{i}", repo=b) for i, b in enumerate(backends)],
        flush_interval=FLUSH,
        health_interval=3600,
        call_timeout=1.0,
        fingerprint_pushes=True,
    )


def tree(build) -> dict:
    root = TGFSDirectory.root_dir()
    build(root)
    return TGFSMetadata(dir=root).to_dict()


def names(data: dict) -> list:
    return sorted(
        [c["name"] + "/" for c in data["dir"]["children"]]
        + [f["name"] for f in data["dir"]["files"]]
    )


@pytest.fixture
async def routed():
    made = []

    async def make(routes):
        repo = RoutedMetadataRepository(routes)
        await repo.init()
        made.append(repo)
        return repo

    yield make
    for repo in made:
        await repo.close()


class TestFilter:
    def test_drops_the_folders_of_other_routes(self):
        data = tree(lambda r: r.create_dir("A").create_dir("B").create_dir("C"))

        pruned = make_filter([["A", "B"]])(data)

        (a,) = pruned["dir"]["children"]
        assert a["children"] == []

    def test_a_missing_path_is_fine(self):
        data = tree(lambda r: r.create_dir("A"))

        assert make_filter([["X", "Y"]])(data)["dir"]["children"][0]["name"] == "A"


class TestMounting:
    @pytest.mark.asyncio
    async def test_routes_are_mounted_and_written_apart(self, routed):
        root_backend = FakeBackend(tree_with("top.txt"), gen(1))
        private_backend = FakeBackend(tree_with("secret.txt"), gen(1))
        repo = await routed(
            [
                Route(segments=[], repo=group("root", root_backend)),
                Route(segments=["Privat"], repo=group("priv", private_backend)),
            ]
        )

        privat = repo.root().find_dir("Privat")
        assert [f.name for f in privat.files] == ["secret.txt"]
        assert privat.absolute_path == "/Privat"

        privat.create_file_ref("new.txt", 7)
        await repo.push()

        assert sorted(f["name"] for f in private_backend.stored["dir"]["files"]) == [
            "new.txt",
            "secret.txt",
        ]
        # The root route never writes the mounted folder.
        assert names(root_backend.stored) == ["top.txt"]
        # Unchanged routes are not written.
        assert root_backend.pushes == 0

    @pytest.mark.asyncio
    async def test_intermediate_folders_are_made(self, routed):
        root_backend = FakeBackend(tree_with("top.txt"), gen(1))
        repo = await routed(
            [
                Route(segments=[], repo=group("root", root_backend)),
                Route(
                    segments=["A", "B"],
                    repo=group("ab", FakeBackend(tree_with("deep"), gen(1))),
                ),
            ]
        )

        b = repo.root().find_dir("A").find_dir("B")
        assert [f.name for f in b.files] == ["deep"]
        assert names(root_backend.stored) == ["A/", "top.txt"]
        assert root_backend.stored["dir"]["children"][0]["children"] == []

    @pytest.mark.asyncio
    async def test_an_existing_folder_moves_into_a_new_route(self, routed):
        root_backend = FakeBackend(
            tree(
                lambda r: (
                    r.create_dir("Privat").create_file_ref("old.txt", 5),
                    r.create_file_ref("top.txt", 6),
                )
            ),
            gen(4),
        )
        private_backend = FakeBackend()
        repo = await routed(
            [
                Route(segments=[], repo=group("root", root_backend)),
                Route(segments=["Privat"], repo=group("priv", private_backend)),
            ]
        )

        privat = repo.root().find_dir("Privat")
        assert [f.name for f in privat.files] == ["old.txt"]
        assert [f["name"] for f in private_backend.stored["dir"]["files"]] == [
            "old.txt"
        ]
        assert names(root_backend.stored) == ["top.txt"]

    @pytest.mark.asyncio
    async def test_an_owning_parent_deletes_the_handed_over_folder(self, routed):
        root_backend = FakeOwningBackend(
            tree(lambda r: r.create_dir("Privat").create_file_ref("old.txt", 5)),
            gen(4),
        )
        repo = await routed(
            [
                Route(segments=[], repo=group("root", root_backend)),
                Route(segments=["Privat"], repo=group("priv", FakeBackend())),
            ]
        )

        assert [f.name for f in repo.root().find_dir("Privat").files] == ["old.txt"]
        # Exactly one folder of that name hangs in the tree.
        assert [c.name for c in repo.root().children] == ["Privat"]


class TestStructure:
    @pytest.fixture
    async def repo(self, routed):
        return await routed(
            [
                Route(
                    segments=[],
                    repo=group(
                        "root",
                        FakeBackend(
                            tree(
                                lambda r: (
                                    r.create_dir("Docs").create_file_ref("d.txt", 3),
                                    r.create_dir("Media"),
                                )
                            ),
                            gen(1),
                        ),
                    ),
                ),
                Route(
                    segments=["Media", "Privat"],
                    repo=group("priv", FakeBackend(tree_with("p.txt"), gen(1))),
                ),
            ]
        )

    @pytest.mark.asyncio
    async def test_route_roots_and_their_ancestors_are_protected(self, repo):
        media = repo.root().find_dir("Media")
        privat = media.find_dir("Privat")

        with pytest.raises(MetadataRouteProtected):
            repo.check_removable(privat)
        with pytest.raises(MetadataRouteProtected):
            repo.check_removable(media)
        repo.check_removable(repo.root().find_dir("Docs"))
        with pytest.raises(MetadataRouteProtected):
            await repo.move_dir(media, repo.root().find_dir("Docs"))

    @pytest.mark.asyncio
    async def test_a_move_across_routes_copies_the_refs(self, repo):
        docs = repo.root().find_dir("Docs")
        docs.files[0].stat = None
        privat = repo.root().find_dir("Media").find_dir("Privat")

        moved = await repo.move_dir(docs, privat, "Docs2")
        await repo.push()

        assert moved.parent is privat
        assert [f.message_id for f in moved.files] == [3]
        assert not repo.root().find_dirs(["Docs"])
        assert repo.route_of(moved).path == "/Media/Privat"

    @pytest.mark.asyncio
    async def test_a_move_within_a_route_reparents(self, repo):
        docs = repo.root().find_dir("Docs")
        media = repo.root().find_dir("Media")

        moved = await repo.move_dir(docs, media)

        assert moved is docs
        assert docs.parent is media

    @pytest.mark.asyncio
    async def test_status_lists_every_route(self, repo):
        status = repo.status()

        assert [r["path"] for r in status["routes"]] == ["/", "/Media/Privat"]


class TestPromotionInARoute:
    @pytest.mark.asyncio
    async def test_the_new_tree_is_mounted_in_place(self, routed):
        writer = FakeOwningBackend(tree_with("p.txt"), gen(2))
        replica = FakeBackend(tree_with("p.txt"), gen(2))
        priv = group("priv", writer, replica)
        repo = await routed(
            [
                Route(
                    segments=[], repo=group("root", FakeBackend(tree_with("t"), gen(1)))
                ),
                Route(segments=["Privat"], repo=priv),
            ]
        )
        before = repo.root().find_dir("Privat")

        writer.fail = True
        before.create_file_ref("n.txt", 8)
        await repo.push()
        await asyncio.sleep(FLUSH * 5)

        after = repo.root().find_dir("Privat")
        assert priv.writer.name == "priv1"
        assert after is not before
        assert sorted(f.name for f in after.files) == ["n.txt", "p.txt"]
        assert repo.route_of(after).path == "/Privat"
        assert [c.name for c in repo.root().children] == ["Privat"]
