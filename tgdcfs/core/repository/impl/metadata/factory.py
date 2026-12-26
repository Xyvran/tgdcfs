"""Build the metadata repository of a file system from its config."""

from typing import Optional

from tgdcfs.backends.base import IStore
from tgdcfs.config import (
    MetadataBackendConfig,
    MetadataConfig,
    MetadataType,
    expand_path,
)
from tgdcfs.core.mirror import MirrorGroup
from tgdcfs.core.repository.interface import IFileContentRepository, IMetaDataRepository
from tgdcfs.net.proxy import ProxiesConfig


def build_backend(
    backend: MetadataBackendConfig,
    *,
    filesystem: str,
    store: IStore,
    fc_repo: IFileContentRepository,
    mirror_group: Optional[MirrorGroup],
    name_key: Optional[bytes],
    proxies: ProxiesConfig,
) -> IMetaDataRepository:
    if backend.type == MetadataType.PINNED_MESSAGE:
        from tgdcfs.core.repository.impl.metadata.pinned_message import (
            PinnedMessageMetadataRepository,
        )

        return PinnedMessageMetadataRepository(
            store, fc_repo, mirror_group=mirror_group
        )
    if backend.type == MetadataType.GITHUB_REPO:
        if backend.github_repo is None:
            raise ValueError(
                f"configuration filesystems -> {filesystem} -> metadata "
                f"-> github_repo is required."
            )
        from tgdcfs.core.repository.impl.metadata.github_repo import (
            GithubRepoMetadataRepository,
        )

        return GithubRepoMetadataRepository(
            backend.github_repo, name_key=name_key, proxy=proxies.github
        )
    if backend.gitlab_repo is None:
        raise ValueError(
            f"configuration filesystems -> {filesystem} -> metadata "
            f"-> gitlab_repo is required."
        )
    from tgdcfs.core.repository.impl.metadata.gitlab_repo import (
        GitlabRepoMetadataRepository,
    )

    return GitlabRepoMetadataRepository(
        backend.gitlab_repo, name_key=name_key, proxy=proxies.gitlab
    )


def build_metadata_repository(
    config: MetadataConfig,
    *,
    filesystem: str,
    store: IStore,
    fc_repo: IFileContentRepository,
    mirror_group: Optional[MirrorGroup],
    name_key: Optional[bytes],
    proxies: ProxiesConfig,
) -> IMetaDataRepository:
    """A single backend as before, a replicated group, or one replicated
    group per route."""

    def make(name: str) -> IMetaDataRepository:
        return build_backend(
            config.backends[name],
            filesystem=filesystem,
            store=store,
            fc_repo=fc_repo,
            mirror_group=mirror_group,
            name_key=name_key,
            proxies=proxies,
        )

    if not config.replicated:
        return make(config.routes[0].backends[0])

    from tgdcfs.core.repository.impl.metadata.replicated import (
        BackendState,
        ReplicatedMetadataRepository,
    )
    from tgdcfs.core.repository.impl.metadata.routed import (
        Route,
        RoutedMetadataRepository,
    )

    routed = len(config.routes) > 1

    def group(path: str, names: list) -> ReplicatedMetadataRepository:
        label = filesystem if path == "/" else f"{filesystem}:{path}"
        return ReplicatedMetadataRepository(
            label,
            [
                BackendState(name=n, repo=make(n), kind=config.backends[n].type.value)
                for n in names
            ],
            flush_interval=config.flush_interval_seconds,
            health_interval=config.health_interval_seconds,
            auto_promote=config.auto_promote,
            fingerprint_pushes=routed,
            conflict_dir=expand_path("metadata-conflicts"),
        )

    if not routed:
        return group("/", config.routes[0].backends)
    return RoutedMetadataRepository(
        [
            Route(segments=route.segments, repo=group(route.path, route.backends))
            for route in config.routes
        ]
    )
