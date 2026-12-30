from abc import ABCMeta, abstractmethod
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Iterator, List, Optional

from tgdcfs.core.model import (
    MetadataGeneration,
    TGFSDirectory,
    TGFSFileDesc,
    TGFSFileRef,
    TGFSFileVersion,
    TGFSMetadata,
    TreeChanges,
)
from tgdcfs.errors import MetadataNotInitialized
from tgdcfs.reqres import FileContent, SentFileMessage, UploadableFileMessage


@dataclass
class FDRepositoryResp:
    message_id: int
    fd: TGFSFileDesc
    # Mirror store key -> message id of the FD copy in that store.
    # Empty when redundancy is off.
    mirrors: Dict[str, int] = field(default_factory=dict)
    # Key of the store ``message_id`` was written to.
    store: Optional[str] = None


class IFileContentRepository(metaclass=ABCMeta):
    @abstractmethod
    async def save(self, file_msg: UploadableFileMessage) -> List[SentFileMessage]:
        pass

    @abstractmethod
    async def get(
        self,
        fv: TGFSFileVersion,
        begin: int,
        end: int,
        name: str,
        *,
        admit: bool = True,
    ) -> FileContent:
        """Bytes ``[begin, end]`` of the version, both ends inclusive.

        ``admit=False`` asks for the range without letting it open a new
        read-cache entry. An internal probe reads a handful of bytes and
        abandons the stream; admitting it would reserve the whole version
        and leave an entry behind that never receives a block. An entry
        that already exists is still read from and filled.
        """
        pass

    @abstractmethod
    async def update(self, message_id: int, buffer: bytes, name: str) -> int:
        pass

    async def stage(
        self, file_msg: UploadableFileMessage, version_id: str
    ) -> Optional[int]:
        """Take the whole upload into the local cache without touching a
        store (``write_ack: cache``); returns the bytes on disk, or
        ``None`` when the cache cannot take it and the caller has to
        upload the way it always did. Repositories without a cache
        return ``None``.
        """
        return None

    async def forget(self, version_ids: Iterable[str]) -> None:
        """The versions were deleted: drop whatever the repository kept
        for them locally (cache entries). Nothing to do by default."""
        return

    async def content_length(self, fv: TGFSFileVersion) -> int:
        """Logical size of the file as seen by the caller.

        Defaults to the stored on-wire size. The encryption decorator overrides
        this to subtract its per-chunk overhead and the file header so WebDAV
        clients see the plaintext length.
        """
        return fv.size


class IFDRepository(metaclass=ABCMeta):
    @abstractmethod
    async def save(
        self, fd: TGFSFileDesc, fr: Optional[TGFSFileRef] = None
    ) -> FDRepositoryResp:
        pass

    @abstractmethod
    async def get(
        self,
        fr: TGFSFileRef,
        include_all_versions: bool = False,
        validate: bool = True,
    ) -> TGFSFileDesc:
        """The descriptor of ``fr``. ``validate=False`` skips the check that
        its content messages still exist and trusts the recorded sizes."""
        pass


class IMetaDataRepository(metaclass=ABCMeta):
    def __init__(self):
        self.metadata: Optional[TGFSMetadata] = None
        # Whether the loaded tree carries stats; worked out on first ask.
        self._tree_has_stats: Optional[bool] = None

    async def init(self):
        self.metadata = await self.get()

    @abstractmethod
    async def push(self) -> None:
        pass

    @abstractmethod
    async def get(self) -> TGFSMetadata:
        pass

    # -- replication (several metadata backends per file system) -----------
    #
    # A replicated setup has one writer and replicas. The writer is used
    # like a single backend; the replicas receive whole snapshots of the
    # writer's tree, each stamped with a ``MetadataGeneration`` so the
    # newest state can be found again after a restart or an outage.

    # The stamp of the state this backend holds, as far as it is known:
    # set by ``read_generation``, ``write_generation`` and
    # ``apply_snapshot``.
    generation: Optional[MetadataGeneration] = None

    # Whether the tree objects of this backend write every change through
    # to it themselves (``github_repo``). Such a tree can only be served
    # while this backend is the writer; every other backend works on plain
    # directories and writes them on ``push``.
    owns_tree: bool = False

    # Applied to every serialized tree this backend writes or exports.
    # Per-directory routing uses it to leave out the subtrees that other
    # backends hold.
    snapshot_filter: Optional[Callable[[dict], dict]] = None

    def _serialize(self) -> dict:
        """The tree as written to the backend, filter applied."""
        if not self.metadata:
            raise MetadataNotInitialized()
        data = self.metadata.to_dict()
        if self.snapshot_filter is not None:
            data = self.snapshot_filter(data)
        return data

    async def read_generation(self) -> Optional[MetadataGeneration]:
        """The stamp stored in the backend; ``None`` when it holds none
        (never replicated, or written before stamps existed)."""
        raise NotImplementedError(
            f"{type(self).__name__} cannot take part in metadata replication"
        )

    async def write_generation(self, generation: MetadataGeneration) -> None:
        """Store ``generation`` as the stamp of the state this backend
        holds now (the writer's side of replication)."""
        raise NotImplementedError(
            f"{type(self).__name__} cannot take part in metadata replication"
        )

    async def export_snapshot(self) -> dict:
        """The whole tree, serialized, stats included."""
        return self._serialize()

    async def close(self) -> None:
        """Finish pending background writes; called on shutdown."""

    def status(self) -> Optional[dict]:
        """State of the replication for the management API; ``None``
        for a single backend."""
        return None

    # -- several instances on one file system -------------------------------

    async def pull_changes(self) -> Optional[TreeChanges]:
        """Apply what other instances changed in the backend to the tree in
        memory (``metadata.watch``); ``None`` when nothing new is there."""
        raise NotImplementedError(
            f"{type(self).__name__} cannot follow the changes of other instances"
        )

    def announce_change(self, fr: TGFSFileRef) -> None:
        """The descriptor of ``fr`` was edited in place. A backend whose
        stored tree does not show that leaves a mark for the instances
        that follow it (``metadata.announce_changes``)."""

    # -- structural changes --------------------------------------------------

    def check_removable(self, directory: TGFSDirectory) -> None:
        """Raise when ``directory`` may not be deleted or moved away."""

    async def move_dir(
        self,
        directory: TGFSDirectory,
        to_parent: TGFSDirectory,
        name: Optional[str] = None,
    ) -> TGFSDirectory:
        """Re-parent ``directory``; returns the directory at its new place."""
        await directory.move_to_async(to_parent, name)
        return directory

    async def apply_snapshot(
        self, snapshot: dict, generation: MetadataGeneration
    ) -> None:
        """Replace the stored state with ``snapshot`` and stamp it with
        ``generation`` (the replica's side of replication)."""
        raise NotImplementedError(
            f"{type(self).__name__} cannot take part in metadata replication"
        )

    def root(self) -> TGFSDirectory:
        if not self.metadata:
            raise MetadataNotInitialized
        return self.metadata.dir

    # -- file stats (``listing.stat_in_metadata``) -------------------------
    #
    # The defaults fit a backend that serializes the whole tree on every
    # push: the stats ride along on the file refs. A backend that keeps
    # them apart from the tree overrides all of this.

    # Whether ``push`` writes the stats of every file ref.
    push_writes_stats: bool = True

    async def load_stats(self, directory: TGFSDirectory) -> bool:
        """Put the stored stats of ``directory``'s files on their refs.

        Returns False when they could not be read; the caller must then
        not write that directory's stats, or it would drop the ones it
        could not see.
        """
        return True

    def stats_loaded(self, directory: TGFSDirectory) -> bool:
        """Whether the stored stats of ``directory`` are on its refs
        (``TGFSFileRef.stat_stored`` tells which refs have one)."""
        return True

    def stats_stored(self, directory: TGFSDirectory) -> bool:
        """Whether the store may hold stats for files in ``directory``."""
        if self._tree_has_stats is None:
            self._tree_has_stats = any(
                fr.stat is not None for fr in _iter_file_refs(self.root())
            )
        return self._tree_has_stats

    async def save_stats(
        self, directories: Iterable[TGFSDirectory], keep: bool
    ) -> None:
        """Write the stats of ``directories``; ``keep=False`` removes every
        stored stat instead (``stat_in_metadata`` turned off)."""
        if not keep:
            for fr in _iter_file_refs(self.root()):
                fr.stat = None
            self._tree_has_stats = False
        await self.push()


def _iter_file_refs(directory: TGFSDirectory) -> Iterator[TGFSFileRef]:
    yield from directory.find_files()
    for child in directory.find_dirs():
        yield from _iter_file_refs(child)
