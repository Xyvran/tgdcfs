from dataclasses import dataclass, field
from typing import List


@dataclass
class TreeChanges:
    """What a metadata backend found changed in its repo since the last
    look (``metadata.watch``). Paths are plaintext, absolute inside the
    file system and use ``/`` for the root."""

    # Identifies the state the tree is at now (the commit sha).
    revision: str = ""
    added: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    # Files whose content or dates changed under the same path.
    modified: List[str] = field(default_factory=list)
    # Folders whose listing looks different now, parents first. Every one
    # of them exists: a removed folder is represented by its parent.
    folders: List[str] = field(default_factory=list)
    # Descriptor messages edited by another instance; whatever is cached
    # of them is out of date.
    stale_descriptors: List[int] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.added or self.removed or self.modified or self.folders)
