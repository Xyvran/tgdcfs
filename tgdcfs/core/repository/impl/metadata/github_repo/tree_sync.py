"""Follow the metadata repo while the server runs (``metadata.watch``) and
announce edits that leave no trace in it (``metadata.announce_changes``).

The tree used to be read once, at startup, so a change made by another
instance only showed up after a restart. ``RepoFollower`` asks for the
branch head with a conditional request, and when it moved reads the repo
tree (one request) and applies the difference to the tree in memory. The
folder objects of everything that did not change stay the same, so
transfers in flight and every cache keyed by them survive.

The difference is taken between two states of the *repo*, never between
the repo and the tree in memory: a file this instance is just adding is in
neither of the two and is left alone.

An overwritten file keeps its path in the repo, because the path holds the
id of the descriptor message and that message is edited in place. Nobody
watching the repo could see it. ``ContentAnnouncer`` therefore gives the
(otherwise empty) file ref a new content after such an edit; readers only
ever look at the name, so the content is free to use.
"""

import asyncio
import base64
import datetime
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from github import GithubException, InputGitTreeElement

from tgdcfs.core.model import FileStat, TGFSDirectory, TGFSFileRef, TreeChanges
from tgdcfs.core.repository.impl.metadata.git_layout import (
    GITKEEP,
    is_generation_file,
)
from tgdcfs.errors import TechnicalError

from .dir_timestamps import DirTimestampStore
from .gh_directory import GithubConfig, GithubDirectory
from .stats_file import ANNOUNCE_COMMIT_PREFIX, STATS_FILE_NAME

logger = logging.getLogger(__name__)

# An announcement waits until no further edit came in for ANNOUNCE_QUIET
# seconds, but not longer than ANNOUNCE_MAX_DELAY: a bulk upload or a
# backfill edits a descriptor every few seconds and must not cost one
# commit each.
ANNOUNCE_QUIET = 3.0
ANNOUNCE_MAX_DELAY = 30.0
ANNOUNCE_RETRY_DELAY = 30.0
ANNOUNCE_ATTEMPTS = 5
ANNOUNCE_BACKOFF = 1.0

DecodeName = Callable[[str], Tuple[str, bool]]


def _split(path: str) -> Tuple[str, str]:
    parent, _, segment = path.rpartition("/")
    return parent, segment


def _ancestors(path: str) -> Iterable[str]:
    """The folders above ``path``, without the root."""
    parent = _split(path)[0]
    while parent:
        yield parent
        parent = _split(parent)[0]


def _folders_of(blobs: Iterable[str]) -> Set[str]:
    """Every folder that exists because of ``blobs``: git has no empty
    ones."""
    found: Set[str] = set()
    for path in blobs:
        for folder in _ancestors(path):
            if folder in found:
                break
            found.add(folder)
    return found


@dataclass
class RepoDiff:
    """The difference between two states of the repo, by storage path."""

    head: str
    blobs: Dict[str, str]
    added: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    modified: List[str] = field(default_factory=list)
    new_folders: List[str] = field(default_factory=list)
    gone_folders: List[str] = field(default_factory=list)
    # Date of the head commit; only read when a folder's dates move.
    date: Optional[datetime.datetime] = None

    @property
    def empty(self) -> bool:
        return not (self.added or self.removed or self.modified)


def diff_blobs(head: str, old: Dict[str, str], new: Dict[str, str]) -> RepoDiff:
    diff = RepoDiff(
        head=head,
        blobs=new,
        added=sorted(p for p in new if p not in old),
        removed=sorted(p for p in old if p not in new),
        modified=sorted(p for p, sha in new.items() if old.get(p, sha) != sha),
    )
    if diff.added or diff.removed:
        before, after = _folders_of(old), _folders_of(new)
        diff.new_folders = sorted(after - before)
        # Deepest first, so a folder is empty by the time its turn comes.
        diff.gone_folders = sorted(before - after, reverse=True)
    return diff


class RepoFollower:
    def __init__(
        self,
        ghc: GithubConfig,
        timestamps: DirTimestampStore,
        decode_name: DecodeName,
        root: Callable[[], TGFSDirectory],
    ):
        self._ghc = ghc
        self._timestamps = timestamps
        self._decode_name = decode_name
        self._root = root
        # The repo state the tree in memory reflects: path -> blob sha.
        self.known: Dict[str, str] = {}
        self._head: Optional[str] = None
        self._etag: Optional[str] = None

    def loaded(self, blobs: Dict[str, str]) -> None:
        """The tree was (re)built from ``blobs``. The commit they belong to
        is not known, so the next look compares against them in any case."""
        self.known = blobs
        self._head = None
        self._etag = None

    async def pull(self) -> Optional[TreeChanges]:
        """Bring the tree in memory up to the branch head; ``None`` when the
        head did not move."""
        head = await asyncio.to_thread(self._read_head)
        if head is None or head == self._head:
            return None
        # No commit of this instance may land between the two repo states
        # and the tree they are applied to.
        async with self._ghc.exclusive():
            diff = await asyncio.to_thread(self._read_diff, head)
            stats = await self._read_changed_stats(diff)
            changes = self._apply(diff, stats)
            self.known = diff.blobs
            self._head = head
        return changes

    # -- reading (worker threads) --------------------------------------------

    def _read_head(self) -> Optional[str]:
        """The sha of the branch head; ``None`` when GitHub says it did not
        change. That answer (304) does not count against the rate limit."""
        repo = self._ghc.repo
        headers = {"If-None-Match": self._etag} if self._etag else {}
        status, response, body = repo.requester.requestJson(
            "GET", f"{repo.url}/git/ref/heads/{self._ghc.commit}", headers=headers
        )
        if status == 304:
            return None
        if status != 200:
            raise TechnicalError(
                f"GitHub answered {status} for the head of "
                f"{self._ghc.repo_name}@{self._ghc.commit}"
            )
        head = str(json.loads(body)["object"]["sha"])
        if head == self._head:
            self._etag = response.get("etag")
        # A new head keeps the old tag until it was applied: should that
        # fail, the next look must not be told that nothing changed.
        return head

    def _read_diff(self, head: str) -> RepoDiff:
        tree = self._ghc.repo.get_git_tree(head, recursive=True)
        if tree.truncated:
            raise TechnicalError(
                f"The tree of {self._ghc.repo_name}@{self._ghc.commit} is too "
                f"large to be read in one piece; changes cannot be followed"
            )
        blobs = {entry.path: entry.sha for entry in tree.tree if entry.type == "blob"}
        diff = diff_blobs(head, self.known, blobs)
        if diff.added or diff.removed:
            diff.date = self._ghc.repo.get_git_commit(head).committer.date
        return diff

    async def _read_changed_stats(self, diff: RepoDiff) -> Dict[str, dict]:
        """The new stats of folders whose stats are in use already; the
        others are read on their first listing."""
        wanted = []
        for path in (*diff.added, *diff.modified):
            parent, segment = _split(path)
            if segment != STATS_FILE_NAME:
                continue
            directory = self._find(parent)
            if (
                directory is not None
                and directory.stats_loaded
                and directory.stats_sha not in (None, diff.blobs[path])
            ):
                wanted.append(path)

        def read(path: str) -> Optional[dict]:
            try:
                blob = self._ghc.repo.get_git_blob(diff.blobs[path])
                entries = json.loads(base64.b64decode(blob.content))
                return entries if isinstance(entries, dict) else None
            except Exception as ex:
                logger.warning(
                    f"Could not read {path} from {self._ghc.repo_name}: {ex}"
                )
                return None

        res: Dict[str, dict] = {}
        for path in wanted:
            entries = await asyncio.to_thread(read, path)
            if entries is not None:
                res[path] = entries
        return res

    # -- applying (event loop, no await) -------------------------------------

    def _child(self, parent: GithubDirectory, segment: str) -> Optional[Any]:
        name, _ = self._decode_name(segment)
        found = [d for d in parent.find_dirs([name]) if isinstance(d, GithubDirectory)]
        # A repo can hold a folder under its plain and its encrypted name.
        for directory in found:
            if directory._storage_name == segment:
                return directory
        return None

    def _find(self, path: str) -> Optional[GithubDirectory]:
        node = self._root()
        if not isinstance(node, GithubDirectory):
            return None
        for segment in path.split("/") if path else ():
            child = self._child(node, segment)
            if child is None:
                return None
            node = child
        return node

    def _ensure(self, path: str) -> GithubDirectory:
        found = self._find(path)
        if found is not None:
            return found
        parent_path, segment = _split(path)
        parent = self._ensure(parent_path)
        name, encrypted = self._decode_name(segment)
        child = GithubDirectory(self._ghc, name, parent, stored_encrypted=encrypted)
        parent.children.append(child)
        return child

    def _ref(self, path: str) -> Optional[Tuple[str, str, int]]:
        """``(folder, file name, descriptor id)`` of a file ref's path;
        ``None`` for every other file."""
        parent, segment = _split(path)
        if segment in (GITKEEP, STATS_FILE_NAME) or is_generation_file(path):
            return None
        stored_name, dot, message_id = segment.rpartition(".")
        if not dot or not stored_name or not message_id.isdigit():
            return None
        return parent, self._decode_name(stored_name)[0], int(message_id)

    def _plain(self, path: str) -> str:
        return "/" + "/".join(self._decode_name(s)[0] for s in path.split("/") if s)

    @staticmethod
    def _file_in(
        directory: Optional[TGFSDirectory], name: str, message_id: int
    ) -> Optional[TGFSFileRef]:
        if directory is None:
            return None
        for fr in directory.find_files([name]):
            if fr.message_id == message_id:
                return fr
        return None

    def _apply(self, diff: RepoDiff, stats: Dict[str, dict]) -> TreeChanges:
        changes = TreeChanges(revision=diff.head)
        folders: Set[str] = set()

        def report(kind: List[str], parent: str, name: str) -> None:
            plain = self._plain(parent)
            kind.append(f"{plain.rstrip('/')}/{name}")
            folders.add(parent)

        # Removals first, so a file replaced by another of the same name
        # makes room for it.
        moved: Dict[int, TGFSFileRef] = {}
        for path in diff.removed:
            if (ref := self._ref(path)) is None:
                continue
            parent, name, message_id = ref
            directory = self._find(parent)
            fr = self._file_in(directory, name, message_id)
            if directory is not None and fr is not None:
                directory.files.remove(fr)
                moved[message_id] = fr
            report(changes.removed, parent, name)

        for path in diff.new_folders:
            self._ensure(path)
            folders.update((path, _split(path)[0]))

        for path in diff.added:
            if (ref := self._ref(path)) is None:
                continue
            parent, name, message_id = ref
            self._add(self._ensure(parent), name, message_id, moved.get(message_id))
            report(changes.added, parent, name)

        for path in diff.modified:
            if (ref := self._ref(path)) is None:
                continue
            parent, name, message_id = ref
            fr = self._file_in(self._find(parent), name, message_id)
            if fr is not None:
                # Read again from the descriptor; a read under way right now
                # must not store what it saw before the change.
                fr.stat = None
                fr.stat_epoch += 1
            changes.stale_descriptors.append(message_id)
            report(changes.modified, parent, name)

        for path in diff.gone_folders:
            gone = self._find(path)
            if gone is not None and gone.parent is not None:
                if gone.files or gone.children:
                    # Something this instance is just adding there.
                    logger.info(f"Keeping {self._plain(path)}: it is in use here")
                    continue
                siblings = gone.parent.children
                siblings[:] = [d for d in siblings if d is not gone]
            folders.discard(path)
            folders.add(_split(path)[0])

        self._apply_stats(diff, stats)
        self._apply_dates(diff)
        # Taken in the order of the stored names, which may be encrypted.
        for paths in (changes.added, changes.removed, changes.modified):
            paths.sort()
        changes.folders = sorted(self._plain(p) for p in folders if self._exists(p))
        return changes

    def _exists(self, path: str) -> bool:
        return not path or self._find(path) is not None

    def _add(
        self,
        directory: GithubDirectory,
        name: str,
        message_id: int,
        moved: Optional[TGFSFileRef],
    ) -> None:
        for other in directory.find_files([name]):
            if other.message_id >= message_id:
                # This instance made it, or a newer file has the name.
                if other.message_id > message_id:
                    logger.warning(
                        f"{directory.absolute_path}/{name} exists twice in "
                        f"{self._ghc.repo_name}; the newer one is served"
                    )
                return
            directory.files.remove(other)
        fr = directory.attach_file_ref(name, message_id)
        if moved is not None:
            # The same descriptor under a new path: what is known of the
            # file moves along.
            fr.mirrors, fr.store = dict(moved.mirrors), moved.store
            fr.stat, fr.stat_epoch = moved.stat, moved.stat_epoch

    def _apply_stats(self, diff: RepoDiff, stats: Dict[str, dict]) -> None:
        for path in diff.removed:
            parent, segment = _split(path)
            if segment == STATS_FILE_NAME and (directory := self._find(parent)):
                directory.stats_sha = None
        for path in (*diff.added, *diff.modified):
            parent, segment = _split(path)
            if segment != STATS_FILE_NAME:
                continue
            directory = self._find(parent)
            if directory is None or directory.stats_sha == diff.blobs[path]:
                # Written by this instance.
                continue
            directory.stats_sha = diff.blobs[path]
            entries = stats.get(path)
            directory.stats_loaded = entries is not None
            for fr in directory.find_files() if entries is not None else ():
                entry = (entries or {}).get(str(fr.message_id))
                fr.stat = FileStat.from_dict(entry)
                fr.stat_stored = entry is not None
                fr.stat_epoch += 1

    def _apply_dates(self, diff: RepoDiff) -> None:
        """Move the dates of the folders a file was added to or removed
        from, and of the ones above them, as the git history will say."""
        if diff.date is None:
            return
        touched = {
            folder
            for path in (*diff.added, *diff.removed)
            if _split(path)[1] != STATS_FILE_NAME and not is_generation_file(path)
            for folder in _ancestors(path)
        }
        new = set(diff.new_folders)
        for path in touched:
            if (directory := self._find(path)) is None:
                continue
            directory.modified_at = diff.date
            if path in new:
                directory.created_at = diff.date
        if touched:
            self._root().modified_at = diff.date
        self._timestamps.advance(
            diff.head, diff.date, touched, new=new, gone=set(diff.gone_folders)
        )


class ContentAnnouncer:
    """Commits a new content for the refs of files whose descriptor was
    edited in place, many at a time."""

    def __init__(self, ghc: GithubConfig):
        self._ghc = ghc
        self._pending: Dict[int, TGFSFileRef] = {}
        self._first = self._last = 0.0
        self._task: Optional["asyncio.Task[None]"] = None

    def add(self, fr: TGFSFileRef) -> None:
        now = time.monotonic()
        if not self._pending:
            self._first = now
        self._last = now
        # By identity: refs compare by content.
        self._pending[id(fr)] = fr
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        while self._pending:
            due = min(self._last + ANNOUNCE_QUIET, self._first + ANNOUNCE_MAX_DELAY)
            if (wait := due - time.monotonic()) > 0:
                await asyncio.sleep(wait)
                continue
            try:
                await self.flush()
            except Exception as ex:
                logger.warning(
                    f"Could not announce changed files in {self._ghc.repo_name}, "
                    f"trying again: {ex}"
                )
                await asyncio.sleep(ANNOUNCE_RETRY_DELAY)

    async def flush(self) -> None:
        pending, self._pending = self._pending, {}
        if not pending:
            return
        try:
            async with self._ghc.exclusive():
                # The paths are taken under the lock: no move or delete of
                # this instance can come between them and the commit.
                paths = [
                    fr.location._file_ref_candidates(fr)
                    for fr in pending.values()
                    if isinstance(fr.location, GithubDirectory)
                    and any(f is fr for f in fr.location.find_files([fr.name]))
                    and fr.location.is_attached()
                ]
                if paths:
                    await asyncio.to_thread(self._ghc.write_sync, self._commit, paths)
        except BaseException:
            self._pending = {**pending, **self._pending}
            raise

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                logger.debug("Announcer stopped")
        try:
            await self.flush()
        except Exception as ex:
            logger.error(
                f"Changed files not announced in {self._ghc.repo_name}; other "
                f"instances may show their old content until they restart: {ex}"
            )

    def _commit(self, candidates: List[List[str]]) -> None:
        """Runs on a worker thread, under the write lock."""
        repo = self._ghc.repo
        content = f"{uuid.uuid4().hex}\n"
        for attempt in range(ANNOUNCE_ATTEMPTS):
            if attempt:
                time.sleep(ANNOUNCE_BACKOFF * attempt)
            ref = repo.get_git_ref(f"heads/{self._ghc.commit}")
            base = repo.get_git_commit(ref.object.sha)
            tree = repo.get_git_tree(base.tree.sha, recursive=True)
            existing = {entry.path for entry in tree.tree if entry.type == "blob"}
            # Only refs the repo has: writing any other path would bring a
            # file back that was deleted meanwhile.
            paths = [
                path
                for options in candidates
                if (path := next((p for p in options if p in existing), None))
            ]
            if not paths:
                return
            elements = [
                InputGitTreeElement(
                    path=path, mode="100644", type="blob", content=content
                )
                for path in dict.fromkeys(paths)
            ]
            commit = repo.create_git_commit(
                f"{ANNOUNCE_COMMIT_PREFIX} of {len(elements)} file(s)",
                repo.create_git_tree(elements, base_tree=base.tree),
                [base],
            )
            try:
                ref.edit(commit.sha)
                return
            except GithubException as ex:
                if attempt + 1 == ANNOUNCE_ATTEMPTS:
                    raise
                logger.info(
                    f"Branch {self._ghc.commit} moved while announcing changed "
                    f"files ({ex.status}), retrying"
                )
