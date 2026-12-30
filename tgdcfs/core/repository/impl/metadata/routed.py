"""Subtrees of one file system held by different metadata backends.

Every route (``metadata.routes``) is a replicated repository of its own;
``/`` is always one of them. The tree of each route is mounted at its
path into the tree of the closest enclosing route, like a mount table,
and left out of what that route writes (``snapshot_filter``). The
directory objects carry their route with them: a file created in a
mounted folder goes to that folder's backends without the router taking
part.

Folders that are, or hold, a route root cannot be moved or deleted:
the routes come from the configuration. A folder moved from one route
into another is copied ref by ref (no file data moves) and removed from
the source.

See ``docs/design/metadata-redundancy.md``.
"""

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Iterator, List, Optional

from tgdcfs.core.model import TGFSDirectory, TGFSFileRef, TGFSMetadata
from tgdcfs.core.repository.impl.metadata.replicated import (
    ReplicatedMetadataRepository,
)
from tgdcfs.core.repository.interface import IMetaDataRepository
from tgdcfs.errors import MetadataNotInitialized, MetadataRouteProtected

logger = logging.getLogger(__name__)


@dataclass(eq=False)
class Route:
    segments: List[str]
    repo: ReplicatedMetadataRepository
    parent: Optional["Route"] = None
    children: List["Route"] = field(default_factory=list)
    # The route's root folder as it hangs in the enclosing route's tree.
    mounted: Optional[TGFSDirectory] = None

    @property
    def path(self) -> str:
        return "/" + "/".join(self.segments)


def make_filter(excluded: List[List[str]]) -> Callable[[dict], dict]:
    """A snapshot filter dropping the folders at ``excluded`` (paths
    relative to the route root)."""

    def prune(data: dict) -> dict:
        for path in excluded:
            node = data["dir"]
            for segment in path[:-1]:
                node = next(
                    (c for c in node.get("children") or [] if c["name"] == segment),
                    None,
                )
                if node is None:
                    break
            if node is not None:
                node["children"] = [
                    c for c in node.get("children") or [] if c["name"] != path[-1]
                ]
        return data

    return prune


def _iter_dirs(directory: TGFSDirectory) -> Iterator[TGFSDirectory]:
    yield directory
    for child in directory.find_dirs():
        yield from _iter_dirs(child)


def _count_entries(directory: TGFSDirectory) -> int:
    return sum(len(d.files) + len(d.children) for d in _iter_dirs(directory))


class RoutedMetadataRepository(IMetaDataRepository):
    def __init__(self, routes: List[Route]):
        super().__init__()
        routes = sorted(routes, key=lambda r: len(r.segments))
        if not routes or routes[0].segments:
            raise ValueError("metadata routes need a route for '/'")
        self._routes = routes
        self._root = routes[0]
        for route in routes[1:]:
            parent = max(
                (
                    other
                    for other in routes
                    if other is not route
                    and len(other.segments) < len(route.segments)
                    and route.segments[: len(other.segments)] == other.segments
                ),
                key=lambda r: len(r.segments),
            )
            route.parent = parent
            parent.children.append(route)
        for route in routes:
            if route.children:
                route.repo.set_snapshot_filter(
                    make_filter(
                        [c.segments[len(route.segments) :] for c in route.children]
                    )
                )
            route.repo.on_tree_replaced = self._replaced_callback(route)
        # id(mounted route root) -> route
        self._mounts: Dict[int, Route] = {}

    @property
    def routes(self) -> List[Route]:
        return list(self._routes)

    # -- loading -----------------------------------------------------------

    async def get(self) -> TGFSMetadata:
        for route in self._routes:
            await route.repo.init()
        for route in self._routes[1:]:
            await self._mount(route)
        if self._root.repo.metadata is None:
            raise MetadataNotInitialized()
        return self._root.repo.metadata

    async def _mount(self, route: Route) -> None:
        parent = route.parent
        if (
            parent is None
            or parent.repo.metadata is None
            or route.repo.metadata is None
        ):
            raise MetadataNotInitialized()
        relative = route.segments[len(parent.segments) :]
        holder = parent.repo.metadata.dir
        created = False
        for segment in relative[:-1]:
            found = holder.find_dirs([segment])
            if found:
                holder = found[0]
            else:
                holder = await holder.create_dir_async(segment)
                created = True
        name = relative[-1]

        mounted = route.repo.metadata.dir
        existing = [c for c in holder.children if c.name == name]
        if existing:
            old = existing[0]
            if _count_entries(mounted) == 0 and _count_entries(old) > 0:
                # A route added for a folder that existed: the folder
                # moves into the route's backends.
                for directory in _iter_dirs(old):
                    await parent.repo.load_stats(directory)
                snapshot = {"type": "TGFSMetadata", "dir": old.to_dict()}
                metadata = await route.repo.seed(snapshot)
                mounted = metadata.dir
                logger.warning(
                    f"Metadata route {route.path}: took over the existing folder "
                    f"({_count_entries(old)} entries) from route {parent.path}"
                )
                holder.children.remove(old)
                if parent.repo.owns_tree:
                    # Gone from the parent's repo too; nothing else holds
                    # these refs there.
                    holder.children.append(old)
                    await old.delete_async()
                created = True
            else:
                if _count_entries(old) > 0:
                    logger.warning(
                        f"Metadata route {route.path}: route {parent.path} also "
                        f"holds a folder there; the route's own tree is used"
                    )
                holder.children.remove(old)

        self._attach(route, mounted, holder, name)
        if created:
            parent.repo.mark_changed()
            await parent.repo.push()

    def _attach(
        self, route: Route, mounted: TGFSDirectory, holder: TGFSDirectory, name: str
    ) -> None:
        mounted.name = name
        mounted.parent = holder
        setattr(mounted, "route_root", True)
        holder.children.append(mounted)
        if route.mounted is not None:
            self._mounts.pop(id(route.mounted), None)
        route.mounted = mounted
        self._mounts[id(mounted)] = route

    def _replaced_callback(self, route: Route) -> Callable[[TGFSMetadata], None]:
        def replaced(metadata: TGFSMetadata) -> None:
            """A promotion gave ``route`` a new tree: hang it where the old
            one was, and the child routes into it."""
            if route is self._root:
                self.metadata = metadata
            else:
                old = route.mounted
                if old is not None and old.parent is not None:
                    holder = old.parent
                    holder.children[:] = [c for c in holder.children if c is not old]
                    self._attach(route, metadata.dir, holder, old.name)
            for child in route.children:
                self._remount(child, metadata.dir, route)

        return replaced

    def _remount(self, child: Route, parent_root: TGFSDirectory, parent: Route) -> None:
        mounted = child.mounted
        if mounted is None:
            return
        holder = parent_root
        for segment in child.segments[len(parent.segments) : -1]:
            found = holder.find_dirs([segment])
            holder = found[0] if found else holder.create_dir(segment)
        holder.children[:] = [c for c in holder.children if c.name != mounted.name]
        self._attach(child, mounted, holder, mounted.name)

    # -- which route a folder belongs to ------------------------------------

    def route_of(self, directory: TGFSDirectory) -> Route:
        node: Optional[TGFSDirectory] = directory
        while node is not None:
            route = self._mounts.get(id(node))
            if route is not None:
                return route
            node = node.parent
        return self._root

    def _mount_points_in(self, directory: TGFSDirectory) -> List[Route]:
        return [
            route
            for route in self._routes[1:]
            if route.mounted is not None and directory.is_ancestor_of(route.mounted)
        ]

    # -- the IMetaDataRepository surface ------------------------------------

    def root(self) -> TGFSDirectory:
        return self._root.repo.root()

    async def push(self) -> None:
        errors: List[Exception] = []
        for route in self._routes:
            try:
                await route.repo.push()
            except Exception as ex:
                logger.error(f"Metadata route {route.path}: write failed: {ex}")
                errors.append(ex)
        if errors:
            raise errors[0]

    @property
    def push_writes_stats(self) -> bool:  # type: ignore[override]
        return all(route.repo.push_writes_stats for route in self._routes)

    async def load_stats(self, directory: TGFSDirectory) -> bool:
        return await self.route_of(directory).repo.load_stats(directory)

    def stats_loaded(self, directory: TGFSDirectory) -> bool:
        return self.route_of(directory).repo.stats_loaded(directory)

    def stats_stored(self, directory: TGFSDirectory) -> bool:
        return self.route_of(directory).repo.stats_stored(directory)

    async def save_stats(
        self, directories: Iterable[TGFSDirectory], keep: bool
    ) -> None:
        by_route: Dict[int, List[TGFSDirectory]] = {}
        for directory in directories:
            by_route.setdefault(id(self.route_of(directory)), []).append(directory)
        for route in self._routes:
            if id(route) in by_route:
                await route.repo.save_stats(by_route[id(route)], keep)

    def announce_change(self, fr: TGFSFileRef) -> None:
        self.route_of(fr.location).repo.announce_change(fr)

    async def close(self) -> None:
        for route in self._routes:
            await route.repo.close()

    def status(self) -> Optional[dict]:
        return {
            "routes": [
                {"path": route.path, **route.repo.status()} for route in self._routes
            ]
        }

    def check_removable(self, directory: TGFSDirectory) -> None:
        if self._mount_points_in(directory):
            raise MetadataRouteProtected(directory.absolute_path or "/")

    async def move_dir(
        self,
        directory: TGFSDirectory,
        to_parent: TGFSDirectory,
        name: Optional[str] = None,
    ) -> TGFSDirectory:
        self.check_removable(directory)
        source = self.route_of(directory)
        target = self.route_of(to_parent)
        if source is target:
            await directory.move_to_async(to_parent, name)
            return directory
        # Across routes: the refs move, the file data stays where it is.
        for folder in _iter_dirs(directory):
            await source.repo.load_stats(folder)
        copy = await self._copy_tree(directory, to_parent, name or directory.name)
        await directory.delete_async()
        logger.info(
            f"Moved {directory.name} from metadata route {source.path} "
            f"to {target.path}"
        )
        return copy

    async def _copy_tree(
        self, source: TGFSDirectory, to_parent: TGFSDirectory, name: str
    ) -> TGFSDirectory:
        copy = await to_parent.create_dir_async(name)
        for fr in list(source.files):
            moved = await copy.create_file_ref_async(fr.name, fr.message_id)
            moved.mirrors = dict(fr.mirrors)
            moved.store = fr.store
            moved.stat = fr.stat
            moved.stat_epoch = fr.stat_epoch
        for child in list(source.children):
            await self._copy_tree(child, copy, child.name)
        return copy
