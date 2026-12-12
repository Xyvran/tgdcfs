# Repo-root file holding the ``MetadataGeneration`` stamp of the tree in
# the repo, written when the repo takes part in metadata replication.
# Never a file ref: those are always named ``<name>.<message id>``.
GENERATION_FILE_NAME = ".tgdcfs-generation.json"

# Commit messages of the replication writes.
GENERATION_COMMIT_PREFIX = "Update metadata generation"
SNAPSHOT_COMMIT_PREFIX = "Apply metadata snapshot"

# The git blob sha of an empty file: every ``.gitkeep`` and file ref.
EMPTY_BLOB_SHA = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


def is_generation_file(path: str) -> bool:
    return path == GENERATION_FILE_NAME
