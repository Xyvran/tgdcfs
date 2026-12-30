"""One directory tree held by several metadata backends.

One backend is the writer and is used like a single backend; the others
are replicas. After a write the replicas are brought up to date in the
background: debounced by ``flush_interval``, the writer's generation is
bumped and stored at the writer first, then the same snapshot and stamp
go to every replica. A replica that fails is retried every
``health_interval`` until it caught up.

At startup every backend is asked for its stamp in parallel. The tree
comes from the fastest backend holding the newest generation; on a tie
the writer wins, since it may hold writes made after its last stamp.
Backends found behind are caught up.

With ``auto_promote`` a replica takes over when the writer fails: when a
write to it fails, when its stamp cannot be stored, or (for a writer
whose tree writes through, ``github_repo``) when two health probes in a
row fail. The new writer gets the tree in memory, stamped one generation
higher, so the old writer counts as behind once it returns and is caught
up like any replica. The writes the old writer acknowledged but had not
replicated yet are missing from the new writer; at most
``flush_interval`` worth.

A backend that could not be read when the tree was loaded, or that was
the writer when it failed, may hold changes nobody else has. It is never
overwritten unseen: once it answers, its tree is read first. A newer
tree is taken over as long as nothing was written since the start.
Otherwise the current tree stays, and a tree with file entries the
current one lacks is saved to ``conflict_dir`` before the backend is
caught up.

See ``docs/design/metadata-redundancy.md``.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from tgdcfs.core.model import (
    MetadataGeneration,
    TGFSDirectory,
    TGFSFileRef,
    TGFSMetadata,
)
from tgdcfs.core.repository.interface import IMetaDataRepository
from tgdcfs.errors import MetadataNotInitialized, TechnicalError

logger = logging.getLogger(__name__)

# How long one backend call of the replication may take.
DEFAULT_CALL_TIMEOUT = 120.0
# Weight of the newest sample in the moving latency average.
LATENCY_WEIGHT = 0.3
# Failed health probes in a row before a writer is given up.
PROBE_FAILURES_BEFORE_PROMOTION = 2


@dataclass
class BackendState:
    """What is known about one backend of the group."""

    name: str
    repo: IMetaDataRepository
    kind: str = ""
    generation: Optional[MetadataGeneration] = None
    # Moving average of the answer time, seconds.
    latency: Optional[float] = None
    reachable: bool = True
    # Holds an older state than the writer.
    behind: bool = False
    # What it stores is known to this process, so it can be overwritten.
    verified: bool = False
    last_error: Optional[str] = None
    probe_failures: int = field(default=0, repr=False)

    def observe(self, seconds: float) -> None:
        if self.latency is None:
            self.latency = seconds
        else:
            self.latency += LATENCY_WEIGHT * (seconds - self.latency)

    def failed(self, ex: BaseException) -> None:
        self.reachable = False
        self.behind = True
        self.last_error = f"{type(ex).__name__}: {ex}"

    def status(self, role: str) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": self.kind,
            "role": role,
            "generation": (
                None if self.generation is None else self.generation.generation
            ),
            "latency_ms": None if self.latency is None else round(self.latency * 1000),
            "reachable": self.reachable,
            "behind": self.behind,
            "last_error": self.last_error,
        }


def _gen_number(generation: Optional[MetadataGeneration]) -> int:
    return -1 if generation is None else generation.generation


def _speed(state: BackendState) -> float:
    return float("inf") if state.latency is None else state.latency


def _tree(repo: IMetaDataRepository) -> TGFSMetadata:
    if repo.metadata is None:
        raise MetadataNotInitialized()
    return repo.metadata


def _count_entries(directory: TGFSDirectory) -> int:
    return len(directory.files) + sum(
        1 + _count_entries(child) for child in directory.children
    )


def _file_entries(snapshot: dict) -> Set[Tuple[str, int]]:
    """Path and descriptor id of every file in a serialized tree."""
    entries: Set[Tuple[str, int]] = set()
    pending = [("", snapshot["dir"])]
    while pending:
        path, directory = pending.pop()
        for file in directory["files"]:
            entries.add((f"{path}/{file['name']}", file["messageId"]))
        for child in directory["children"]:
            pending.append((f"{path}/{child['name']}", child))
    return entries


def _holds_route(directory: TGFSDirectory) -> bool:
    return getattr(directory, "route_root", False) or any(
        _holds_route(child) for child in directory.children
    )


def _graft(target: TGFSDirectory, source: TGFSDirectory) -> None:
    """Give ``target`` the content of ``source`` while keeping the objects
    of every folder and file both have: an upload in flight holds on to its
    folder and has to land in the tree that is served. Folders mounted from
    other metadata routes stay."""
    for key, value in vars(source).items():
        if key not in ("name", "parent", "children", "files", "route_root"):
            vars(target)[key] = value

    known_files = {(fr.name, fr.message_id): fr for fr in target.files}
    files = []
    for fr in source.files:
        known = known_files.get((fr.name, fr.message_id))
        if known is None:
            fr.location = target
            known = fr
        else:
            known.mirrors, known.store = fr.mirrors, fr.store
            known.stat, known.stat_stored = fr.stat, fr.stat_stored
            known.stat_epoch = fr.stat_epoch
        files.append(known)
    target.files[:] = files

    known_dirs = {child.name: child for child in target.children}
    children = []
    for child in source.children:
        existing = known_dirs.pop(child.name, None)
        if existing is None:
            child.parent = target
            existing = child
        elif not getattr(existing, "route_root", False):
            _graft(existing, child)
        children.append(existing)
    for child in known_dirs.values():
        if _holds_route(child):
            if not getattr(child, "route_root", False):
                _graft(child, TGFSDirectory(name=child.name, parent=None))
            children.append(child)
    target.children[:] = children


class ReplicatedMetadataRepository(IMetaDataRepository):
    def __init__(
        self,
        name: str,
        backends: List[BackendState],
        flush_interval: float = 5.0,
        health_interval: float = 30.0,
        auto_promote: bool = True,
        call_timeout: float = DEFAULT_CALL_TIMEOUT,
        fingerprint_pushes: bool = False,
        conflict_dir: Optional[str] = None,
    ):
        super().__init__()
        if not backends:
            raise ValueError("a replicated metadata repository needs a backend")
        self.name = name
        self._backends = backends
        self._writer = backends[0]
        self._flush_interval = flush_interval
        self._health_interval = health_interval
        self._auto_promote = auto_promote
        self._call_timeout = call_timeout
        # Skip pushes that did not change this tree (routing pushes every
        # route after every write).
        self._fingerprint_pushes = fingerprint_pushes
        self._fingerprint: Optional[str] = None
        # Where a tree goes that would otherwise be overwritten unseen.
        # Without it such a backend is left alone.
        self._conflict_dir = conflict_dir
        # The generation the tree was loaded at, and whether it was written
        # to since: a backend that turns up later with a newer generation
        # holds changes this process never saw.
        self._loaded_generation: Optional[MetadataGeneration] = None
        self._changed = False
        self._dirty = False
        self._flush_task: Optional["asyncio.Task[None]"] = None
        self._maintenance_task: Optional["asyncio.Task[None]"] = None
        self._lock = asyncio.Lock()
        # Called with the new tree when a promotion replaced it.
        self.on_tree_replaced: Optional[Callable[[TGFSMetadata], None]] = None

    # -- introspection -----------------------------------------------------

    @property
    def writer(self) -> BackendState:
        return self._writer

    @property
    def replicas(self) -> List[BackendState]:
        return [b for b in self._backends if b is not self._writer]

    @property
    def owns_tree(self) -> bool:  # type: ignore[override]
        return self._writer.repo.owns_tree

    def set_snapshot_filter(self, fn: Optional[Callable[[dict], dict]]) -> None:
        self.snapshot_filter = fn
        for backend in self._backends:
            backend.repo.snapshot_filter = fn

    def status(self) -> Dict[str, Any]:
        return {
            "generation": (
                None if self.generation is None else self.generation.generation
            ),
            "writer": self._writer.name,
            "pending": self._dirty,
            "backends": [
                b.status("writer" if b is self._writer else "replica")
                for b in self._backends
            ],
        }

    async def _call(self, state: BackendState, coro: Any) -> Any:
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(coro, self._call_timeout)
        except BaseException as ex:
            if isinstance(ex, Exception):
                state.failed(ex)
            raise
        state.observe(time.monotonic() - started)
        state.reachable = True
        state.last_error = None
        return result

    # -- loading -----------------------------------------------------------

    async def get(self) -> TGFSMetadata:
        await asyncio.gather(*(self._probe(b) for b in self._backends))
        reachable = [b for b in self._backends if b.reachable]
        if not reachable:
            raise TechnicalError(
                f"Metadata of {self.name}: no backend is reachable "
                f"({'; '.join(f'{b.name}: {b.last_error}' for b in self._backends)})"
            )

        if not self._writer.reachable:
            if not self._auto_promote:
                raise TechnicalError(
                    f"Metadata of {self.name}: the writer {self._writer.name} is "
                    f"not reachable ({self._writer.last_error}) and auto_promote "
                    f"is off"
                )
            newest = max(_gen_number(b.generation) for b in reachable)
            candidates = [b for b in reachable if _gen_number(b.generation) == newest]
            old = self._writer
            self._writer = min(candidates, key=_speed)
            logger.warning(
                f"Metadata of {self.name}: writer {old.name} is not reachable "
                f"({old.last_error}); {self._writer.name} takes over"
            )

        if all(b.generation is None for b in reachable):
            metadata = await self._load_unstamped(reachable)
        else:
            metadata = await self._load_newest(reachable)

        newest_generation = max(
            (b.generation for b in reachable if b.generation is not None),
            key=lambda g: g.generation,
            default=None,
        )
        self.generation = self._loaded_generation = newest_generation
        self._changed = False
        for backend in self._backends:
            backend.verified = backend is self._writer or (
                backend.reachable
                and newest_generation is not None
                and _gen_number(backend.generation) == newest_generation.generation
            )
            backend.behind = not backend.verified
        self.metadata = metadata
        self._writer.repo.metadata = metadata
        if self._fingerprint_pushes:
            self._fingerprint = self._fingerprint_of()
        # A backend that is merely unreachable gets no new generation: it
        # may hold a newer one, and restarts must not outrun that. The
        # health check catches it up.
        if newest_generation is None or any(
            b.behind and b.reachable for b in self._backends
        ):
            self._mark_dirty()
        self._start_maintenance()
        logger.info(
            f"Metadata of {self.name}: generation "
            f"{_gen_number(newest_generation)}, writer {self._writer.name}"
            + (
                f", behind: {', '.join(b.name for b in self._backends if b.behind)}"
                if any(b.behind for b in self._backends)
                else ""
            )
        )
        return metadata

    async def _probe(self, state: BackendState) -> None:
        try:
            state.generation = await self._call(state, state.repo.read_generation())
        except Exception as ex:
            logger.warning(
                f"Metadata of {self.name}: backend {state.name} is not reachable: {ex}"
            )

    async def _tree_of(self, state: BackendState) -> TGFSMetadata:
        """The tree of ``state`` as the writer can use it: the writer's own
        tree, or plain directories with every stat read."""
        metadata = await self._call(state, state.repo.get())
        state.repo.metadata = metadata
        if state is self._writer:
            return metadata
        snapshot = await self._call(state, state.repo.export_snapshot())
        return TGFSMetadata.from_dict(snapshot)

    async def _load_newest(self, reachable: List[BackendState]) -> TGFSMetadata:
        newest = max(_gen_number(b.generation) for b in reachable)
        current = [b for b in reachable if _gen_number(b.generation) == newest]
        writer = self._writer

        if writer in current:
            if writer.repo.owns_tree:
                return await self._tree_of(writer)
            # Plain trees can come from any current backend that serves
            # plain directories; the fastest one answers.
            plain = [b for b in current if not b.repo.owns_tree]
            source = min(plain, key=lambda b: (_speed(b), b is not writer))
            if source is writer:
                return await self._tree_of(writer)
            try:
                metadata = await self._tree_of(source)
            except Exception as ex:
                logger.warning(
                    f"Metadata of {self.name}: reading from {source.name} failed "
                    f"({ex}), reading from the writer {writer.name}"
                )
                return await self._tree_of(writer)
            # The writer has to know where its stored copy is before it
            # writes (the pinned message id comes with the probe).
            writer.repo.metadata = metadata
            return metadata

        # The writer is behind: catch it up from the fastest current one.
        source = min(current, key=_speed)
        logger.warning(
            f"Metadata of {self.name}: writer {writer.name} is at generation "
            f"{_gen_number(writer.generation)}, {source.name} at {newest}; "
            f"catching the writer up"
        )
        metadata = await self._tree_of(source)
        snapshot = metadata.to_dict()
        generation = source.generation
        if generation is None:
            raise MetadataNotInitialized()
        # It may hold writes from just before it failed.
        await self._keep_lost_entries(
            writer.name, writer.generation, await self._stored_tree(writer), snapshot
        )
        await self._call(writer, writer.repo.apply_snapshot(snapshot, generation))
        writer.generation = generation
        if writer.repo.owns_tree:
            return await self._tree_of(writer)
        return _tree(writer.repo)

    async def _load_unstamped(self, reachable: List[BackendState]) -> TGFSMetadata:
        """No backend carries a stamp yet: the setup was just turned into a
        replicated one. The writer's tree is taken unless it is empty and
        another backend has one, so adding a fresh writer in front of an
        existing tree does not wipe it."""
        writer = self._writer
        writer_tree = await self._tree_of(writer)
        if _count_entries(writer_tree.dir) > 0:
            return writer_tree
        best: Optional[TGFSMetadata] = None
        best_size = 0
        for state in reachable:
            if state is writer:
                continue
            try:
                tree = await self._tree_of(state)
            except Exception as ex:
                logger.warning(f"Metadata of {self.name}: {state.name}: {ex}")
                continue
            size = _count_entries(tree.dir)
            if size > best_size:
                best, best_size = tree, size
        if best is None:
            return writer_tree
        logger.warning(
            f"Metadata of {self.name}: the writer {writer.name} is empty; "
            f"taking the tree ({best_size} entries) from a replica"
        )
        generation = MetadataGeneration.initial(writer.name)
        await self._call(writer, writer.repo.apply_snapshot(best.to_dict(), generation))
        writer.generation = generation
        self.generation = generation
        if writer.repo.owns_tree:
            return await self._tree_of(writer)
        return _tree(writer.repo)

    async def seed(self, snapshot: dict) -> TGFSMetadata:
        """Replace the whole tree with ``snapshot`` (routing hands an
        existing subtree to a new route this way)."""
        async with self._lock:
            writer = self._writer
            generation = (
                self.generation or MetadataGeneration.initial(writer.name)
            ).next(writer.name)
            await self._call(writer, writer.repo.apply_snapshot(snapshot, generation))
            writer.generation = self.generation = generation
            if writer.repo.owns_tree:
                metadata = await self._tree_of(writer)
            else:
                metadata = _tree(writer.repo)
            self.metadata = metadata
            writer.repo.metadata = metadata
            self._changed = True
            for backend in self.replicas:
                backend.behind = True
            if self._fingerprint_pushes:
                self._fingerprint = self._fingerprint_of()
        self._mark_dirty()
        return metadata

    # -- writing -----------------------------------------------------------

    def _fingerprint_of(self) -> str:
        data = json.dumps(self._serialize(), sort_keys=True, default=str)
        # A change detector, not a security measure.
        return hashlib.sha1(data.encode(), usedforsecurity=False).hexdigest()

    def mark_changed(self) -> None:
        """Make the next ``push`` write even if the tree looks unchanged
        (what the backend stores differs from the tree in memory)."""
        self._fingerprint = None

    async def push(self) -> None:
        if not self.metadata:
            raise MetadataNotInitialized()
        if self._fingerprint_pushes:
            fingerprint = self._fingerprint_of()
            if fingerprint == self._fingerprint:
                return
            self._fingerprint = fingerprint
        self._changed = True
        writer = self._writer
        if writer.repo.metadata is not self.metadata and not writer.repo.owns_tree:
            # ``MetaDataApi.reset`` swaps the whole tree.
            writer.repo.metadata = self.metadata
        try:
            await self._call(writer, writer.repo.push())
        except Exception as ex:
            if not self._can_promote():
                raise
            logger.error(
                f"Metadata of {self.name}: writing to {writer.name} failed: {ex}"
            )
            # The tree in memory already holds the change; the new writer
            # stores it.
            await self._promote()
            return
        self._mark_dirty()

    # -- stats: whatever the writer does ------------------------------------

    @property
    def push_writes_stats(self) -> bool:  # type: ignore[override]
        return self._writer.repo.push_writes_stats

    async def load_stats(self, directory: TGFSDirectory) -> bool:
        return await self._writer.repo.load_stats(directory)

    def stats_loaded(self, directory: TGFSDirectory) -> bool:
        return self._writer.repo.stats_loaded(directory)

    def stats_stored(self, directory: TGFSDirectory) -> bool:
        return self._writer.repo.stats_stored(directory)

    async def save_stats(
        self, directories: Iterable[TGFSDirectory], keep: bool
    ) -> None:
        await self._writer.repo.save_stats(directories, keep)
        self._mark_dirty()

    # -- replication -------------------------------------------------------

    def _mark_dirty(self) -> None:
        self._dirty = True
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.ensure_future(self._flush_loop())

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(self._flush_interval)
            try:
                await self.flush()
            except Exception as ex:
                logger.error(f"Metadata of {self.name}: replication failed: {ex}")
            if not self._dirty:
                return

    async def flush(self) -> None:
        """Stamp the writer's state with the next generation and hand it to
        every replica."""
        async with self._lock:
            if not self._dirty:
                return
            self._dirty = False
            writer = self._writer
            try:
                snapshot = await self._call(writer, writer.repo.export_snapshot())
            except Exception as ex:
                self._dirty = True
                logger.warning(
                    f"Metadata of {self.name}: cannot read the tree of "
                    f"{writer.name} for replication: {ex}"
                )
                if self._can_promote() and not writer.reachable:
                    await self._promote_locked()
                return
            generation = (
                self.generation or MetadataGeneration.initial(writer.name)
            ).next(writer.name)
            try:
                await self._call(writer, writer.repo.write_generation(generation))
            except Exception as ex:
                logger.error(
                    f"Metadata of {self.name}: storing generation "
                    f"{generation.generation} at the writer {writer.name} failed: {ex}"
                )
                if self._can_promote():
                    await self._promote_locked()
                else:
                    self._dirty = True
                return
            writer.generation = self.generation = generation
            await self._replicate(
                snapshot, generation, [b for b in self.replicas if b.verified]
            )
            await self._admit_unverified()

    async def _replicate(
        self,
        snapshot: dict,
        generation: MetadataGeneration,
        targets: List[BackendState],
    ) -> None:
        async def one(state: BackendState) -> None:
            try:
                await self._call(state, state.repo.apply_snapshot(snapshot, generation))
            except Exception as ex:
                logger.warning(
                    f"Metadata of {self.name}: replica {state.name} stays at "
                    f"generation {_gen_number(state.generation)}: {ex}"
                )
                return
            state.generation = generation
            state.behind = False
            if not state.repo.owns_tree:
                # A replica's copy of the tree is only needed while it is
                # written; the next snapshot brings a new one.
                state.repo.metadata = None

        await asyncio.gather(*(one(state) for state in targets))

    async def repair(self) -> None:
        """Hand the current state to the replicas that are behind, without
        a new generation (the writer holds at least what it is stamped
        with)."""
        async with self._lock:
            behind = [b for b in self.replicas if b.behind]
            if not behind or self.generation is None or self._dirty:
                return
            verified = [b for b in behind if b.verified]
            if verified:
                writer = self._writer
                snapshot = await self._call(writer, writer.repo.export_snapshot())
                await self._replicate(snapshot, self.generation, verified)
            await self._admit_unverified()

    # -- backends that may hold changes nobody else has ---------------------

    async def _stored_tree(self, state: BackendState) -> dict:
        """What ``state`` stores right now, stats included."""
        state.repo.metadata = await self._call(state, state.repo.get())
        return await self._call(state, state.repo.export_snapshot())

    async def _admit_unverified(self) -> None:
        """Read the replicas whose content is unknown, take over a newer
        tree or keep what would be lost, then catch them up. The lock is
        held."""

        async def read(state: BackendState) -> Optional[Tuple[BackendState, dict]]:
            try:
                state.generation = await self._call(state, state.repo.read_generation())
                return state, await self._stored_tree(state)
            except Exception as ex:
                logger.warning(
                    f"Metadata of {self.name}: replica {state.name} cannot be "
                    f"read yet: {ex}"
                )
                return None

        found = await asyncio.gather(
            *(read(b) for b in self.replicas if not b.verified)
        )
        admitted: List[BackendState] = []
        for state, stored in (f for f in found if f is not None):
            try:
                if (
                    not self._changed
                    and state.generation is not None
                    and state.generation.newer_than(self._loaded_generation)
                ):
                    await self._adopt(state, state.generation, stored)
                else:
                    await self._keep_lost_entries(
                        state.name, state.generation, stored, self._serialize()
                    )
            except Exception as ex:
                state.last_error = f"{type(ex).__name__}: {ex}"
                logger.error(
                    f"Metadata of {self.name}: {state.name} is left as it is, its "
                    f"tree could be neither taken over nor saved: {ex}"
                )
                continue
            state.verified = True
            admitted.append(state)
        # An adopted tree is stamped and handed out by the next flush.
        if not admitted or self._dirty or self.generation is None:
            return
        writer = self._writer
        snapshot = await self._call(writer, writer.repo.export_snapshot())
        await self._replicate(snapshot, self.generation, admitted)

    async def _adopt(
        self, source: BackendState, generation: MetadataGeneration, snapshot: dict
    ) -> None:
        """Serve the newer tree of ``source`` from now on."""
        writer = self._writer
        logger.warning(
            f"Metadata of {self.name}: {source.name} came back with generation "
            f"{generation.generation}, newer than the loaded "
            f"{_gen_number(self._loaded_generation)}; taking its tree over"
        )
        if self.metadata is None:
            raise MetadataNotInitialized()
        current = self._serialize()
        await self._keep_lost_entries(writer.name, writer.generation, current, snapshot)
        await self._call(writer, writer.repo.apply_snapshot(snapshot, generation))
        metadata = (
            await self._tree_of(writer) if writer.repo.owns_tree else _tree(writer.repo)
        )
        if self._changed or _file_entries(self._serialize()) != _file_entries(current):
            # Written to while the newer tree was being stored: the tree in
            # memory stays. The next round saves the other one.
            self._changed = True
            await self._call(
                writer,
                writer.repo.apply_snapshot(
                    self._serialize(), self.generation or generation
                ),
            )
            writer.repo.metadata = self.metadata
            self._mark_dirty()
            raise TechnicalError("the current tree changed meanwhile")
        _graft(self.metadata.dir, metadata.dir)
        writer.repo.metadata = self.metadata
        writer.generation = self._loaded_generation = generation
        if generation.newer_than(self.generation):
            self.generation = generation
        if self._fingerprint_pushes:
            self._fingerprint = self._fingerprint_of()
        self._mark_dirty()

    async def _keep_lost_entries(
        self,
        name: str,
        generation: Optional[MetadataGeneration],
        old: dict,
        new: dict,
    ) -> None:
        """Save ``old`` when replacing it with ``new`` drops file entries.
        Raises when it cannot be saved, so nothing is overwritten then."""
        lost = len(_file_entries(old) - _file_entries(new))
        if not lost:
            return
        if self._conflict_dir is None:
            raise TechnicalError(
                f"{name} holds {lost} file entries the current tree lacks"
            )
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        label = re.sub(r"[^\w.-]+", "_", f"{self.name}-{name}")
        path = os.path.join(
            self._conflict_dir,
            f"{label}-g{_gen_number(generation)}-{stamp}-{time.time_ns() % 10**6}.json",
        )
        await asyncio.to_thread(self._write_tree, path, old)
        logger.warning(
            f"Metadata of {self.name}: {name} held {lost} file entries that the "
            f"current tree lacks (deleted since, or written during an outage); "
            f"its tree was saved to {path}"
        )

    @staticmethod
    def _write_tree(path: str, snapshot: dict) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "x", encoding="utf-8") as file:
            json.dump(snapshot, file)

    def announce_change(self, fr: TGFSFileRef) -> None:
        self._writer.repo.announce_change(fr)

    async def close(self) -> None:
        for task in (self._maintenance_task, self._flush_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    logger.debug(f"Metadata of {self.name}: background task stopped")
        if self._dirty:
            try:
                await self.flush()
            except Exception as ex:
                logger.error(f"Metadata of {self.name}: final replication failed: {ex}")
        for backend in self._backends:
            await backend.repo.close()

    # -- promotion and health ----------------------------------------------

    def _can_promote(self) -> bool:
        return self._auto_promote and bool(self.replicas)

    async def _promote(self) -> None:
        async with self._lock:
            await self._promote_locked()

    async def _promote_locked(self) -> None:
        if self.metadata is None:
            raise MetadataNotInitialized()
        old = self._writer
        old.reachable = False
        old.behind = True
        # It may hold writes that were never replicated.
        old.verified = False
        # From memory: the failed writer is not asked for anything.
        snapshot = self._serialize()
        candidates = sorted(
            self.replicas,
            key=lambda b: (b.behind, -_gen_number(b.generation), _speed(b)),
        )
        errors: List[str] = []
        for candidate in candidates:
            generation = (
                self.generation or MetadataGeneration.initial(candidate.name)
            ).next(candidate.name)
            try:
                if not candidate.verified:
                    await self._keep_lost_entries(
                        candidate.name,
                        candidate.generation,
                        await self._stored_tree(candidate),
                        snapshot,
                    )
                await self._call(
                    candidate, candidate.repo.apply_snapshot(snapshot, generation)
                )
                if candidate.repo.owns_tree:
                    metadata = await self._call(candidate, candidate.repo.get())
                    candidate.repo.metadata = metadata
                elif not old.repo.owns_tree:
                    # Keep the very same tree objects: nothing in flight
                    # loses its place.
                    metadata = self.metadata
                    candidate.repo.metadata = metadata
                else:
                    metadata = _tree(candidate.repo)
            except Exception as ex:
                errors.append(f"{candidate.name}: {ex}")
                continue
            self._writer = candidate
            candidate.generation = self.generation = generation
            candidate.behind = False
            candidate.verified = True
            logger.warning(
                f"Metadata of {self.name}: {candidate.name} replaces the failed "
                f"writer {old.name} at generation {generation.generation}"
            )
            if metadata is not self.metadata:
                self.metadata = metadata
                if self.on_tree_replaced is not None:
                    self.on_tree_replaced(metadata)
            self._dirty = True
            if self._flush_task is None or self._flush_task.done():
                self._flush_task = asyncio.ensure_future(self._flush_loop())
            return
        raise TechnicalError(
            f"Metadata of {self.name}: the writer {old.name} failed and no "
            f"replica could take over ({'; '.join(errors) or 'no replica'})"
        )

    def _start_maintenance(self) -> None:
        if self._maintenance_task is None or self._maintenance_task.done():
            self._maintenance_task = asyncio.ensure_future(self._maintain())

    async def _maintain(self) -> None:
        while True:
            await asyncio.sleep(self._health_interval)
            try:
                await self._health_check()
                await self.repair()
            except Exception as ex:
                logger.warning(f"Metadata of {self.name}: maintenance failed: {ex}")

    async def _health_check(self) -> None:
        """A writer whose tree writes through cannot report its failures
        through ``push``; it is probed instead."""
        writer = self._writer
        if not (self._can_promote() and writer.repo.owns_tree):
            return
        try:
            await self._call(writer, writer.repo.read_generation())
        except Exception as ex:
            writer.probe_failures += 1
            logger.warning(
                f"Metadata of {self.name}: health probe of the writer "
                f"{writer.name} failed ({writer.probe_failures}): {ex}"
            )
            if writer.probe_failures >= PROBE_FAILURES_BEFORE_PROMOTION:
                writer.probe_failures = 0
                await self._promote()
            return
        writer.probe_failures = 0
