# Design: Metadata Redundancy (replicated metadata backends)

Status: implemented (steps 1–4). See the code for the authoritative
behavior (`tgdcfs/core/model/generation.py`,
`tgdcfs/core/repository/impl/metadata/`: `replicated.py`, `routed.py`,
`gitlab_repo.py`, `git_layout.py`, `factory.py`).

## Goal

The file *content* of a file system is already redundant (see
`channel-redundancy.md`): a primary store plus mirror stores. The
*directory tree* is not. Each file system has exactly one metadata
backend (`pinned_message` or `github_repo`), and losing it (a revoked
token, a deleted repo, a GitHub outage, a lost pinned message) makes the
whole tree unreadable even though every byte of content is still there.

This design lets a file system use several metadata backends at once:

- **Redundancy:** two (`mirror`) or three (`triple`) backends hold the
  tree; any one of them is enough to serve the file system.
- **Speed:** the tree is loaded from the fastest backend that holds the
  newest state.
- **Per-directory placement:** subtrees can live on different backend
  groups (e.g. `/Privat` triple-replicated, the rest mirrored).
- **A third backend type:** `gitlab_repo`, for gitlab.com and
  self-hosted GitLab instances.

## Decisions

| Question | Decision |
|---|---|
| Per-directory meaning | Subtrees are routed to different backend groups by path prefix (longest prefix wins). |
| Write acknowledgement | The writer alone acknowledges a write; replicas follow in the background. The generation counter makes a lagging replica detectable. |
| Writer outage | Automatic promotion of the replica with the newest generation. |
| GitLab | gitlab.com and self-hosted instances (configurable `url`). |

## Why not "fastest backend wins" on its own

File parts never change once written, so for content the fastest mirror
is always right. Metadata changes all the time. A fast but stale replica
would serve deleted files and miss new ones. Every read therefore first
establishes *which* state is the newest, and only then picks the fastest
backend among those that hold it.

## The generation stamp

```json
{"generation": 42, "writtenAt": 1797090000000, "writer": "gh"}
```

- `generation` is a counter that only ever goes up. The higher one is
  the newer state, whichever backend holds it.
- `writtenAt` (ms, UTC) and `writer` (backend name) are informational.
- `pinned_message` keeps the stamp inside the metadata blob (key
  `generation`, ignored by older readers).
- `github_repo` and `gitlab_repo` keep it in
  `.tgdcfs-generation.json` at the repo root. The tree loader skips it.
- A backend without a stamp (written before this feature) counts as
  older than any stamped one.

## One writer, replicas, snapshots

A replicated file system has exactly one **writer**. All operations go
to it as they do today: `pinned_message` rewrites its blob,
`github_repo` commits per operation. The other backends are
**replicas**. They receive whole **snapshots** of the writer's tree:

- `export_snapshot()` returns the tree as `TGFSMetadata.to_dict()`,
  stats included (`github_repo` reads its lazily loaded stats files
  first).
- `apply_snapshot(snapshot, generation)` replaces a replica's state:
  - `pinned_message` edits its pinned blob in place.
  - `github_repo` turns the repo tree into the snapshot's layout in
    **one commit**. Unchanged paths keep their blob, so the git history
    (and with it every folder date) only moves where the tree changed.
    Foreign files at the repo root (README, licence) are kept.

### Order of a replication flush

1. The writer's generation is bumped and written to the writer first
   (`write_generation`).
2. Then the same snapshot and stamp are applied to every replica.

The writer's stored stamp is therefore never behind a replica's. On a
tie the writer is preferred, because it may already hold operations
made after its last stamp.

Flushes are debounced (`flush_interval_seconds`, default 5): a bulk
upload of a thousand files is one replica commit, not a thousand. A
replica that fails a flush is marked as behind. Every
`health_interval_seconds` (default 30) the backends are probed and a
replica that is behind gets the current snapshot again, without bumping
the generation. On shutdown a pending flush is written before the
process exits.

`github_repo` commits every operation itself (its directory objects own
the tree). `pinned_message` and `gitlab_repo` keep plain directory
objects in memory and write on `push()`; `gitlab_repo` writes one
commit per push, diffed against the remote tree it last saw.

## Reading

**At startup (`get`)**

1. Ask every backend for its stamp, in parallel. This is cheap for git
   backends (one small file). For `pinned_message` it is the blob
   download itself, which is kept and reused if that backend is chosen.
2. Keep the backends with the highest generation.
3. Load the tree from the fastest of them.
   A `github_repo` writer always loads its own tree, because its
   directory objects are what it commits through; when it is behind, it
   is first caught up with the newest snapshot.
4. Replicas found behind get the current snapshot right away.
5. When no backend holds a stamp yet (an existing file system switched
   to replication), the writer's tree is taken, or the largest replica
   tree when the writer's is empty.

**At runtime**

The tree is served from memory. Latency is measured on every backend
call (moving average) and is used to pick the fastest backend on the
next load and to order promotion candidates. Lazily loaded per-folder
stats are read from the writer. The manager API reports the state of
every backend (`GET /api/filesystems`, field `metadata_replication`):
role, generation, reachability, latency and the last error.

## Writer outage and automatic promotion

- A writer is given up when a push or a stamp write fails, or (for a
  `github_repo` writer, which commits on its own) when two health
  probes in a row fail. With `auto_promote: true` (default) the replica
  that is least behind, with the highest generation and the lowest
  latency, is promoted for the running process. The tree in memory is
  the current one: the new writer gets it as a snapshot with a bumped
  generation, so it is ahead of the old writer from then on.
- The old writer becomes a replica that is behind and is repaired by
  the health check once it answers again.
- After a restart the configured writer is used again: it is caught up
  with the newest snapshot first.
- Operations that only the old writer held when it failed are missing
  from the new writer. The window is at most `flush_interval_seconds` for
  operations already acknowledged, and none for the failed push itself,
  which the new writer receives from memory. The old writer's tree is
  saved before it is caught up, see below.

## Backends that may hold unseen changes

The generation alone cannot protect a backend that was unreachable when
the tree was loaded. Example: `pin` was promoted and reached generation
12, then the process restarts while `pin` is down. `gh` is served at
generation 10, and after a few writes its counter is past 12.

Every backend is therefore *verified* or not. It is verified when it held
the loaded generation at startup, or once this process has read it. A
writer that fails loses the mark. An unverified replica gets no snapshot;
after each flush and on every health check it is read first:

1. Its generation is newer than the loaded one and nothing was written
   since: its tree is taken over. Folder and file objects that both trees
   have are kept, so an upload in flight lands in the served tree.
2. Otherwise the current tree stays. If the backend lists file entries
   (path and descriptor id) the current tree lacks, its tree is saved to
   `metadata-conflicts/` in the data directory before the snapshot is
   applied. Those entries may also be files deleted since, so nothing is
   merged automatically.
3. If saving fails, the backend is not touched and stays behind.

The same check runs before a configured writer that is behind is caught
up at startup, and before an unverified replica is promoted. A backend
that is merely unreachable at startup does not raise the generation, so
repeated restarts cannot outrun it.

## Per-directory routing

```yaml
routes:
  "/":        [gh, pin]        # mirror
  "/Privat":  [gl, gh2, pin2]  # triple
```

- The longest matching prefix wins. The first backend of a route is that
  route's writer.
- Every backend belongs to exactly one route, and a "/" route is
  required. A git repository or the pinned message can only hold one
  tree; two routes need two repositories.
- Each route is its own replicated repository. The root tree is
  assembled from the routes like a mount table: the route's folder is
  hung into its parent's tree, and the parent's snapshot omits it.
  Writes to the parent skip the commit when nothing of its own subtree
  changed.
- An existing folder at a new, empty route is handed over: its content
  becomes the route's first tree and is removed from the parent.
- A move across two routes copies the file refs (not the data) into the
  target route and deletes them in the source.
- A route folder, and every folder above it, cannot be moved, renamed
  or deleted (`MetadataRouteProtected`, error code 19, HTTP 403).

## Configuration

```yaml
filesystems:
  media:
    primary: tg-main
    mirrors: [dc-backup]
    metadata:
      backends:
        pin: {type: pinned_message}
        gh:  {type: github_repo, github_repo: {repo: user/meta, commit: main, access_token: ...}}
        gl:  {type: gitlab_repo, gitlab_repo: {url: https://gitlab.example.com, project: user/meta, branch: main, access_token: ...}}
      redundancy: mirror           # single (default) | mirror | triple
      writer: gh                   # default: the first backend
      flush_interval_seconds: 5    # default 5
      health_interval_seconds: 30  # default 30
      auto_promote: true           # default true
```

With `routes` instead of `writer`, every route lists its backends and
the first one is its writer; `redundancy` is then the minimum number of
backends per route.

`gitlab_repo` takes `project` (path or numeric id), `branch`,
`access_token` (scope `api`; the commits API does not accept
`write_repository` alone),
`url` (default `https://gitlab.com`) and `ssl_verify` (default `true`;
`false`, or the path of a CA bundle, for a self-hosted instance with
its own certificate). A missing branch is created from the default
branch on the first commit. Its traffic uses `proxy.gitlab`.

The current form, `metadata: {type: ..., ...}`, keeps working. It is
read as a single backend with `redundancy: single` and behaves exactly
as before.

## Known limitations

- `github_repo` (and `gitlab_repo`) store a file ref only as
  `<name>.<descriptor id>`. The per-ref `mirrors` and `store` fields of a
  `pinned_message` tree are not kept there. A git replica promoted to
  writer therefore resolves descriptors through the primary store only.
  This is the same behavior as a plain `github_repo` file system today.
- Directory dates in a `github_repo` replica come from its own git
  history (the snapshot commit that created the folder), not from the
  writer. `gitlab_repo` does not store directory dates at all; folders
  loaded from it carry the load time.
- A snapshot of a very large git tree (one GitHub truncates) is refused
  rather than applied partially.

## Steps

1. Generation stamp and snapshot export/import in `pinned_message` and
   `github_repo`. **Done.**
2. `ReplicatedMetadataRepository`: config, startup read (newest
   generation, then fastest), debounced flush, repair by health check,
   automatic promotion, web UI. **Done.**
3. `gitlab_repo` backend (python-gitlab, self-hosted via `url`), with
   the git layout shared with `github_repo` in `git_layout.py`.
   **Done.**
4. Per-directory routing. **Done.**
