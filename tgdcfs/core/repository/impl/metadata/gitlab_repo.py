"""The directory tree in a GitLab project (gitlab.com or self-hosted).

Same repo layout as ``github_repo`` (see ``git_layout``), so either host
can read a tree the other wrote. Unlike ``github_repo`` the tree is made
of plain directories: every ``push`` turns the project into the layout of
the tree in one commit, with only the files that changed. That makes the
backend cheap to promote to writer and to fill as a replica.

Directory dates are not stored; directories report the load time.
"""

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

import gitlab
from gitlab.exceptions import GitlabError

from tgdcfs.config import GitlabRepoConfig
from tgdcfs.core.model import MetadataGeneration, TGFSDirectory, TGFSMetadata
from tgdcfs.core.repository.impl.metadata.git_layout import (
    GENERATION_FILE_NAME,
    STATS_FILE_NAME,
    apply_stats,
    content_sha,
    diff_layout,
    generation_content,
    join_path,
    parse_tree,
    snapshot_layout,
    stored_name,
)
from tgdcfs.core.repository.interface import IMetaDataRepository
from tgdcfs.errors import MetadataNotInitialized, TechnicalError
from tgdcfs.net.proxy import ProxyConfig

logger = logging.getLogger(__name__)

COMMIT_MESSAGE = "Update metadata"


def _status(ex: Exception) -> Optional[int]:
    return getattr(ex, "response_code", None)


def _gitlab_session(proxy: Optional[ProxyConfig]) -> Any:
    """A ``requests`` session through ``proxy``; ``None`` lets
    python-gitlab make its own."""
    if proxy is None:
        return None
    import requests

    from tgdcfs.net.proxy import requests_adapter, requests_proxies

    session = requests.Session()
    # Only the config decides about proxies, not HTTPS_PROXY & co.
    session.trust_env = False
    session.proxies = requests_proxies(proxy)
    adapter = requests_adapter(proxy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class GitlabRepoMetadataRepository(IMetaDataRepository):
    owns_tree = False

    def __init__(
        self,
        config: GitlabRepoConfig,
        name_key: Optional[bytes] = None,
        proxy: Optional[ProxyConfig] = None,
        client: Any = None,
    ):
        super().__init__()
        self._config = config
        self._name_key = name_key
        if client is None:
            client = gitlab.Gitlab(
                config.url,
                private_token=config.access_token,
                ssl_verify=config.ssl_verify,
                session=_gitlab_session(proxy),
            )
        self._gl = client
        # No request: a lazy project object only knows its path.
        self._project = client.projects.get(config.project, lazy=True)
        self._where = f"{config.url}/{config.project}@{config.branch}"
        # The repo as last seen or written: path -> blob sha. ``None`` until
        # the first listing.
        self._remote: Optional[Dict[str, str]] = None
        # Folders whose stored stats have not been read yet:
        # id(folder) -> (folder, stats file path when loaded, blob sha).
        self._unread_stats: Dict[int, Tuple[TGFSDirectory, str, str]] = {}
        self._stats_reads: Dict[int, "asyncio.Future[bool]"] = {}
        self._lock = asyncio.Lock()
        self._branch_exists = True

    # -- reading -----------------------------------------------------------

    def _list(self) -> List[Tuple[str, str, str]]:
        """Every entry of the branch as ``(path, type, sha)``. Runs on a
        worker thread."""
        try:
            items = self._project.repository_tree(
                path="", ref=self._config.branch, recursive=True, get_all=True
            )
        except GitlabError as ex:
            if _status(ex) == 404:
                # An empty project, or a branch that is still to be made.
                self._branch_exists = False
                return []
            raise
        self._branch_exists = True
        return [(item["path"], item["type"], item["id"]) for item in items]

    async def get(self) -> TGFSMetadata:
        entries = await asyncio.to_thread(self._list)
        parsed = parse_tree(entries, self._name_key)
        self._remote = parsed.blobs
        self._unread_stats = dict(parsed.stats)
        return TGFSMetadata(dir=parsed.root)

    async def read_generation(self) -> Optional[MetadataGeneration]:
        self.generation = await asyncio.to_thread(self._read_generation)
        return self.generation

    def _read_generation(self) -> Optional[MetadataGeneration]:
        try:
            raw = self._project.files.raw(
                file_path=GENERATION_FILE_NAME, ref=self._config.branch
            )
        except GitlabError as ex:
            if _status(ex) == 404:
                return None
            raise
        try:
            return MetadataGeneration.from_dict(json.loads(raw))
        except ValueError as ex:
            logger.warning(f"Unreadable {GENERATION_FILE_NAME} in {self._where}: {ex}")
            return None

    # -- stats (``listing.stat_in_metadata``) ------------------------------

    def stats_loaded(self, directory: TGFSDirectory) -> bool:
        return id(directory) not in self._unread_stats

    def stats_stored(self, directory: TGFSDirectory) -> bool:
        return id(directory) in self._unread_stats or super().stats_stored(directory)

    async def load_stats(self, directory: TGFSDirectory) -> bool:
        key = id(directory)
        if key not in self._unread_stats:
            return True
        task = self._stats_reads.get(key)
        if task is None:
            task = asyncio.ensure_future(self._read_stats(key))
            self._stats_reads[key] = task
            task.add_done_callback(lambda _: self._stats_reads.pop(key, None))
        return await asyncio.shield(task)

    async def _read_stats(self, key: int) -> bool:
        entry = self._unread_stats.get(key)
        if entry is None:
            return True
        directory, path, sha = entry
        try:
            raw = await asyncio.to_thread(self._project.repository_raw_blob, sha)
            entries = json.loads(raw)
            if not isinstance(entries, dict):
                raise ValueError("not a JSON object")
        except Exception as ex:
            logger.warning(f"Could not read {path} from {self._where}: {ex}")
            return False
        apply_stats(directory, entries)
        self._unread_stats.pop(key, None)
        return True

    async def _read_all_stats(self) -> None:
        keys = list(self._unread_stats)
        if not all(await asyncio.gather(*(self._read_stats(k) for k in keys))):
            raise TechnicalError(f"Could not read every stats file of {self._where}")

    # -- writing -----------------------------------------------------------

    async def push(self) -> None:
        if not self.metadata:
            raise MetadataNotInitialized()
        layout = await self._layout()
        if self.generation is not None:
            layout[GENERATION_FILE_NAME] = generation_content(self.generation.to_dict())
        async with self._lock:
            await asyncio.to_thread(self._commit, layout)

    async def _layout(self) -> Dict[str, Optional[str]]:
        """The layout of the tree in memory. Folders whose stats were not
        read keep their stats file as it is; one that moved since the
        load is read first, so its stats can go along."""
        root = self.metadata.dir if self.metadata else None
        for key, (directory, path, _) in list(self._unread_stats.items()):
            if not _attached(directory, root):
                self._unread_stats.pop(key, None)
            elif join_path(self._folder_path(directory), STATS_FILE_NAME) != path:
                await self.load_stats(directory)
        kept = {
            self._folder_path(directory): sha
            for directory, _, sha in self._unread_stats.values()
        }

        def stats_of(_directory: dict, folder: str) -> Optional[str]:
            # A marker the commit turns into "leave the file alone".
            sha = kept.get(folder)
            return None if sha is None else _Keep(sha)

        return snapshot_layout(self._serialize(), self._name_key, stats_of=stats_of)

    def _folder_path(self, directory: TGFSDirectory) -> str:
        parts: List[str] = []
        node: Optional[TGFSDirectory] = directory
        while node is not None and node.parent is not None:
            if getattr(node, "route_root", False):
                break
            parts.append(stored_name(self._name_key, node.name))
            node = node.parent
        return "/".join(reversed(parts))

    def _commit(self, layout: Dict[str, Optional[str]]) -> None:
        """One commit that turns the branch into ``layout``. Runs on a
        worker thread, under the lock. A commit refused because the branch
        moved (another writer) is retried once against a fresh listing."""
        for attempt in range(2):
            if self._remote is None or attempt:
                self._remote = {
                    path: sha for path, kind, sha in self._list() if kind == "blob"
                }
            remote = self._remote
            # A stats file that was never read stays as it is; it cannot
            # be rewritten without its content.
            kept = {p for p, c in layout.items() if isinstance(c, _Keep)}
            wanted = {p: c for p, c in layout.items() if p not in kept}
            create, update, delete = diff_layout(
                {p: sha for p, sha in remote.items() if p not in kept}, wanted
            )
            if not (create or update or delete):
                return
            actions = (
                [_action("create", p, c) for p, c in create]
                + [_action("update", p, c) for p, c in update]
                + [{"action": "delete", "file_path": p} for p in delete]
            )
            data: Dict[str, Any] = {
                "branch": self._config.branch,
                "commit_message": COMMIT_MESSAGE,
                "actions": actions,
            }
            try:
                if not self._branch_exists:
                    self._start_branch(data)
                self._project.commits.create(data)
            except GitlabError as ex:
                if attempt == 0 and _status(ex) in (400, 409):
                    logger.info(
                        f"Commit to {self._where} refused ({_status(ex)}), "
                        f"retrying against the current branch"
                    )
                    continue
                raise
            for path, content in create + update:
                remote[path] = content_sha(content)
            for path in delete:
                remote.pop(path, None)
            self._branch_exists = True
            logger.info(
                f"Committed {len(actions)} change(s) of the metadata to {self._where}"
            )
            return

    def _start_branch(self, data: Dict[str, Any]) -> None:
        """A missing branch is created from the default branch, if the
        project has one; an empty project takes the first commit as is."""
        try:
            project = self._gl.projects.get(self._config.project)
            default = getattr(project, "default_branch", None)
        except GitlabError:
            default = None
        if default and default != self._config.branch:
            data["start_branch"] = default

    # -- replication -------------------------------------------------------

    async def write_generation(self, generation: MetadataGeneration) -> None:
        self.generation = generation
        await self.push()

    async def export_snapshot(self) -> dict:
        await self._read_all_stats()
        return self._serialize()

    async def apply_snapshot(
        self, snapshot: dict, generation: MetadataGeneration
    ) -> None:
        self.metadata = TGFSMetadata.from_dict(snapshot)
        self._unread_stats = {}
        self._tree_has_stats = None
        self.generation = generation
        await self.push()


class _Keep(str):
    """Layout content standing for "the stored file with this sha"."""

    sha: str

    def __new__(cls, sha: str) -> "_Keep":
        obj = super().__new__(cls, "")
        obj.sha = sha
        return obj


def _action(kind: str, path: str, content: Optional[str]) -> Dict[str, str]:
    return {"action": kind, "file_path": path, "content": content or ""}


def _attached(directory: TGFSDirectory, root: Optional[TGFSDirectory]) -> bool:
    node: Optional[TGFSDirectory] = directory
    while node is not None and node.parent is not None:
        if not any(child is node for child in node.parent.children):
            return False
        if getattr(node, "route_root", False):
            return True
        node = node.parent
    return node is root or root is None
