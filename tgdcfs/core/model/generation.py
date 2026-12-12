import time
from dataclasses import dataclass
from typing import Any, Optional, TypedDict


class MetadataGenerationSerialized(TypedDict):
    generation: int
    writtenAt: int
    writer: str


@dataclass(frozen=True)
class MetadataGeneration:
    """Version stamp of a metadata state, shared by every metadata backend.

    With several metadata backends behind one file system, one of them is
    the writer and the others are replicas that receive snapshots. The
    stamp is what tells them apart when they disagree: the state with the
    higher ``generation`` is the newer one, whichever backend holds it.
    ``written_at`` (milliseconds since the epoch, UTC) and ``writer`` (the
    name of the backend that was the writer) are for operators and logs;
    they never decide anything.
    """

    generation: int
    written_at: int
    writer: str

    @staticmethod
    def initial(writer: str) -> "MetadataGeneration":
        return MetadataGeneration(
            generation=0, written_at=int(time.time() * 1000), writer=writer
        )

    def next(self, writer: str) -> "MetadataGeneration":
        """The stamp of the state that follows this one."""
        return MetadataGeneration(
            generation=self.generation + 1,
            written_at=int(time.time() * 1000),
            writer=writer,
        )

    def newer_than(self, other: Optional["MetadataGeneration"]) -> bool:
        return other is None or self.generation > other.generation

    def to_dict(self) -> MetadataGenerationSerialized:
        return MetadataGenerationSerialized(
            generation=self.generation,
            writtenAt=self.written_at,
            writer=self.writer,
        )

    @staticmethod
    def from_dict(data: Any) -> Optional["MetadataGeneration"]:
        """The stamp in ``data``, or ``None`` when there is none or it is
        unreadable. A backend written before stamps existed has none and
        counts as older than any stamped one."""
        if not isinstance(data, dict):
            return None
        try:
            generation = int(data["generation"])
            written_at = int(data.get("writtenAt", 0) or 0)
            writer = str(data.get("writer", "") or "")
        except (KeyError, TypeError, ValueError):
            return None
        if generation < 0:
            return None
        return MetadataGeneration(
            generation=generation, written_at=written_at, writer=writer
        )
