from unittest.mock import Mock

from tgdcfs.config import MetadataConfig
from tgdcfs.core.repository.impl.metadata.factory import build_metadata_repository
from tgdcfs.core.repository.impl.metadata.gitlab_repo import (
    GitlabRepoMetadataRepository,
)
from tgdcfs.core.repository.impl.metadata.pinned_message import (
    PinnedMessageMetadataRepository,
)
from tgdcfs.core.repository.impl.metadata.replicated import (
    ReplicatedMetadataRepository,
)
from tgdcfs.core.repository.impl.metadata.routed import RoutedMetadataRepository
from tgdcfs.net.proxy import ProxiesConfig

GL = {"project": "me/meta", "branch": "main", "access_token": "t"}


def build(data: dict):
    return build_metadata_repository(
        MetadataConfig.from_dict(data),
        filesystem="fs",
        store=Mock(),
        fc_repo=Mock(),
        mirror_group=None,
        name_key=None,
        proxies=ProxiesConfig(),
    )


def test_a_single_backend_stays_unwrapped():
    assert isinstance(build({}), PinnedMessageMetadataRepository)
    assert isinstance(
        build({"type": "gitlab_repo", "gitlab_repo": GL}),
        GitlabRepoMetadataRepository,
    )


def test_several_backends_are_replicated():
    repo = build(
        {
            "backends": {
                "gl": {"type": "gitlab_repo", "gitlab_repo": GL},
                "pin": {"type": "pinned_message"},
            },
            "redundancy": "mirror",
        }
    )

    assert isinstance(repo, ReplicatedMetadataRepository)
    assert repo.writer.name == "gl"
    assert [b.name for b in repo.replicas] == ["pin"]
    assert repo.writer.kind == "gitlab_repo"


def test_routes_are_routed():
    repo = build(
        {
            "backends": {
                "gl": {"type": "gitlab_repo", "gitlab_repo": GL},
                "pin": {"type": "pinned_message"},
            },
            "routes": {"/": ["pin"], "/Privat": ["gl"]},
        }
    )

    assert isinstance(repo, RoutedMetadataRepository)
    assert [r.path for r in repo.routes] == ["/", "/Privat"]
