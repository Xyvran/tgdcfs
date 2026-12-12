# The generation stamp of a repo that takes part in metadata replication.
# The layout itself is shared with gitlab_repo, see ``git_layout``.
from tgdcfs.core.repository.impl.metadata.git_layout import (
    EMPTY_BLOB_SHA,
    GENERATION_FILE_NAME,
    is_generation_file,
)

# Commit messages of the replication writes.
GENERATION_COMMIT_PREFIX = "Update metadata generation"
SNAPSHOT_COMMIT_PREFIX = "Apply metadata snapshot"

__all__ = [
    "EMPTY_BLOB_SHA",
    "GENERATION_FILE_NAME",
    "GENERATION_COMMIT_PREFIX",
    "SNAPSHOT_COMMIT_PREFIX",
    "is_generation_file",
]
