# Per-folder file holding the size and dates of the folder's files
# (``listing.stat_in_metadata``), keyed by descriptor message id.
STATS_FILE_NAME = ".tgdcfsstats.json"

# Every commit that only writes stats files starts with this. The folder
# dates come from the git history and must not move when one is written.
STATS_COMMIT_PREFIX = "Update file stats"

# Commits that tell other instances about files overwritten in place
# (``metadata.announce_changes``). Overwriting a file never moved the
# date of its folder, so these are skipped as well.
ANNOUNCE_COMMIT_PREFIX = "Announce new content"


def is_stats_file(path: str) -> bool:
    return path.rpartition("/")[2] == STATS_FILE_NAME


def is_stats_commit(message: object) -> bool:
    """Whether a commit leaves the folder dates alone."""
    return isinstance(message, str) and message.startswith(
        (STATS_COMMIT_PREFIX, ANNOUNCE_COMMIT_PREFIX)
    )
