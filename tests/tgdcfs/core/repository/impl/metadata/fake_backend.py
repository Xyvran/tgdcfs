"""An in-memory metadata backend for the replication and routing tests."""

import asyncio
import copy
from typing import Optional

from tgdcfs.core.model import MetadataGeneration, TGFSDirectory, TGFSMetadata
from tgdcfs.core.repository.interface import IMetaDataRepository


def empty_tree() -> dict:
    return TGFSMetadata(dir=TGFSDirectory.root_dir()).to_dict()


def tree_with(*names: str) -> dict:
    root = TGFSDirectory.root_dir()
    for i, name in enumerate(names):
        root.create_file_ref(name, 100 + i)
    return TGFSMetadata(dir=root).to_dict()


def file_names(data: dict) -> list:
    return sorted(f["name"] for f in data["dir"]["files"])


class FakeBackend(IMetaDataRepository):
    """Stores a serialized tree and a stamp; can be made slow or broken."""

    def __init__(
        self,
        stored: Optional[dict] = None,
        generation: Optional[MetadataGeneration] = None,
        delay: float = 0.0,
    ):
        super().__init__()
        self.stored = copy.deepcopy(stored) if stored is not None else empty_tree()
        self.stored_generation = generation
        self.delay = delay
        self.fail = False
        self.gets = 0
        self.pushes = 0
        self.stamps = 0
        self.applied = 0

    async def _io(self) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise ConnectionError("backend down")

    async def get(self) -> TGFSMetadata:
        await self._io()
        self.gets += 1
        return TGFSMetadata.from_dict(copy.deepcopy(self.stored))

    async def push(self) -> None:
        await self._io()
        self.pushes += 1
        self.stored = copy.deepcopy(self._serialize())
        self.stored_generation = self.generation

    async def read_generation(self) -> Optional[MetadataGeneration]:
        await self._io()
        self.generation = self.stored_generation
        return self.generation

    async def write_generation(self, generation: MetadataGeneration) -> None:
        await self._io()
        self.stamps += 1
        self.stored_generation = self.generation = generation

    async def apply_snapshot(
        self, snapshot: dict, generation: MetadataGeneration
    ) -> None:
        await self._io()
        self.applied += 1
        self.metadata = TGFSMetadata.from_dict(copy.deepcopy(snapshot))
        self.stored = copy.deepcopy(snapshot)
        self.stored_generation = self.generation = generation


class FakeOwningBackend(FakeBackend):
    """Like ``github_repo``: its tree objects belong to it, ``push`` writes
    nothing (the objects did), and a snapshot is only stored."""

    owns_tree = True

    async def push(self) -> None:
        await self._io()
        self.pushes += 1
        if self.metadata is not None:
            self.stored = copy.deepcopy(self._serialize())

    async def apply_snapshot(
        self, snapshot: dict, generation: MetadataGeneration
    ) -> None:
        await self._io()
        self.applied += 1
        self.stored = copy.deepcopy(snapshot)
        self.stored_generation = self.generation = generation


def stamp_of(backend: FakeBackend) -> MetadataGeneration:
    assert backend.stored_generation is not None
    return backend.stored_generation
