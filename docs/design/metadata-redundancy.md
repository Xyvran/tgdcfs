# Design: Metadata Redundancy (replicated metadata backends)

Status: in progress. Step 1 (generation stamp, snapshot export/import in
the existing backends) is implemented; steps 2–4 are planned. See the
code for the authoritative behavior (`tgdcfs/core/model/generation.py`,
`tgdcfs/core/repository/impl/metadata/`).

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
- **Speed:** reads go to the fastest backend that holds the newest
  state.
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
- `github_repo` (and later `gitlab_repo`) keep it in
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

Flushes are debounced (`flush_interval`, default 5 s): a bulk upload of
a thousand files is one replica commit, not a thousand. A replica that
cannot be reached is retried from a persistent repair queue, like the
content replication queue.

## Reading

**At startup (`get`)**

1. Ask every backend for its stamp, in parallel. This is cheap for git
   backends (one small file). For `pinned_message` it is the blob
   download itself, which is kept and reused if that backend is chosen.
2. Keep the backends with the highest generation.
3. Load the tree from the fastest of them.
4. Replicas found behind get the current snapshot from the repair
   queue.

**At runtime**

Lazily loaded data (per-folder stats, directory dates) is requested
from the current replicas as a hedged request: the two fastest by
measured latency (moving average) are asked, the first answer wins and
the other request is cancelled.

## Writer outage and automatic promotion

- When the writer fails a write, the replica with the highest generation
  is promoted for the running process. The tree in memory is the current
  one, so nothing is reloaded. The first write after promotion bumps the
  generation, so the new writer is ahead of the old one from then on.
- When the old writer comes back, its stamp is lower. It is treated as a
  lagging replica and receives the current snapshot. It is not used as
  writer until the operator changes the config or it wins again on
  generation.
- Operations the old writer acknowledged after its last replica flush
  are lost on promotion. The window is at most `flush_interval`.

## Per-directory routing

```yaml
routes:
  "/":        [gh, pin]        # mirror
  "/Privat":  [gl, gh, pin]    # triple
```

- The longest matching prefix wins. The first backend of a route is that
  route's writer.
- Each route is its own replicated repository; the root tree is
  assembled from the routes (mount table).
- A move across two routes copies the file refs (not the data) into the
  target route and deletes them in the source.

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
      redundancy: mirror        # single | mirror | triple
      writer: gh
      flush_interval: 5s
      auto_promote: true
      routes:                   # optional
        "/":       [gh, pin]
        "/Privat": [gl, gh, pin]
```

The current form, `metadata: {type: ..., ...}`, keeps working. It is
read as a single backend with `redundancy: single`.

## Known limitations

- `github_repo` (and `gitlab_repo`) store a file ref only as
  `<name>.<descriptor id>`. The per-ref `mirrors` and `store` fields of a
  `pinned_message` tree are not kept there. A git replica promoted to
  writer therefore resolves descriptors through the primary store only.
  This is the same behavior as a plain `github_repo` file system today.
- Directory dates in a git replica come from its own git history (the
  snapshot commit that created the folder), not from the writer.
- A snapshot of a very large git tree (one GitHub truncates) is refused
  rather than applied partially.

## Steps

1. Generation stamp and snapshot export/import in `pinned_message` and
   `github_repo`. **Done.**
2. `ReplicatedMetadataRepository`: config (`backends`, `redundancy`,
   `writer`, `flush_interval`, `auto_promote`), startup read (newest
   generation, then fastest), debounced flush, repair queue, automatic
   promotion, web UI.
3. `gitlab_repo` backend (python-gitlab, self-hosted via `url`). The
   shared git layout (paths, name encryption, stats files, snapshot
   diff) moves into a common base with `github_repo`.
4. Per-directory routing.
