import json
from typing import Dict, List, Optional
from unittest.mock import Mock

import pytest
from gitlab.exceptions import GitlabCreateError, GitlabGetError

from tgdcfs.config import GitlabRepoConfig
from tgdcfs.core.model import FileStat, MetadataGeneration, TGFSDirectory, TGFSMetadata
from tgdcfs.core.repository.impl.metadata.git_layout import (
    GENERATION_FILE_NAME,
    blob_sha,
)
from tgdcfs.core.repository.impl.metadata.gitlab_repo import (
    GitlabRepoMetadataRepository,
)
from tgdcfs.crypto.path_names import encrypt_path_name

GEN = MetadataGeneration(generation=3, written_at=1, writer="gl")


class FakeProject:
    """The parts of a python-gitlab project the backend uses, on a dict
    of path -> content."""

    def __init__(self, files: Optional[Dict[str, str]] = None, branch_exists=True):
        self.files_by_path: Dict[str, str] = dict(files or {})
        self.branch_exists = branch_exists
        self.commits = Mock()
        self.commits.create.side_effect = self._commit
        self.files = Mock()
        self.files.raw.side_effect = self._raw
        self.commit_log: List[dict] = []
        self.fail_next_commit: Optional[Exception] = None
        self.tree_calls = 0
        self.default_branch = "main"

    def repository_tree(self, path, ref, recursive, get_all):
        self.tree_calls += 1
        if not self.branch_exists:
            raise GitlabGetError("404 Tree Not Found", 404)
        dirs = set()
        items = []
        for file_path, content in self.files_by_path.items():
            parts = file_path.split("/")
            for i in range(1, len(parts)):
                dirs.add("/".join(parts[:i]))
            items.append({"path": file_path, "type": "blob", "id": blob_sha(content)})
        items += [{"path": d, "type": "tree", "id": "t"} for d in sorted(dirs)]
        return items

    def repository_raw_blob(self, sha):
        for content in self.files_by_path.values():
            if blob_sha(content) == sha:
                return content.encode()
        raise GitlabGetError("404", 404)

    def _raw(self, file_path, ref):
        if file_path not in self.files_by_path:
            raise GitlabGetError("404 File Not Found", 404)
        return self.files_by_path[file_path].encode()

    def _commit(self, data):
        if self.fail_next_commit is not None:
            ex, self.fail_next_commit = self.fail_next_commit, None
            raise ex
        self.commit_log.append(data)
        for action in data["actions"]:
            path = action["file_path"]
            if action["action"] == "create":
                assert path not in self.files_by_path, path
                self.files_by_path[path] = action["content"]
            elif action["action"] == "update":
                assert path in self.files_by_path, path
                self.files_by_path[path] = action["content"]
            elif action["action"] == "delete":
                assert path in self.files_by_path, path
                del self.files_by_path[path]
        self.branch_exists = True


def make(project: FakeProject, name_key=None) -> GitlabRepoMetadataRepository:
    client = Mock()
    client.projects.get.side_effect = lambda path, lazy=False: project
    config = GitlabRepoConfig(
        project="me/meta",
        branch="main",
        access_token="t",
        url="https://git.example.com",
    )
    return GitlabRepoMetadataRepository(config, name_key=name_key, client=client)


def stats_json(**entries: FileStat) -> str:
    return json.dumps(
        {k: v.to_dict() for k, v in entries.items()},
        sort_keys=True,
        separators=(",", ":"),
    )


class TestReading:
    @pytest.mark.asyncio
    async def test_the_tree_comes_from_one_listing(self):
        project = FakeProject(
            {
                "Movies/.gitkeep": "",
                "Movies/a.mkv.11": "",
                "notes.txt.12": "",
                GENERATION_FILE_NAME: json.dumps(GEN.to_dict()),
                "README.md": "hello",
            }
        )
        repo = make(project)

        metadata = await repo.get()

        root = metadata.dir
        assert [f.name for f in root.files] == ["notes.txt"]
        assert [f.message_id for f in root.find_dir("Movies").files] == [11]
        assert project.tree_calls == 1

    @pytest.mark.asyncio
    async def test_encrypted_names_are_decoded(self):
        key = bytes(range(64))
        folder = encrypt_path_name(key, "Movies")
        project = FakeProject(
            {
                f"{folder}/.gitkeep": "",
                f"{folder}/{encrypt_path_name(key, 'a.mkv')}.11": "",
            }
        )

        metadata = await make(project, name_key=key).get()

        assert [f.name for f in metadata.dir.find_dir("Movies").files] == ["a.mkv"]

    @pytest.mark.asyncio
    async def test_generation(self):
        project = FakeProject({GENERATION_FILE_NAME: json.dumps(GEN.to_dict())})

        assert await make(project).read_generation() == GEN
        assert await make(FakeProject()).read_generation() is None

    @pytest.mark.asyncio
    async def test_an_empty_project_is_an_empty_tree(self):
        metadata = await make(FakeProject(branch_exists=False)).get()

        assert metadata.dir.files == [] and metadata.dir.children == []

    @pytest.mark.asyncio
    async def test_stats_are_read_on_demand(self):
        stat = FileStat(size=5, created_at=1, modified_at=2)
        project = FakeProject(
            {
                "Movies/.gitkeep": "",
                "Movies/a.mkv.11": "",
                "Movies/.tgdcfsstats.json": stats_json(**{"11": stat}),
            }
        )
        repo = make(project)
        repo.metadata = await repo.get()
        movies = repo.metadata.dir.find_dir("Movies")

        assert not repo.stats_loaded(movies)
        assert repo.stats_stored(movies)
        assert await repo.load_stats(movies)

        assert repo.stats_loaded(movies)
        assert movies.files[0].stat == stat


class TestWriting:
    @pytest.mark.asyncio
    async def test_a_push_commits_only_what_changed(self):
        project = FakeProject(
            {"Movies/.gitkeep": "", "Movies/a.mkv.11": "", "old.txt.3": ""}
        )
        repo = make(project)
        repo.metadata = await repo.get()
        root = repo.metadata.dir
        root.delete_file_ref(root.find_file("old.txt"))
        root.find_dir("Movies").create_file_ref("b.mkv", 12)

        await repo.push()

        (commit,) = project.commit_log
        assert sorted((a["action"], a["file_path"]) for a in commit["actions"]) == [
            ("create", "Movies/b.mkv.12"),
            ("delete", "old.txt.3"),
        ]
        assert commit["branch"] == "main"

        await repo.push()
        assert len(project.commit_log) == 1

    @pytest.mark.asyncio
    async def test_unread_stats_stay_untouched(self):
        stat = FileStat(size=5, created_at=1, modified_at=2)
        stats = stats_json(**{"11": stat})
        project = FakeProject(
            {
                "Movies/.gitkeep": "",
                "Movies/a.mkv.11": "",
                "Movies/.tgdcfsstats.json": stats,
            }
        )
        repo = make(project)
        repo.metadata = await repo.get()
        repo.metadata.dir.create_file_ref("x.txt", 13)

        await repo.push()

        assert project.files_by_path["Movies/.tgdcfsstats.json"] == stats
        (commit,) = project.commit_log
        assert [a["file_path"] for a in commit["actions"]] == ["x.txt.13"]

    @pytest.mark.asyncio
    async def test_a_moved_folder_takes_its_stats_along(self):
        stat = FileStat(size=5, created_at=1, modified_at=2)
        project = FakeProject(
            {
                "Movies/.gitkeep": "",
                "Movies/a.mkv.11": "",
                "Movies/.tgdcfsstats.json": stats_json(**{"11": stat}),
            }
        )
        repo = make(project)
        repo.metadata = await repo.get()
        repo.metadata.dir.find_dir("Movies").name = "Films"

        await repo.push()

        assert "Movies/.tgdcfsstats.json" not in project.files_by_path
        assert json.loads(project.files_by_path["Films/.tgdcfsstats.json"]) == {
            "11": stat.to_dict()
        }

    @pytest.mark.asyncio
    async def test_a_snapshot_with_stamp(self):
        project = FakeProject({"stale.txt.1": "", "README.md": "keep me"})
        repo = make(project)
        root = TGFSDirectory.root_dir()
        root.create_dir("D").create_file_ref("f", 2)
        root.find_dir("D").files[0].stat = FileStat(size=1, created_at=1, modified_at=1)

        await repo.apply_snapshot(TGFSMetadata(dir=root).to_dict(), GEN)

        assert sorted(project.files_by_path) == [
            GENERATION_FILE_NAME,
            "D/.gitkeep",
            "D/.tgdcfsstats.json",
            "D/f.2",
            "README.md",
        ]
        assert json.loads(project.files_by_path[GENERATION_FILE_NAME]) == GEN.to_dict()

    @pytest.mark.asyncio
    async def test_a_missing_branch_starts_from_the_default_branch(self):
        project = FakeProject(branch_exists=False)
        project.default_branch = "trunk"
        repo = make(project)
        repo.metadata = await repo.get()
        repo.metadata.dir.create_file_ref("a", 1)

        await repo.push()

        assert project.commit_log[0]["start_branch"] == "trunk"

    @pytest.mark.asyncio
    async def test_a_refused_commit_is_retried_on_a_fresh_listing(self):
        project = FakeProject({"a.1": ""})
        repo = make(project)
        repo.metadata = await repo.get()
        # Someone else removed the file meanwhile.
        del project.files_by_path["a.1"]
        project.fail_next_commit = GitlabCreateError(
            "A file with this name doesn't exist", 400
        )
        repo.metadata.dir.create_file_ref("b", 2)
        repo.metadata.dir.delete_file_ref(repo.metadata.dir.find_file("a"))

        await repo.push()

        assert sorted(project.files_by_path) == ["b.2"]

    @pytest.mark.asyncio
    async def test_export_reads_every_stat(self):
        stat = FileStat(size=5, created_at=1, modified_at=2)
        project = FakeProject(
            {
                "M/.gitkeep": "",
                "M/a.11": "",
                "M/.tgdcfsstats.json": stats_json(**{"11": stat}),
            }
        )
        repo = make(project)
        repo.metadata = await repo.get()

        snapshot = await repo.export_snapshot()

        assert snapshot["dir"]["children"][0]["files"][0]["stat"] == stat.to_dict()
