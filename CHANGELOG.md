# Changelog

All notable changes to tgdcfs are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While the version is below 1.0.0, a minor release may change behaviour or
configuration defaults; such changes are listed under **Changed** and marked
as breaking where an existing setup needs attention.

Every release is a Git tag `vX.Y.Z` with a matching
[GitHub release](https://github.com/Xyvran/tgdcfs/releases), and the Docker
images `xyvran/tgdcfs` and `xyvran/tgdcfs-fe` carry the tags `X.Y.Z` and `X.Y`
next to the commit tag. Releases up to and including 0.6.1 were tagged after
the fact on the commits that shipped them.

## [Unreleased]

### Added

- Follow the changes of another instance without a restart. With the new
  `metadata.watch` (default off, `github_repo` only) an instance asks the
  metadata repo every `interval_seconds` (default 10) whether something
  changed and applies the difference to the running tree. The instance that
  writes sets `metadata.announce_changes: true` (default false) so files
  overwritten in place are noticed too. An optional `watch.webhook` is
  called with the folders and files that changed, for mounts and media
  servers; `scripts/change_webhook_receiver.py` is a ready-made receiver
  for rclone. `GET /api/filesystems` has a new field `metadata_watch`. Only
  one instance may write. See "Several instances" in the README.
- Outbound proxies, one per service (#17). The new optional top-level
  `proxy` block names a proxy for Telegram, Discord and the GitHub metadata
  backend, plus a `default` for all of them: `socks5`, `socks5h`, `socks4`,
  `http` and `https` (TLS to the proxy) for every service, and MTProxy
  (`mtproto`, plain and `dd` secrets, also as a pasted `t.me/proxy` link)
  for Telegram. Passwords and secrets can come from an environment
  variable or a file. Telegram's extra transfer connections, Discord's
  gateway and CDN downloads go through the proxy as well. `https` and
  MTProxy for Telegram need `lib: telethon`. The config generator has a
  new "Proxy" section. See "Proxy" in the README.
- A Telegram login that fails through a proxy now says so when the proxy's
  address is the likely cause: a loopback address, which inside a container
  is the container itself, or a host name that cannot be resolved, such as
  `host.docker.internal` on Linux without `--add-host`. The README explains
  how to reach a proxy on the Docker host (#24).
- Backfill runs survive a restart. The run is kept in
  `backfill_state.json` in the data directory (written atomically, like
  the replication queue): the descriptors it has read and the outcome of
  every file, which counts as done only once the metadata recording its
  copies has been pushed (checkpoint every 60 seconds). At startup an
  interrupted run resumes on its own, without reading the descriptors
  again; `POST /api/redundancy/backfill/<fs>?rescan=true` starts over. A
  file that fails no longer has to wait for the next run: it is tried
  again after the others, up to four attempts with a backoff from one
  minute to one hour, and only what still fails is reported.
  `GET /api/redundancy/backfill` lists the unfinished runs with their
  done, pending and failed files; a second backfill of a file system
  while one is running is refused with 409.
- Backfill and replication progress in bytes and parts. The backfill
  plans the bytes to copy while it reads the descriptors and logs files,
  bytes done/total and the copy in flight (store, source part k/n) every
  30 seconds; the per-file and final logs and the report name the bytes
  and parts written. `GET /api/replication/progress` returns the same per
  file system for running backfills and replication workers.
- Parts an aborted mirror attempt already sent are deleted again
  (best effort): a replica or re-uploaded copy that fails half way, is
  refused by the size check or is cancelled no longer leaves orphaned
  messages in the mirror. The deletes go through the store and its
  pacing, are logged with the message ids, and a failing delete is
  logged without hiding the original error. Only the parts of the
  attempt itself are deleted, never those of a recorded copy. A Discord
  upload that fails now lets the parts already in flight finish, so every
  message it posted is known.
- This changelog, SemVer release tags and GitHub releases. A pushed tag
  `vX.Y.Z` publishes the release notes from this file and adds the version
  tags to the Docker images of that commit.
- New config block `tgdcfs.listing` for folders with many files (see
  "Large folders" in the README). `validate_on_list` (default `true`) can
  turn off the check of every file's content messages during a listing,
  which halves the store reads of a WebDAV `PROPFIND` or an SFTP `ls`.
  `message_cache_size` (default `1024`) sets how many messages are kept in
  memory per channel; it used to be fixed at 1024, so a folder with more
  files was read from the store again on every listing.
- `tgdcfs.listing.stat_in_metadata` (default `false`) keeps each file's
  size and dates in the metadata, so a listing reads no descriptor at all
  and a folder of 10,000 files opens without 20,000 store reads. Missing
  values are read on the first listing and written back in the
  background, also when the client gives up on the listing halfway. An
  upload, overwrite or copy stores the new values right away, so a folder
  that is being filled lists without any reads. With
  `pinned_message` they are a `stat` field in `metadata.json`, with
  `github_repo` one `.tgdcfsstats.json` per folder. Only turn it on when
  every instance that writes to the file system supports it.
- Config generator: a "Large Folders" section for the `listing` block; it
  is written only with the values that differ from the defaults, and
  "Load Existing config.yaml" reads it back.

- The mirror backfill logs its progress. The descriptor scan reports
  every 30 seconds how many descriptors it has read, each mirrored file
  gets one line with its result and duration, and a store call that is
  still running after 60 seconds is named in a warning every minute.
  The scan used to run for half an hour without a single log line.

- Background transfers no longer run the bots into flood waits. The
  backfill and the `sync: background` replication queue are paced per bot
  -- every Telegram bot, the user account and every Discord bot, in both
  directions of a mirror -- with a rate that halves on a flood wait or a
  Discord 429 and grows again after quiet intervals. Background requests
  go to the bot that is free soonest, and while a foreground transfer
  runs the background drops to its minimum rate. New config block
  `tgdcfs.transfer.background`; `GET /api/replication/throttle` shows the
  state of every bot.
- A Telegram download that receives nothing for two minutes is restarted
  at the byte it had reached, at most three times before it fails
  (`stall_timeout_seconds`, `stall_restarts`). A single hanging request
  used to stall a backfill indefinitely.
- Replicated metadata backends. A file system's `metadata` block can
  list several backends under the new `metadata.backends` (name to
  `{type, github_repo | gitlab_repo}`); one is the writer, the others
  receive the tree as a snapshot. New fields, all optional:
  `redundancy` (`single` | `mirror` | `triple`, default `single`),
  `writer` (default: the first backend), `routes` (folder path to a list
  of backends, the first one is that route's writer; default: everything
  on `/`), `flush_interval_seconds` (default `5`),
  `health_interval_seconds` (default `30`) and `auto_promote` (default
  `true`). Every copy carries a generation counter (`generation` in the
  pinned blob, `.tgdcfs-generation.json` in a git repository); at
  startup the tree is loaded from the fastest backend holding the newest
  generation, backends that are behind are caught up, and a failing
  writer is replaced by the most current replica while the process runs.
  A backend that was missing at startup is read before it is caught up:
  a newer tree is taken over, and a tree with files the current one lacks
  is saved to `metadata-conflicts/` in the data directory first.
  A route's folder and the folders above it cannot be moved, renamed or
  deleted (new error code 19, `MetadataRouteProtected`, HTTP 403). The
  short form `metadata: {type: ...}` is unchanged. See "Metadata
  redundancy" in the README.
- `gitlab_repo` metadata backend for gitlab.com and self-hosted GitLab:
  `project`, `branch`, `access_token` (scope `api`), `url` (default
  `https://gitlab.com`) and `ssl_verify` (default `true`; `false` or a CA
  bundle path). Same repository layout as `github_repo`, one commit per
  metadata write. New dependency `python-gitlab`.
- `proxy.gitlab` for the GitLab metadata backend (same schemes as
  `proxy.github`).
- `GET /api/filesystems` reports `metadata_replication` per file system
  (`null` for a single backend): role, generation, reachability, latency
  and last error of every metadata backend, per route. The mini app's
  replication dialog shows it, and the config generator can build and
  import the new metadata block, including routes and GitLab.

### Changed

- The backfill and the `sync: background` replication queue mirror only
  the current version of each file -- the newest readable one, which is
  what reads serve. They used to copy every version a descriptor still
  lists, so a file overwritten a few times was re-uploaded to Discord
  once per version. New option
  `tgdcfs.transfer.background.mirror_old_versions` (default `false`)
  restores the old behaviour. Copying versions into a new primary after a
  promotion still covers every version. Older versions that are already
  mirrored keep their copies.
- WebDAV listings report a file's creation date as the date of its oldest
  version. It used to be the time of the listing.

- Cache evictions are logged as one line per run, `Cache: evicted N entries
  (size) to make room` or `… for the disk headroom`, instead of one line per
  entry; the per-entry lines are at debug level.

### Fixed

- A temporary Discord ban of the address no longer turns into a restart
  loop. Discord bans an address that keeps running into rate limits, and
  every request during the ban prolongs it; tgdcfs retried each request
  and each login, and a failed login stopped the start, so a restarted
  server renewed the ban. Now a ban stops every Discord request until it
  has passed (the answer's `Retry-After`, otherwise one minute doubling up
  to an hour) and is never retried. If the bots of a Discord store that
  only mirrors cannot log in, the server starts without them and logs
  them in later in the background. New `backends.discord.max_concurrent_requests`
  (default 8) caps the API requests in flight, so a listing right after a
  start no longer fires thousands of lookups at once.

- The first "not caching" warning of the local cache is no longer
  swallowed when the host booted less than a minute before; the
  once-a-minute throttle counted from the system's monotonic clock
  starting at zero.
- Two in-memory lists no longer grow with the uptime. Finished upload and
  backfill tasks were kept until a restart; they are now dropped after 24
  hours, and at most the 500 most recent are kept, so a large backfill
  cannot pile them up either. Running tasks are never removed. The WebDAV
  path cache also added an empty entry for every path that was written,
  moved or deleted and never removed it; resetting a path now only removes
  what is cached.

- A mirror copy is only recorded when its parts add up to the size of the
  version it copies. A source that delivers fewer bytes than its parts
  promise used to leave Discord with a replica that looked complete but
  served a truncated file; the copy now fails with an error naming the
  store, the byte counts and the part, and nothing is written to the
  descriptor. The backfill also refuses to mirror a version whose primary
  parts do not add up to the size its descriptor records, and a backfill
  failure now says why a store got no copy.
- Telegram downloads no longer start most of their pieces twice. A
  download took the file's document -- including its file reference --
  from the message cache that all bots share, so a piece on any bot other
  than the one that had fetched the message was refused with
  `FILE_REFERENCE_EXPIRED` and started again after fetching the message
  itself. With three bots that was about two thirds of all pieces. Every
  bot now keeps the documents it resolved itself and downloads with
  those; listings and the batched message requests are unchanged.
- Descriptors were sent to Telegram with Markdown parsing on, which
  removed every `__` pair from the JSON. Packed Discord replica ids
  (files with more than 100 parts) could then not be decoded, and the
  listing of the whole folder failed. Descriptors are now sent and edited
  verbatim. A replica that cannot be decoded is dropped with a warning
  instead of failing the read, and the backfill mirrors it again.

- Uploads above 2 GB over WebDAV no longer time out between Telegram parts.
  A streamed file goes to Telegram in parts of up to 2000 MiB, and after
  each part Telegram can take a minute or more to turn it into a message.
  Nothing was read from the client in that time, so FileZilla gave up after
  20 seconds ("Connection timed out after 20 seconds of inactivity") and the
  file stayed at 0 bytes. The next part is now read while the previous one
  is being sent.
- An upload that the client aborts is now logged as a warning
  (`Client disconnected during PUT …`) instead of at debug level, so a file
  left behind incomplete shows up in the server log.
- A large upload into a cache full of small entries no longer freezes the
  server. Making room for it rewrote the cache index after every evicted
  entry on the event loop; with about 10,000 cached files that held every
  request for several minutes, so WebDAV clients timed out ("Connection timed
  out after 20 seconds of inactivity"), directory listings failed and the
  Telegram and Discord connections dropped. Evictions now run in one pass and
  write the index once; the background sweep and bulk removals do the same.
- Large files mirrored to Discord can be written with a Telegram primary.
  The file descriptor lists every Discord part (10 MB each), so a 10 GB file
  needs over a thousand ids and no longer fit Telegram's 4096-character
  message: the upload finished in both stores, then failed with
  `MessageTooLongError`, the client got a 500 and the file stayed at 0 bytes.
  Such descriptors now go into a small `overflow.json` document that the
  descriptor message points at; the message keeps its id. Older versions
  cannot read these descriptors.
- Files whose descriptor went into an `overflow.json` document no longer
  show up with 0 bytes after a restart. The document was read "to the end"
  (`-1`), which only the block cache understood; with `chunk_cache_mb: 0`
  (the default) the download was refused as an invalid range, the
  descriptor counted as lost and the file as empty. Nothing was lost: the
  files read correctly again with this fix.
- With `sync: tee` an upload is no longer written to the local cache as
  well, as the README already promised: the mirrors take the bytes from the
  upload stream, so the staged copy was never read and only cost disk space
  and evictions. `stage_uploads` now only applies to `sync: inline` and
  `sync: background`.
- The `xyvran/tgdcfs-fe` image is published again. Its static build ran
  under arm64 emulation and hit the six-hour job limit; it now runs once on
  the build host, and only the nginx stage is built per platform.
- With `github_repo` metadata, a write no longer stalls the whole server
  while GitHub answers. Each new file, folder, move or delete is a commit,
  which took several seconds during bulk uploads; meanwhile no other
  request was served, and clients timed out on uploads and listings. The
  commits now run in the background, one at a time.
- With `github_repo` metadata and `stat_in_metadata: true`, the folder
  stats are written again during bulk uploads. Their commit raced the
  commits of the new files for the branch head and kept failing with
  "Update is not a fast forward".
- With encryption, the size of a file just written is known without
  reading its header back from the store.

### Security

- With `encrypt_names: true` and `github_repo` metadata, the commit messages
  in the metadata repository no longer contain plaintext file and directory
  names ("Create file reference for movie.mp4"); they name the encrypted
  segment that the path already shows. Commits made by earlier versions keep
  their plaintext messages until the repository history is rewritten or the
  repository is replaced.

## [0.6.1] - 2026-10-04

### Changed

- When the local cache refuses an entry, the log now says why: which limit is
  hit (`max_size_mb`, `max_files` or the `min_free_mb` disk headroom) with the
  figures, and what holds the rest (pinned entries, entries being written, or
  a disk filled by something outside the cache). The messages read
  `Cache: not caching …`, `… is only partly cached: …` and
  `… is read without the cache: …`.

### Fixed

- A client that hangs up while its request body is being read is no longer
  logged as "Exception in ASGI application" with a traceback; it is logged at
  debug level only.

## [0.6.0] - 2026-09-28

### Added

- `sync: tee` for file systems with mirrors that re-upload (Discord on either
  side, another backend, or `mode: reupload`). The client's upload stream is
  split: the primary consumes it as before and each such mirror uploads the
  same bytes at the same time, without reading them back from the primary and
  without touching the disk. A write lasts as long as the slowest store. A
  mirror that fails mid-stream is detached and backfilled later; a failing
  primary aborts the mirrors. Mirrors that copy server-side are still
  forwarded afterwards.
- `tgdcfs.transfer.tee_buffer_mb` (default `64`): buffer per mirror in tee
  mode.
- Config generator: "Tee" in the Sync select, a "Tee Buffer per Mirror (MB)"
  field, and an on/off switch for the Telegram section like the Discord one,
  so a Discord-only config can be built from the form.

### Changed

- `sync: tee` is refused together with `strict: true` or `write_ack: cache`.
- Discord uploads read a part only once an upload slot is free, so a source
  faster than Discord is held back instead of being buffered whole in memory.
- `backends.discord.max_concurrent_uploads` now defaults to one part per bot,
  at least 3, so every configured bot stays busy.

## [0.5.1] - 2026-09-27

### Fixed

- Discord stores with several bot tokens: editing a message (the mirrored
  file descriptor) went to the next bot of the round-robin and failed with
  403 / error 50005 almost every time, leaving stale descriptor copies in
  Discord mirrors. Edits now go to the bot that sent the message; a message
  whose sender is no longer configured is replaced by a fresh one.
- Listing a folder with thousands of files blocked the event loop for 10 to
  27 seconds per PROPFIND (and made Discord bots miss their heartbeats). File
  lookups by name in a folder are now constant-time.

## [0.5.0] - 2026-09-26

### Added

- Config generator: "Load Existing config.yaml" reads a config back into the
  form, both the current layout and the tgfs layout, and lists keys the form
  has no field for instead of dropping them silently.
- Config generator: a Docker panel with the `docker run` command and a
  downloadable `docker-compose.yml` for the config at hand (ports, data
  volume, passphrase variable from a `.env` file).
- Config generator: a read-only checkbox for users.

### Changed

- Read cache: large files are now cached block by block as they are read.
  Previously a version had to pass `max_file_size_mb`, fit the whole budget
  and leave the disk headroom before a single block was cached, so large
  files were never cached at all. `max_file_size_mb` now limits only what is
  staged whole (uploads and mirror downloads).

## [0.4.1] - 2026-09-26

### Fixed

- A PROPFIND on encrypted files left one empty read-cache entry per listed
  file. They cost no budget, but piled up without a `max_files` limit, could
  evict real content, and their sparse files made a plain `tar` of the data
  directory as large as every file listed.
- `MKCOL` and `PUT` directly below the WebDAV root (outside every configured
  file system) failed with 500. They now answer 403, and a `PUT` whose parent
  folder does not exist answers 409, as RFC 4918 requires. Upload tools such
  as rclone and tgsaver now get a proper answer.

## [0.4.0] - 2026-09-26

### Added

- Local cache on the data volume (`tgdcfs.cache`, off by default). It holds
  ciphertext only and never fails a transfer: a disk error or a full cache
  means the transfer runs without it.
  - Staged uploads (`stage_uploads`): mirrors that re-upload read the bytes
    from the cache instead of downloading them from the primary again.
  - Read cache (`keep_for_reads`): repeated reads are served from disk, filled
    block by block (`block_kb`).
  - Budget and limits: `max_size_mb` (default 20480) is a hard ceiling,
    `max_files`, `max_file_size_mb`, and `min_free_mb` (default 1024) keeps
    free disk space for everything else in the data directory.
  - A background sweep every 15 minutes and at start removes orphans, releases
    stale pins, drops entries unread for `max_age_hours` (default 0, off) and
    evicts down to `target_fill_percent` (default 90) of the budget.
- Write-back uploads per file system (`write_ack: cache`, default `primary`):
  a PUT is answered once the bytes are in the local cache, and a worker
  distributes them to the primary and every mirror in parallel. Requires
  `cache.enabled`, refused with `strict: true`. Until the primary has the
  file, it exists only on the local disk.
- Multi-source downloads per file system (`read_parallel`, default off;
  `read_sources` to limit the stores): a download is split into pieces served
  by every store that holds a complete copy, with per-piece failover.
- `tgdcfs.transfer.upload_parts_in_flight` (default 1): upload several
  Telegram parts at once from a seekable source such as the cache.
- `tgdcfs.transfer.read_parallel_window`: reorder window for multi-source
  reads.
- Manager API: `GET /api/cache` (budget, entries, hits and misses, free disk
  space, last sweep) and `POST /api/cache/evict`. The mini app shows the cache
  in the "Mirrors and replication" dialog.
- Config generator: a "Local Cache" section and the per-file-system fields
  `write_ack`, `read_parallel` and `read_sources`. Only values that differ
  from the defaults are written.

## [0.3.0] - 2026-09-26

### Added

- WebDAV `PROPPATCH`: `getlastmodified` and `Win32LastModifiedTime` set the
  modification time of the latest file version. The Windows attributes
  CarotDAV sends along (`Win32CreationTime`, `Win32LastAccessTime`,
  `Win32FileAttributes`) are accepted and ignored, so CarotDAV no longer
  reports a failed upload. Other properties are refused with 403.
- A startup warning when an explicit `sync: inline` or `strict: true` makes
  every write wait for a mirror that re-uploads.

### Changed

- **Breaking for configs without `sync`:** a file system that leaves out
  `sync` now gets `background` when a mirror re-uploads (another backend,
  Discord on either side, `mode: reupload`) and `inline` for Telegram to
  Telegram forwarding. Before, it was always `inline`, which made large
  uploads with a Discord mirror time out.
- The config generator writes `sync` only when it differs from that derived
  default, and `strict` only when true.
- GitHub metadata loads with a fixed number of API calls regardless of the
  folder count (one recursive tree call, folder dates cached on disk as
  `dir-timestamps-<repo>-<branch>.json`). Startup went from minutes to
  seconds on large trees.

### Fixed

- The Discord login is retried on server errors (5xx, refused connections)
  instead of taking the server down at startup; a rejected token still fails
  at once.
- A request for a path outside every file system (e.g. a browser's
  `/webdav/favicon.ico`) answers 404 instead of raising a `KeyError`.
- WebDAV reported the boot time as the modification date of every folder that
  contains files; the folder dates from the repository history are kept now.

## [0.2.0] - 2026-09-25

### Added

- Discord as a storage backend (`backends.discord`): a Discord channel can be
  a primary or a mirror store. Files are cut into parts of
  `max_file_size_bytes` (default 10 MB), several bot tokens are used in
  parallel, long descriptors travel as attachments, and transient failures
  are retried. Adapted from [dcfs](https://github.com/VulcanoSoftware/dcfs).
- Store abstraction and a new config layout: `backends`, named `stores` and
  `filesystems` with a `primary` and optional `mirrors`. Swapping primary and
  mirror is a config change. The tgfs layout (`private_file_channel`,
  `metadata` per channel, `redundancy`) is still read and translated on load.
- Cross-backend mirroring with replicas in the mirror's own part layout, and
  reads that fail over part by part across copies and replicas
  (`read_preference` sets the order).
- Background replication (`sync: background`) with a persistent queue
  (`replication_queue.json` in the data directory) and retries.
- Manager API: `GET /stores`, `GET /filesystems`, `GET /replication/queue`,
  `POST /replication/retry`.
- Frontend: the config generator edits stores and file systems and has an
  optional Discord section; the getting-started guide covers the Discord bot;
  the mini app has a "Mirrors and replication" dialog.

## [0.1.0] - 2026-09-24

### Added

- tgdcfs, bootstrapped from [tgfs](https://github.com/Xyvran/tgfs) at commit
  `7464666`: Telegram as storage with WebDAV and SFTP access, at-rest
  encryption and GitHub or Telegram metadata.
- Docker images `xyvran/tgdcfs` and `xyvran/tgdcfs-fe`; container user and
  data directory `/home/tgdcfs/.tgdcfs`.

### Changed

- Renamed from tgfs: package `tgdcfs`, environment variables `TGDCFS_*` and
  data directory `~/.tgdcfs`. The old `TGFS_*` variables and a top-level
  `tgfs:` config block still work with a deprecation warning.
- Files and metadata written by tgfs are read unchanged; the on-disk
  encryption format keeps its tgfs constants.

[Unreleased]: https://github.com/Xyvran/tgdcfs/compare/v0.6.1...HEAD
[0.6.1]: https://github.com/Xyvran/tgdcfs/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/Xyvran/tgdcfs/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/Xyvran/tgdcfs/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/Xyvran/tgdcfs/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/Xyvran/tgdcfs/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/Xyvran/tgdcfs/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Xyvran/tgdcfs/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Xyvran/tgdcfs/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Xyvran/tgdcfs/releases/tag/v0.1.0
