"""What the metadata backends offer for replication: a generation stamp
next to the tree, and whole-tree snapshots a replica can be set to."""

import base64
import json
from unittest.mock import Mock, patch

import pytest
from github import GithubException
from github.Repository import Repository
from github.GitTreeElement import GitTreeElement

from tgdcfs.backends.base import StoreCapabilities
from tgdcfs.backends.telegram.store import TelegramStore
from tgdcfs.config import GithubRepoConfig
from tgdcfs.core.model import (
    FileStat,
    MetadataGeneration,
    TGFSDirectory,
    TGFSMetadata,
)
from tgdcfs.core.repository.impl.metadata.github_repo import (
    GithubRepoMetadataRepository,
)
from tgdcfs.core.repository.impl.metadata.github_repo.dir_timestamps import (
    DirTimestampStore,
)
from tgdcfs.core.repository.impl.metadata.github_repo.generation_file import (
    EMPTY_BLOB_SHA,
    GENERATION_FILE_NAME,
)
from tgdcfs.core.repository.impl.metadata.pinned_message import (
    PinnedMessageMetadataRepository,
)
from tgdcfs.core.repository.interface import IFileContentRepository
from tgdcfs.crypto.path_names import encrypt_path_name
from tgdcfs.reqres import Document, MessageRespWithDocument, SentFileMessage

GEN = MetadataGeneration(generation=7, written_at=1000, writer="gh")


def sample_tree() -> TGFSMetadata:
    root = TGFSDirectory.root_dir()
    movies = root.create_dir("Movies")
    ref = movies.create_file_ref("a.mkv", 11)
    ref.stat = FileStat(size=5, created_at=1, modified_at=2)
    root.create_file_ref("notes.txt", 12)
    return TGFSMetadata(dir=root)


class TestMetadataGeneration:
    def test_round_trip(self):
        assert MetadataGeneration.from_dict(GEN.to_dict()) == GEN

    @pytest.mark.parametrize(
        "data", [None, "x", {}, {"generation": "no"}, {"generation": -1}]
    )
    def test_unreadable_stamps_are_none(self, data):
        assert MetadataGeneration.from_dict(data) is None

    def test_next_counts_up_and_names_the_writer(self):
        following = GEN.next("pin")
        assert following.generation == 8
        assert following.writer == "pin"
        assert following.newer_than(GEN)
        assert not GEN.newer_than(following)

    def test_any_stamp_is_newer_than_none(self):
        assert MetadataGeneration.initial("gh").newer_than(None)


class TestPinnedMessage:
    @pytest.fixture
    def store(self, mocker):
        store = mocker.AsyncMock(spec=TelegramStore)
        store.key = "tg:111"
        store.caps = StoreCapabilities(
            max_part_bytes=1 << 30, max_text_chars=4096, supports_server_copy=True
        )
        store.get_pinned_message.return_value = MessageRespWithDocument(
            message_id=123,
            text="",
            document=Document(
                size=10,
                id=1,
                access_hash=2,
                file_reference=b"r",
                mime_type="application/json",
            ),
        )
        return store

    @pytest.fixture
    def fc_repo(self, mocker):
        return mocker.AsyncMock(spec=IFileContentRepository)

    @pytest.fixture
    def repository(self, store, fc_repo):
        return PinnedMessageMetadataRepository(store, fc_repo)

    @staticmethod
    def serve(fc_repo, data: dict) -> None:
        async def content():
            yield json.dumps(data).encode()

        fc_repo.get.side_effect = lambda *a, **k: content()

    @pytest.mark.asyncio
    async def test_the_stamp_is_written_into_the_blob(self, repository, fc_repo):
        tree = sample_tree()
        repository.metadata = tree
        repository._message_id = 123

        await repository.write_generation(GEN)

        written = json.loads(fc_repo.update.call_args[0][1])
        assert written["generation"] == GEN.to_dict()
        assert TGFSMetadata.from_dict(written).to_dict() == tree.to_dict()

    @pytest.mark.asyncio
    async def test_a_blob_without_stamp_is_written_as_before(self, repository, fc_repo):
        repository.metadata = sample_tree()
        repository._message_id = 123

        await repository.push()

        assert "generation" not in json.loads(fc_repo.update.call_args[0][1])

    @pytest.mark.asyncio
    async def test_read_generation_hands_its_download_to_get(self, repository, fc_repo):
        tree = sample_tree().to_dict()
        data = dict(tree, generation=GEN.to_dict())
        self.serve(fc_repo, data)

        assert await repository.read_generation() == GEN
        metadata = await repository.get()

        assert metadata.to_dict() == tree
        fc_repo.get.assert_called_once()
        assert repository._message_id == 123

    @pytest.mark.asyncio
    async def test_get_reads_the_stamp(self, repository, fc_repo):
        data = sample_tree().to_dict()
        data["generation"] = GEN.to_dict()
        self.serve(fc_repo, data)

        await repository.get()

        assert repository.generation == GEN

    @pytest.mark.asyncio
    async def test_an_old_blob_has_no_stamp(self, repository, fc_repo):
        self.serve(fc_repo, sample_tree().to_dict())

        assert await repository.read_generation() is None

    @pytest.mark.asyncio
    async def test_a_snapshot_edits_the_pinned_blob(self, repository, store, fc_repo):
        snapshot = sample_tree().to_dict()

        await repository.apply_snapshot(snapshot, GEN)

        # The blob that is pinned already, not a second pin.
        fc_repo.save.assert_not_called()
        store.pin_message.assert_not_called()
        assert fc_repo.update.call_args[0][0] == 123
        written = json.loads(fc_repo.update.call_args[0][1])
        assert written["generation"] == GEN.to_dict()
        assert written["dir"] == snapshot["dir"]
        assert repository.generation == GEN

    @pytest.mark.asyncio
    async def test_export_is_the_tree(self, repository):
        tree = sample_tree()
        repository.metadata = tree

        assert await repository.export_snapshot() == tree.to_dict()


def tree_entry(path: str, sha: str = EMPTY_BLOB_SHA, type_: str = "blob"):
    entry = Mock(spec=GitTreeElement)
    entry.path = path
    entry.type = type_
    entry.sha = sha
    entry.mode = "100644"
    return entry


class TestGithubRepo:
    @pytest.fixture(autouse=True)
    def stub_timestamp_store(self):
        with patch(
            "tgdcfs.core.repository.impl.metadata.github_repo.DirTimestampStore"
        ) as store_cls:
            store = Mock(spec=DirTimestampStore)
            store.get.return_value = None
            store_cls.return_value = store
            yield store

    @pytest.fixture
    def repo(self):
        repo = Mock(spec=Repository)
        repo.created_at = repo.pushed_at = repo.updated_at = None
        return repo

    def make(self, repo, name_key=None) -> GithubRepoMetadataRepository:
        config = GithubRepoConfig(access_token="t", repo="o/r", commit="main")
        with patch(
            "tgdcfs.core.repository.impl.metadata.github_repo.Github"
        ) as github_class:
            github_class.return_value.get_repo.return_value = repo
            return GithubRepoMetadataRepository(config, name_key=name_key)

    @pytest.fixture
    def repository(self, repo):
        return self.make(repo)

    def serve_tree(self, repo, entries) -> None:
        tree = Mock()
        tree.truncated = False
        tree.tree = entries
        repo.get_git_tree.return_value = tree

    def test_the_stamp_file_is_not_a_file_ref(self, repository, repo):
        self.serve_tree(repo, [tree_entry(GENERATION_FILE_NAME), tree_entry("a.1")])

        root = repository._build_directory_structure()

        assert [f.name for f in root.files] == ["a"]

    def test_the_stamp_file_is_skipped_in_the_folder_walk(self, repository):
        stamp = Mock()
        stamp.type = "file"
        stamp.name = stamp.path = GENERATION_FILE_NAME
        root = Mock()
        root.attach_file_ref = Mock()

        repository._process_contents([stamp], root)

        root.attach_file_ref.assert_not_called()

    @pytest.mark.asyncio
    async def test_read_generation(self, repository, repo):
        content = Mock()
        content.content = base64.b64encode(json.dumps(GEN.to_dict()).encode())
        repo.get_contents.return_value = content

        assert await repository.read_generation() == GEN
        repo.get_contents.assert_called_once_with(GENERATION_FILE_NAME, ref="main")
        assert repository.generation == GEN

    @pytest.mark.asyncio
    async def test_a_repo_without_stamp_has_none(self, repository, repo):
        repo.get_contents.side_effect = GithubException(404, "Not Found", None)

        assert await repository.read_generation() is None

    @pytest.mark.asyncio
    async def test_other_errors_are_not_taken_for_a_missing_stamp(
        self, repository, repo
    ):
        repo.get_contents.side_effect = GithubException(500, "boom", None)

        with pytest.raises(GithubException):
            await repository.read_generation()

    @pytest.mark.asyncio
    async def test_write_generation_commits_the_stamp_file(self, repository, repo):
        repo.create_git_tree.return_value = Mock()

        await repository.write_generation(GEN)

        elements = repo.create_git_tree.call_args[0][0]
        assert [e._identity["path"] for e in elements] == [GENERATION_FILE_NAME]
        assert json.loads(elements[0]._identity["content"]) == GEN.to_dict()
        assert "7" in repo.create_git_commit.call_args[0][0]
        repo.get_git_ref.return_value.edit.assert_called_once()
        assert repository.generation == GEN

    def test_snapshot_layout(self, repository):
        layout = repository._snapshot_layout(sample_tree().to_dict())

        assert layout.keys() == {
            "Movies/.gitkeep",
            "Movies/a.mkv.11",
            "Movies/.tgdcfsstats.json",
            "notes.txt.12",
        }
        assert json.loads(layout["Movies/.tgdcfsstats.json"]) == {
            "11": FileStat(size=5, created_at=1, modified_at=2).to_dict()
        }
        assert layout["notes.txt.12"] is None

    def test_snapshot_layout_follows_the_name_key(self, repo):
        key = bytes(range(64))
        repository = self.make(repo, name_key=key)

        layout = repository._snapshot_layout(sample_tree().to_dict())

        movies = encrypt_path_name(key, "Movies")
        assert f"{movies}/{encrypt_path_name(key, 'a.mkv')}.11" in layout
        assert f"{encrypt_path_name(key, 'notes.txt')}.12" in layout

    @pytest.mark.asyncio
    async def test_apply_snapshot_rewrites_only_what_changed(self, repository, repo):
        self.serve_tree(
            repo,
            [
                tree_entry("Movies", type_="tree"),
                tree_entry("Movies/.gitkeep"),
                tree_entry("Movies/a.mkv.11"),
                # Gone from the snapshot.
                tree_entry("Old/.gitkeep"),
                tree_entry("Old/b.bin.9"),
                tree_entry("gone.txt.3"),
                # Not part of the tree: stays.
                tree_entry("README.md", sha="readme"),
            ],
        )

        await repository.apply_snapshot(sample_tree().to_dict(), GEN)

        # The whole tree, not on top of the old one: what is left out goes.
        args, kwargs = repo.create_git_tree.call_args
        assert "base_tree" not in kwargs
        elements = {e._identity["path"]: e._identity for e in args[0]}
        assert elements.keys() == {
            "Movies/.gitkeep",
            "Movies/a.mkv.11",
            "Movies/.tgdcfsstats.json",
            "notes.txt.12",
            "README.md",
            GENERATION_FILE_NAME,
        }
        assert elements["Movies/a.mkv.11"]["sha"] == EMPTY_BLOB_SHA
        assert elements["README.md"]["sha"] == "readme"
        assert "content" in elements["Movies/.tgdcfsstats.json"]
        assert json.loads(elements[GENERATION_FILE_NAME]["content"]) == GEN.to_dict()
        repo.get_git_ref.return_value.edit.assert_called_once()
        assert repository.generation == GEN

    @pytest.mark.asyncio
    async def test_apply_snapshot_skips_the_commit_when_nothing_changed(
        self, repository, repo
    ):
        layout = repository._snapshot_layout(sample_tree().to_dict())
        layout[GENERATION_FILE_NAME] = repository._generation_content(GEN)
        from tgdcfs.core.repository.impl.metadata.github_repo import _blob_sha

        self.serve_tree(
            repo,
            [
                tree_entry(
                    path, EMPTY_BLOB_SHA if content is None else _blob_sha(content)
                )
                for path, content in layout.items()
            ],
        )

        await repository.apply_snapshot(sample_tree().to_dict(), GEN)

        repo.create_git_commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_truncated_tree_is_refused(self, repository, repo):
        tree = Mock()
        tree.truncated = True
        tree.tree = []
        repo.get_git_tree.return_value = tree

        with pytest.raises(Exception, match="too large"):
            await repository.apply_snapshot(sample_tree().to_dict(), GEN)
        repo.create_git_commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_export_reads_the_stats_first(self, repository, repo):
        stats = {"11": FileStat(size=5, created_at=1, modified_at=2).to_dict()}
        self.serve_tree(
            repo,
            [
                tree_entry("Movies/.gitkeep"),
                tree_entry("Movies/a.mkv.11"),
                tree_entry("Movies/.tgdcfsstats.json", sha="statsha"),
            ],
        )
        repository.metadata = TGFSMetadata(dir=repository._build_directory_structure())
        blob = Mock()
        blob.content = base64.b64encode(json.dumps(stats).encode()).decode()
        repo.get_git_blob.return_value = blob

        snapshot = await repository.export_snapshot()

        (movies,) = snapshot["dir"]["children"]
        assert movies["files"][0]["stat"] == stats["11"]
