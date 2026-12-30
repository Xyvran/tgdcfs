# Design: Several instances on one file system

Status: phase 1 implemented (`tgdcfs/core/watch.py`,
`tgdcfs/core/repository/impl/metadata/github_repo/tree_sync.py`).
Phases 2 to 4 are planned.

## Goal

Several tgdcfs instances serve the same file system from different places.
Every instance can read and write, sees what the others changed without a
restart, and keeps working when the others are gone.

## Decisions

| Question | Decision |
|---|---|
| How do instances find out about each other's changes? | Through the metadata repo every one of them reaches anyway. They never talk to each other, so no VPN, no open ports and no election is needed. |
| Who orders concurrent changes? | The git host: a commit that is not on top of the branch head is refused. The loser reads the new state, applies its change to it and commits again. |
| What if the repo is not reachable? | Changes go to a git mirror as single, uniquely numbered entries that every instance reads; only without any git host are they kept locally. The mirror never becomes the main repo by itself. |
| Can a pinned message serve as meeting point? | No. It is one document that is replaced as a whole, so two writers overwrite each other unnoticed. It stays a backup. |
| How soon is a change visible? | At the next look, every 10 seconds by default. |

A cluster with an elected coordinator was considered and rejected: the
instances would have to reach each other, and a single one left over could
only read.

## Phases

1. **Follow changes** (done): apply other instances' commits to the running
   tree, announce overwritten files, call a webhook.
2. **Write from every instance:** retry and merge on conflict; an overwrite
   writes a new descriptor instead of editing the old one, so two
   overwrites cannot lose each other; messages are deleted with a delay,
   because another instance may still read them; `gitlab_repo` commits
   single changes instead of the whole tree; replicas accept only newer
   states from several writers.
3. **Work through an outage** over the git mirror, locally as a last resort.
4. **Status and configuration** in the web UI and the config generator.

**Until phase 2 only one instance may write.**

## Phase 1

### Noticing a change

`GET /git/ref/heads/<branch>` with `If-None-Match`. An unchanged head is
answered with 304, which GitHub does not count against the rate limit.
When the head moved, the whole repo tree is read with one request and
compared with the state the tree in memory was built from. Comparing two
full listings instead of asking for the commits in between has no size
limit (`compare` stops at 300 files) and survives a rewritten branch.

The difference is taken between two repo states, never between the repo
and the tree in memory. A file this instance is adding right now is in
neither and stays untouched. Reading and applying happen under the lock
that every commit of this instance takes.

Folder objects of unchanged folders are kept, new folders get the date of
the head commit, and the folders above a changed file move their
modification date the way the git history will report it after a restart.

### Overwritten files

A file ref is `<name>.<descriptor message id>`, and overwriting a file
edits that message in place, so the repo does not change. A WebDAV PUT of a
new file even creates an empty file first and overwrites it. Followers
would keep the empty descriptor they cached.

With `announce_changes` the writing instance gives the ref of an edited
descriptor a new, random content. Only the name of a ref was ever read, so
older versions and tgfs are not affected. Announcements are collected (3
seconds without a further edit, 30 at most) and share a commit. Those
commits do not count for the folder dates, as overwriting never did. Only
refs that exist at the branch head are touched, so a deleted file does not
come back.

A follower drops the cached descriptor message and the stored size and
dates of a file whose ref changed.

### Why a replicated tree cannot be watched

A replicated group writes on its own: it catches up replicas and promotes
one when the writer fails. A follower doing that would overwrite replicas
with its own state. The configuration is refused until phase 2.

### Webhook

Changes are merged until none came in for `quiet_seconds`, at most six
times as long. A call that is not answered with 2xx is repeated with
growing pauses, together with what came in meanwhile. Nothing is persisted;
the call after a start says `full` instead.

## Known limits

- An instance that is killed before it announced an overwrite (up to 30
  seconds) leaves followers with the old content until they restart or the
  file changes again.
- Repos too large for one tree response (GitHub truncates at 100,000
  entries or 7 MB) cannot be followed.
- Only `github_repo` can be followed so far.
