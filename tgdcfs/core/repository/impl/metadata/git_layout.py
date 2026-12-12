"""The directory tree as files in a git repository.

Shared by the ``github_repo`` and ``gitlab_repo`` metadata backends, so a
repo written by one can be read by the other:

- every directory is a folder with an empty ``.gitkeep``,
- every file ref is an empty file ``<name>.<descriptor message id>``,
- a folder's file stats (``listing.stat_in_metadata``) are one
  ``.tgdcfsstats.json`` keyed by descriptor message id,
- ``.tgdcfs-generation.json`` at the root holds the generation stamp
  (metadata replication).

Names are encrypted segment by segment when a path-name key is set.
"""

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from tgdcfs.core.model import FileStat, TGFSDirectory
from tgdcfs.crypto.path_names import (
    PathNameEncryptionError,
    decrypt_path_name,
    encrypt_path_name,
    is_encrypted_path_name,
)

logger = logging.getLogger(__name__)

GITKEEP = ".gitkeep"
STATS_FILE_NAME = ".tgdcfsstats.json"
GENERATION_FILE_NAME = ".tgdcfs-generation.json"

# The git blob sha of an empty file: every ``.gitkeep`` and file ref.
EMPTY_BLOB_SHA = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"

# ``None`` stands for an empty file in a layout.
Layout = Dict[str, Optional[str]]


def blob_sha(content: str) -> str:
    """The git blob sha of ``content``, as the git host will report it."""
    data = content.encode()
    # Git's object id, not a security measure.
    return hashlib.sha1(
        b"blob %d\0" % len(data) + data, usedforsecurity=False
    ).hexdigest()


def content_sha(content: Optional[str]) -> str:
    return EMPTY_BLOB_SHA if content is None else blob_sha(content)


def join_path(*parts: str) -> str:
    return "/".join(part.strip("/") for part in parts if part)


def is_generation_file(path: str) -> bool:
    return path == GENERATION_FILE_NAME


def is_tree_file(path: str) -> bool:
    """Whether a blob belongs to the file tree; anything else at the repo
    root (a README, a licence) is foreign and left alone."""
    segment = path.rpartition("/")[2]
    if segment in (GITKEEP, STATS_FILE_NAME) or is_generation_file(path):
        return True
    _, dot, message_id = segment.rpartition(".")
    return bool(dot) and message_id.isdigit()


def stats_content(entries: Dict[str, dict]) -> str:
    return json.dumps(entries, sort_keys=True, separators=(",", ":"))


def generation_content(generation_dict: Mapping[str, Any]) -> str:
    return json.dumps(generation_dict, sort_keys=True) + "\n"


def stored_name(name_key: Optional[bytes], name: str) -> str:
    return encrypt_path_name(name_key, name) if name_key is not None else name


def decode_name(name_key: Optional[bytes], raw: str) -> Tuple[str, bool]:
    """Map an on-repo path segment to its (plaintext, was_encrypted) form.

    Legacy plaintext segments pass through unchanged; encrypted ones are
    decrypted with the key, or kept as they are without one.
    """
    if not is_encrypted_path_name(raw):
        return raw, False
    if name_key is None:
        return raw, True
    try:
        return decrypt_path_name(name_key, raw), True
    except PathNameEncryptionError as ex:
        logger.warning(f"Failed to decrypt path name {raw!r}: {ex}")
        return raw, True


def snapshot_layout(
    snapshot: dict,
    name_key: Optional[bytes],
    stats_of: Optional[Callable[[dict, str], Optional[str]]] = None,
) -> Layout:
    """Repo path -> content of every file the tree in ``snapshot`` needs.

    ``stats_of(directory_dict, folder_path)`` may supply the stats file
    content of a folder itself (a backend that has not read a folder's
    stored stats yet keeps them as they are); by default the stats are
    taken from the file refs.
    """
    layout: Layout = {}

    def walk(directory: dict, path: str) -> None:
        if path:
            layout[join_path(path, GITKEEP)] = None
        entries: Dict[str, dict] = {}
        for fr in directory.get("files") or []:
            message_id = int(fr["messageId"])
            segment = f"{stored_name(name_key, fr['name'])}.{message_id}"
            layout[join_path(path, segment)] = None
            if fr.get("stat"):
                entries[str(message_id)] = fr["stat"]
        content = stats_of(directory, path) if stats_of is not None else None
        if content is None and entries:
            content = stats_content(entries)
        if content is not None:
            layout[join_path(path, STATS_FILE_NAME)] = content
        for child in directory.get("children") or []:
            walk(child, join_path(path, stored_name(name_key, child["name"])))

    walk(snapshot["dir"], "")
    return layout


@dataclass
class ParsedTree:
    """A tree read back from a repo listing."""

    root: TGFSDirectory
    # Folder -> blob sha of its stats file (not read yet).
    stats: Dict[int, Tuple[TGFSDirectory, str, str]] = field(default_factory=dict)
    # Every blob of the repo: path -> sha.
    blobs: Dict[str, str] = field(default_factory=dict)


def parse_tree(
    entries: Iterable[Tuple[str, str, str]], name_key: Optional[bytes]
) -> ParsedTree:
    """Build plain directories from ``(path, type, sha)`` repo entries
    (``type`` is ``tree`` or ``blob``), in any order."""
    root = TGFSDirectory.root_dir()
    parsed = ParsedTree(root=root)
    dirs: Dict[str, TGFSDirectory] = {"": root}

    def dir_at(path: str) -> TGFSDirectory:
        found = dirs.get(path)
        if found is not None:
            return found
        parent_path, _, segment = path.rpartition("/")
        parent = dir_at(parent_path)
        name, _ = decode_name(name_key, segment)
        existing = parent.find_dirs([name])
        child = existing[0] if existing else parent.create_dir(name)
        dirs[path] = child
        return child

    for path, kind, sha in entries:
        if kind == "tree":
            dir_at(path)
            continue
        if kind != "blob":
            continue
        parsed.blobs[path] = sha
        parent_path, _, segment = path.rpartition("/")
        if segment == GITKEEP:
            dir_at(parent_path)
            continue
        if is_generation_file(path):
            continue
        if segment == STATS_FILE_NAME:
            directory = dir_at(parent_path)
            parsed.stats[id(directory)] = (directory, path, sha)
            continue
        try:
            raw_name, message_id = segment.rsplit(".", 1)
            name, _ = decode_name(name_key, raw_name)
            dir_at(parent_path).attach_file_ref(name, int(message_id))
        except ValueError:
            logger.warning(
                f"Invalid name format for {segment}, expected a format like "
                f"'name.message_id'"
            )
    return parsed


def apply_stats(directory: TGFSDirectory, entries: dict) -> None:
    """Put stored stats on the refs of ``directory`` that have none yet."""
    for fr in directory.find_files():
        entry = entries.get(str(fr.message_id))
        if entry is None:
            continue
        fr.stat_stored = True
        # A ref that changed since the load has a stored entry from before
        # the change; it stays empty and is read again.
        if fr.stat is None and fr.stat_epoch == 0:
            fr.stat = FileStat.from_dict(entry)


def diff_layout(
    current: Dict[str, str], wanted: Layout
) -> Tuple[List[Tuple[str, Optional[str]]], List[Tuple[str, Optional[str]]], List[str]]:
    """What turns the repo (``current``: path -> sha) into ``wanted``:
    files to create, files to update and files to delete. Foreign files at
    the repo root are kept."""
    create: List[Tuple[str, Optional[str]]] = []
    update: List[Tuple[str, Optional[str]]] = []
    for path, content in wanted.items():
        sha = current.get(path)
        if sha is None:
            create.append((path, content))
        elif sha != content_sha(content):
            update.append((path, content))
    delete = [
        path
        for path in current
        if path not in wanted and ("/" in path or is_tree_file(path))
    ]
    return create, update, delete
