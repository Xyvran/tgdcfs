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
replicated yet are lost; at most ``flush_interval`` worth.

See ``docs/design/metadata-redundancy.md``.
"""

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional

from tgdcfs.core.model import MetadataGeneration, TGFSDirectory, TGFSMetadata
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
        self.generation = newest_generation
        for backend in self._backends:
            backend.behind = backend is not self._writer and (
                not backend.reachable
                or _gen_number(backend.generation) != _gen_number(newest_generation)
            )
        self.metadata = metadata
        self._writer.repo.metadata = metadata
        if self._fingerprint_pushes:
            self._fingerprint = self._fingerprint_of()
        if newest_generation is None or any(b.behind for b in self._backends):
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
            await self._replicate(snapshot, generation, self.replicas)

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
            writer = self._writer
            snapshot = await self._call(writer, writer.repo.export_snapshot())
            await self._replicate(snapshot, self.generation, behind)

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
