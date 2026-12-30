[![Tests](https://img.shields.io/github/actions/workflow/status/Xyvran/tgdcfs/test.yml?branch=master&style=for-the-badge&label=tests)](https://github.com/Xyvran/tgdcfs/actions/workflows/test.yml)
[![Docker build](https://img.shields.io/github/actions/workflow/status/Xyvran/tgdcfs/docker-publish.yml?branch=master&style=for-the-badge&label=docker%20build)](https://github.com/Xyvran/tgdcfs/actions/workflows/docker-publish.yml)
[![Docker](https://img.shields.io/badge/docker-%230db7ed.svg?style=for-the-badge&logo=docker&logoColor=white)](https://hub.docker.com/r/xyvran/tgdcfs)

# tgdcfs

Telegram and Discord as storage backends behind one WebDAV and SFTP
server.

tgdcfs is a copy of [tgfs](https://github.com/Xyvran/tgfs) (taken at
commit `7464666`) that grows a second storage backend, Discord. Every
file system has a primary store and optional mirror stores, and a store
can be a Telegram channel or a Discord channel in either role. The
design is described in
[docs/design/architecture-plan.md](docs/design/architecture-plan.md);
the Discord backend, cross-backend mirroring in both directions and
background replication are in.

Many thanks to [WheatCarrier](https://github.com/TheodoreKrypton/tgfs)
for creating the original tgfs project this repository is built upon.

## Coming from tgfs

* The Python package, the Docker image (`xyvran/tgdcfs`) and the
  environment variables are renamed. `TGFS_DATA_DIR` and
  `TGFS_CONFIG_FILE` still work with a deprecation warning; the new
  names are `TGDCFS_DATA_DIR` and `TGDCFS_CONFIG_FILE`.
* The data directory inside the image is `/home/tgdcfs/.tgdcfs`
  (was `/home/tgfs/.tgfs`), so adjust the volume mount when switching
  images.
* A `config.yaml` written for tgfs loads unchanged: the top-level
  `tgfs:` block is read as `tgdcfs:` with a deprecation warning.
* The metadata format is unchanged; a channel written by tgfs is served
  by tgdcfs as is.

## Tested Clients
* [rclone](https://rclone.org/)
* [Cyberduck](https://cyberduck.io/)
* [WinSCP](https://winscp.net/)
* [Documents](https://readdle.com/documents) by Readdle
* [VidHub](https://okaapps.com/product/1659622164)

WinSCP, Cyberduck and rclone speak both protocols; the OpenSSH `sftp`
command line and `sshfs` work against the SFTP interface as well.

## Features
* Upload and download files to/from a private Telegram channel via WebDAV
* Uploads keep their modification time: clients that set it after the
  upload (CarotDAV, Windows Explorer, WebDAV sync tools) are honoured via
  PROPPATCH; the Windows attributes sent along with it are accepted and ignored
* **Optional SFTP interface** serving the same tree next to WebDAV (see below)
* Group files on Telegram channels into folders
* Infinite versioning of files and folders (Folder versioning is only available when Metadata is maintained on Github repository)
* Importing files that are already on Telegram (Only via the Telegram Mini App)
* File size is unlimited (larger files are chunked into parts but appear as a single file to the user)
* Live streaming of videos
* **Optional at-rest encryption** (AES-256-GCM, see below)
* **Optional channel redundancy** (RAID-1-style mirroring to extra channels, see below)
* **Optional local cache** on the data volume: uploads are staged once for
  every mirror, repeated reads are served from disk, and per file system
  uploads can be acknowledged as soon as they are on the local disk and
  distributed to every store in parallel (see below)
* **Optional multi-source downloads**: one download pulls pieces from
  the primary and every mirror at once (see below)
* **Optional live updates** between several instances on one file system,
  with a webhook for mounts and media servers (see below)
* **Optional proxies** for Telegram (SOCKS, HTTP(S), MTProxy), Discord and
  GitHub, one per service (see below)


## SFTP interface

Next to the HTTP surface (WebDAV under `/webdav`, manager API under `/api`)
TGDCFS can serve the very same file tree over SFTP. It is off by default;
switch it on with an `sftp` block in `config.yaml`:

```yaml
tgdcfs:
  sftp:
    enabled: true
    host: 0.0.0.0
    port: 2222
    host_key_file: sftp_host_key
    # authorized_keys_dir: sftp_authorized_keys
    # upload_buffer_size_mb: 64
    # upload_buffer_dir: ''
```

Both interfaces run in the same process and go through the same core, so
what you see over SFTP is what you see over WebDAV — including at-rest
encryption, channel redundancy and the manager UI's task list. SSH cannot
share a socket with HTTP, hence the separate port.

**Layout and accounts.** The root lists one directory per configured
file system, exactly like `/webdav` does, and everything below it is that
file system's tree. Accounts are the `tgdcfs.users` from the same config: a user
with `readonly: true` can list and download but gets "permission denied" on
uploads, deletes, renames and directory creation. With no users configured
at all, SFTP allows anonymous read-only access — the same deal the HTTP
side offers.

```bash
sftp -P 2222 <user>@<host>          # interactive
sshfs -p 2222 <user>@<host>:/ /mnt  # mount it
rclone config create tgdcfs sftp host=<host> port=2222 user=<user> pass=<pass>
```

**Host key.** On the first start an ed25519 key is generated at
`host_key_file` (relative paths resolve against the TGDCFS data directory)
with mode 0600, and its fingerprint is logged. Back it up together with the
rest of that directory: without it every restart presents a new host key
and clients refuse to connect until their `known_hosts` entry is cleared.

**Public keys** are optional. Point `authorized_keys_dir` at a directory
holding one file per user — named after the username, in the usual
`authorized_keys` format — and those users may log in with a key. They
still have to be listed under `tgdcfs.users` so the readonly flag keeps
applying; everyone else falls back to password authentication.

**Uploads are buffered.** Telegram needs a file's total size before the
first byte goes out and SFTP never announces it, so an incoming upload is
held in memory up to `upload_buffer_size_mb` (default 64) and spills to
`upload_buffer_dir` (the system temp directory when unset) beyond that.
Plan for that much scratch space when pushing large files. A transfer that
is cut off mid-flight is discarded rather than committed, so an interrupted
upload never truncates an existing file.

**Known limits**, all of them shared with the WebDAV interface: files
cannot be appended to or partially updated (every write stores a new
version), moving between two channels is refused, and there are no symlinks
or real POSIX permissions — `chmod`, `chown` and `touch -t` are accepted
and ignored so clients like `rsync` do not abort. (Over WebDAV, a
modification time set with PROPPATCH is stored, see above.)

## Stores and file systems

A **store** is one channel of one backend (Telegram or Discord), under
a name of your choosing. A **file system** is what you see
as a top-level directory over WebDAV and SFTP: it has one *primary*
store and any number of *mirror* stores, and the same store can play
either role. Swapping primary and mirror is a config change.

The [config generator](https://xyvran.github.io/tgdcfs/config-generator/)
writes this file in the browser, with the same validation rules the
loader applies; nothing you type leaves the page. The
[getting-started guide](https://xyvran.github.io/tgdcfs/getting-started/)
walks through the bots and channels it asks for.

```yaml
backends:
  telegram:
    api_id: 12345
    api_hash: "..."
    bot:
      session_file: bot.session
      tokens: ["..."]
    delete_messages_on_remove: false

stores:
  tg-main:  {backend: telegram, channel: "-1001234567890"}
  tg-spare: {backend: telegram, channel: "-1009876543210"}

filesystems:
  media:
    primary: tg-main
    mirrors: [tg-spare]
    mode: auto           # auto (default) | forward | reupload
    sync: inline         # inline | background | tee; default: background when a mirror re-uploads
    strict: false        # true: an upload fails when mirroring fails
    metadata:
      type: pinned_message   # or github_repo / gitlab_repo; several: see "Metadata redundancy"

tgdcfs:
  users: {...}
  jwt: {...}
  server: {host: 0.0.0.0, port: 1900}
```

The tgfs layout (`telegram.private_file_channel`, `tgfs.metadata` keyed
by channel id, `telegram.redundancy`) is still accepted and translated
on load, so a tgfs `config.yaml` works unchanged. The two layouts cannot
be mixed in one file.

Rules the loader enforces: every store a file system names exists; a
store is the primary of at most one file system; a file system does not
mirror into its own primary; a store that is the primary of one file
system is not a mirror of another unless that file system sets
`allow_shared_store: true` (two trees writing into one channel invites
id confusion); `strict: true` requires `sync: inline`.

The manager API describes the result: `GET /api/stores` lists the stores
with their backend, key and capabilities, `GET /api/filesystems` the
file systems with their primary, mirrors and mirroring settings.

## Discord backend

Discord channels can be stores too, as primaries or as mirrors. A
Discord store partitions files into attachments of
`max_file_size_bytes` (see the limits below), sends descriptors that
exceed a bot's 2000 characters as a small JSON attachment, and streams
downloads from the CDN with HTTP range requests.

Because a Discord part is small, a replica lists many of them: a 10 GB
file mirrored to Discord has over a thousand part ids in its descriptor.
A Telegram store therefore moves a descriptor longer than Telegram's 4096
characters into a small `overflow.json` document as well; the text
message keeps its id (the metadata refers to it) and points at the
document, and reads resolve the pointer. A superseded document is deleted
when the descriptor is edited again.

Several bot tokens share the work round-robin. A Discord bot may edit
its own messages only, so an edit of a descriptor or a replaced
attachment is always made by the bot that sent the message: the store
remembers who sent what and looks the sender of an older message up
once. A message whose sender was removed from `bot_tokens` cannot be
edited by anyone and is replaced by a fresh one on its next change.

Discord temporarily bans an address that keeps running into rate
limits, and every request made during the ban prolongs it. When a
request or a login gets that answer, tgdcfs stops sending to Discord
until the ban has passed (the `Retry-After` of the answer, otherwise one
minute, doubling up to an hour) instead of retrying. A Discord store
that only mirrors a file system does not hold up the start either: if
the bots cannot log in, the server starts without them, reads go to the
other stores, and the login is retried in the background.

```yaml
backends:
  discord:
    bot_tokens: ["..."]            # one or more bots, used round-robin
    max_file_size_bytes: 10000000  # per attachment; raise to match the server
    delete_messages_on_remove: false
    # upload_max_retries: 10
    # upload_retry_interval: 5
    # max_concurrent_uploads: 3     # parts in flight; default: one per bot, at least 3
    # max_concurrent_downloads: 3
    # max_concurrent_requests: 8    # API requests in flight, all bots together

stores:
  dc-main: {backend: discord, channel: "123456789012345678"}

filesystems:
  notes:
    primary: dc-main
    mirrors: [tg-spare]            # a Telegram mirror of a Discord primary works
    metadata: {type: github_repo, github_repo: {...}}
```

Setting up the bot: create an application at
https://discord.com/developers/applications, add a bot, enable the
*Message Content* intent, and invite it to your server with *View
Channel*, *Send Messages*, *Manage Messages*, *Read Message History*,
*Attach Files* and *Pin Messages* on the channels you use as stores.
The channel id is the numeric id from *Copy Channel ID* (developer
mode).

Limits that shape a Discord store (as of September 2026):

* A bot may attach 20 MB per file on an unboosted server (10 MB before
  August 2026), 50 MB at boost level 2 and 100 MB at level 3. The
  default `max_file_size_bytes` is a conservative 10 MB; a value above
  the server's limit makes every upload fail.
* Roughly one message per second per channel is the practical send
  rate, so about 30 GB per hour per channel at 10 MB parts. Discord is
  a fine mirror for the valuable part of a library and a slow home for
  bulk media.
* Attachment URLs are signed and expire after about a day; TGDCFS
  fetches the message before every download, so this is invisible.
* Messages older than 14 days cannot be bulk deleted; they are deleted
  one by one, which is slow for large removals.
* There is no server-side copy: mirroring *into* a Discord store always
  re-uploads the bytes, and a Discord primary cannot be mirrored into
  Telegram by forwarding either.
* Mirroring a Telegram primary *into* Discord re-partitions every
  version into Discord-sized messages (a replica, see Mirroring) and
  re-uploads the bytes. Such a file system defaults to
  `sync: background` so uploads do not wait for it.
* `pinned_message` metadata must fit one attachment; use
  `github_repo` metadata for anything but small trees on a Discord
  primary.

Storing large volumes of data through a bot is not what Discord is
for, and a bot or server can be terminated. Treat a Discord primary as
something that is mirrored elsewhere.

## Mirroring

Telegram channels can be banned or deleted, taking every stored file with
them. With mirror stores configured, TGDCFS keeps a full copy of everything
in each of them:

* **Copies are server-side where possible.** Between two Telegram stores
  new uploads are copied via message forwarding — no re-upload, one API
  call per file part. Where a server-side copy is impossible (a channel
  with "Restrict saving content", or a mirror on another backend) the
  bytes are streamed down and up again. `mode: auto` picks the cheap
  path and falls back; `forward` insists on the server-side copy;
  `reupload` never asks for one.
* **Mirrors with smaller messages get replicas.** A store whose messages
  can hold the primary's parts receives an aligned copy, one message per
  part. A store whose messages are smaller (a Discord mirror of a
  Telegram primary: 2 GiB parts, 10 MB messages) receives a *replica*:
  the whole version streamed through the mirror, which cuts it its own
  way. Reads use whichever copy is available, switching layouts at the
  byte where the previous one stopped.
* **Slow mirrors run in the background.** With `sync: background` a
  write records the primary copy only and queues the file; a worker per
  file system copies it to the mirrors afterwards and commits the result
  into the descriptor. The queue lives in `replication_queue.json` in
  the data directory, so nothing is lost on a restart; failed items back
  off and retry. `GET /api/replication/queue` shows what is pending,
  `POST /api/replication/retry` retries failed items now, and
  `GET /api/replication/throttle` shows how fast each bot may work for
  the background (see [Transfer performance](#transfer-performance)). When `sync`
  is not set, a file system with a mirror that has to re-upload (a
  Discord store on either side, another backend, `mode: reupload`)
  runs in the background and Telegram-to-Telegram forwarding inline;
  a client would otherwise time out waiting for a large upload to pass
  through the mirror a second time. `strict: true` keeps `inline`. An
  explicit `sync: inline` or `strict: true` over such a mirror is
  accepted, and the server logs a warning at startup that names the
  mirrors every write will wait for.
* **Tee: every store at once, no read-back.** With `sync: tee` a mirror
  that has to re-upload is fed from the upload stream itself: every
  byte the primary store takes from the client is also handed to a
  bounded buffer per such mirror, whose upload runs at the same time.
  Nothing is read back from the primary and nothing is written to the
  cache; a Telegram primary with a Discord mirror uploads to both at
  once, each with all of its bots (Discord sends one part per bot, see
  `max_concurrent_uploads`; a Telegram stream goes part by part, one
  bot per part). The mirror's copy is a replica in its own layout.
  Mirrors that can be copied server-side (Telegram to Telegram) are
  still forwarded inline after the upload. The price: the write lasts
  as long as the slowest store takes, and a rate limit on either side
  slows the client directly. `tgdcfs.transfer.tee_buffer_mb` (default
  64) is the buffer per mirror; a full buffer makes the primary's next
  read wait. A mirror that fails mid-stream is dropped from the tee, the
  upload finishes without it, and the file goes to the replication
  queue for that store; a failing primary fails the write as before.
  `tee` cannot be combined with `strict: true` or `write_ack: cache`.
* **Reads fail over automatically.** If a part (or the whole primary
  store) becomes unavailable, downloads are served from a mirror.
* **File descriptors are mirrored too**, and in `pinned_message` metadata
  mode a pinned copy of the metadata blob is maintained in every mirror,
  so a mirror store is self-sufficient.
* **Promotion is a config change.** Every descriptor and version written
  by TGDCFS records which store its ids belong to. When the primary is
  lost, make the mirror the `primary` and the old primary a mirror (or
  drop it): versions the new primary holds, aligned or as replicas, are
  served from it, versions it never received stay readable from the old
  store, and new uploads go to the new primary. The backfill task then
  copies the versions the new primary lacks into it and re-mirrors
  everything. Metadata written by tgfs carries no store information and
  is assumed to belong to the configured primary, so run the backfill
  task once under TGDCFS before relying on a swap. The runbook below has
  the steps.
* **Pre-existing files are covered by the backfill task**
  (`POST /api/redundancy/backfill/<filesystem>`, progress via the
  regular `/api/tasks` endpoints; add `?verify=true` to also re-mirror
  copies that were manually deleted).
  `GET /api/replication/progress` shows each running backfill and
  replication worker in files and bytes (done/total) together with the
  copy in flight: file, version, store and source part k/n; the backfill
  logs the same every 30 seconds. It mirrors the current version of
  each file; older versions only with
  `tgdcfs.transfer.background.mirror_old_versions: true`. Between Telegram stores backfill
  forwards server-side as well, so mirroring a multi-terabyte library
  costs API calls, not bandwidth.
  A run is kept in `backfill_state.json` in the data directory: after a
  restart it resumes on its own, without reading every descriptor again
  and skipping the files it finished (add `?rescan=true` to start over).
  A file that fails is tried again after the others, up to four times
  with a backoff from one minute; `GET /api/redundancy/backfill` lists
  the unfinished runs with their failed files. One run per file system
  at a time: a second request gets 409.
* **Works with encryption**: mirrors receive the ciphertext messages
  including the inline header, so files remain decryptable from a mirror
  alone.

Requirements: the bot(s) must be admin in every mirror channel. With
`strict: false` (default) a failing mirror never fails the upload; gaps
are logged and can be closed by re-running the backfill task.

When redundancy matters to you, prefer the `github_repo` metadata type:
the directory tree then survives even the loss of *all* stores. With
`pinned_message` metadata a mirror only holds a pinned copy when the
metadata blob fits one of its messages; a Discord mirror of a large
Telegram tree does not, and promotion to it then needs `github_repo`.

**Promotion runbook.** The primary store of `media` is gone (banned,
deleted) and `tg-spare` is its mirror:

1. Stop TGDCFS. Reads were already failing over to the mirror; writes
   need the new primary.
2. In `config.yaml` swap the roles: `primary: tg-spare`, and either keep
   the old store in `mirrors` (if it may come back) or remove it.
3. Start TGDCFS. Every file whose descriptor or versions live in the old
   store is re-expressed against the new primary on first access.
4. Run `POST /api/redundancy/backfill/media`. It copies versions the new
   primary never received into it (when the old store is still
   reachable and configured), mirrors everything into the remaining
   mirrors and rewrites the descriptors. `versions_promoted` in the
   report counts the copies made into the primary.
5. Add a fresh mirror store and run the backfill again to restore
   redundancy.

Verify with `GET /api/filesystems` (primary, mirrors) and
`GET /api/replication/queue` (nothing pending).

**Metadata keys.** Mirror entries in the metadata are keyed by the
store's key, `<backend prefix>:<channel id as configured>`, for example
`tg:-1001234567890`. Entries written by tgfs carry the bare channel id;
they are read as Telegram keys and written back with the prefix. Store
*names* never reach the metadata, so a store can be renamed freely.

## Metadata redundancy

The directory tree can be kept by several metadata backends at once, so
losing one of them (a revoked token, a deleted repository, a GitHub
outage, a lost pinned message) does not take the file system down.
Design notes: `docs/design/metadata-redundancy.md`.

```yaml
filesystems:
  media:
    primary: tg-main
    metadata:
      backends:
        pin: {type: pinned_message}
        gh:  {type: github_repo, github_repo: {repo: user/meta, commit: main, access_token: ...}}
        gl:
          type: gitlab_repo
          gitlab_repo:
            project: user/meta          # path or numeric id
            branch: main                # created from the default branch if missing
            access_token: ...           # scope: api
            url: https://gitlab.com     # default; a self-hosted instance works too
            ssl_verify: true            # default; false or a CA bundle path
      redundancy: triple                # single (default) | mirror | triple
      writer: gh                        # default: the first backend
      flush_interval_seconds: 5         # default 5
      health_interval_seconds: 30       # default 30
      auto_promote: true                # default true
```

* **One writer, replicas.** Every operation goes to the writer as
  before. The replicas receive the whole tree as a snapshot, at most
  `flush_interval_seconds` later (a bulk upload is one replica write,
  not one per file). A generation counter is stored with every copy, so
  a replica that is behind is always detected.
* **Fastest newest copy.** At startup every backend is asked for its
  generation in parallel and the tree is loaded from the fastest backend
  that holds the newest one. Backends that are behind are caught up.
* **Automatic promotion.** When the writer fails a write (or, for
  `github_repo`, two health checks in a row), the replica that is most
  up to date takes over for the running process. The old writer is
  caught up once it answers again; after a restart the configured
  writer is used again. Set `auto_promote: false` to fail writes
  instead.
* **Nothing unseen is overwritten.** A backend that was unreachable at
  startup, or that was the writer when it failed, may hold changes no
  other backend has. Its tree is read before it is caught up. If it is
  newer and nothing was written since the start, it is taken over.
  Otherwise the current tree stays, and if the other one lists files the
  current one lacks (written during an outage, or deleted since), it is
  saved as JSON in `metadata-conflicts/` in the data directory, with a
  warning in the log. If saving fails, the backend is left as it is.
* **Health.** Every `health_interval_seconds` each backend is probed and
  replicas that are behind are repaired. `GET /api/filesystems` lists
  the state of each backend in `metadata_replication` (role,
  generation, latency, last error); the mini app shows it in the
  replication dialog.
* Only one `pinned_message` backend per file system, and every git
  repository can be used once.
* The short form `metadata: {type: ..., ...}` keeps working unchanged.

**Per folder.** `routes` puts folders on their own backend group. The
first backend of a route is its writer, the longest matching path wins,
and `redundancy` is the minimum per route:

```yaml
    metadata:
      backends:
        gh:   {type: github_repo, github_repo: {...}}
        pin:  {type: pinned_message}
        gl:   {type: gitlab_repo, gitlab_repo: {...}}
        gh2:  {type: github_repo, github_repo: {...}}   # a second repository
        gl2:  {type: gitlab_repo, gitlab_repo: {...}}
      redundancy: mirror
      routes:
        "/":        [gh, pin]
        "/Privat":  [gl, gh2, gl2]
```

Every backend belongs to exactly one route and a `/` route is required.
A route's folder, and every folder above it, cannot be moved, renamed or
deleted (error 19, HTTP 403). An existing folder is handed over to a new
route on the first start; moving files between routes moves their
references, not their data.

Limitations: git backends store a file reference only as
`<name>.<descriptor id>`, without the per-file mirror list a
`pinned_message` tree keeps, so a promoted git replica resolves files
through the primary store. `gitlab_repo` stores no folder dates.

## Several instances

Several instances can serve the same file system from different places. An
instance used to read the directory tree only at startup, so changes made
by another one needed a restart to show up. With `github_repo` metadata it
can follow them while it runs. The instances do not have to reach each
other; the metadata repo is all they share.

> **Only one instance may write.** Writing from several instances at once is
> planned but not safe yet. Give the others `readonly` users only.

On the instance that writes:

```yaml
    metadata:
      type: github_repo
      github_repo: {...}
      announce_changes: true      # default false
```

On every instance that follows it:

```yaml
    metadata:
      type: github_repo
      github_repo: {...}          # the same repo and branch
      watch:                      # or just: watch: true
        interval_seconds: 10      # default 10, at least 2
        webhook:                  # optional
          url: http://127.0.0.1:8099/
          headers: {Authorization: Bearer secret}
          quiet_seconds: 5        # wait for further changes; default 5
          on_start: true          # report a "full" change after a start; default true
```

* **`watch`** asks GitHub every few seconds whether the branch moved. As
  long as it did not, that is one small request which does not count
  against the rate limit. Otherwise the repo tree is read once and the
  difference is applied to the running tree; everything cached for
  unchanged files stays.
* **`announce_changes`** is needed because overwriting a file leaves no
  trace in the repo, and a WebDAV upload creates an empty file first and
  then overwrites it. Without it followers can get stuck on the empty or
  the old content. Overwritten files are collected for a few seconds and
  marked in one extra commit.
* `watch` needs a single `github_repo` backend. The writing instance may
  use several metadata backends (see above) as long as a `github_repo` is
  the writer; the followers then get just that one.
* `GET /api/filesystems` shows the state in `metadata_watch`: last check,
  last change, last error.

**Webhook.** WebDAV cannot tell a client that something changed, so a mount
or a media server has to be told another way. After changes were found, the
webhook gets a POST like this (paths as WebDAV clients see them):

```json
{"event": "changed", "filesystem": "media", "revision": "3f2a...",
 "sent_at": "2026-12-30T10:00:00+00:00", "full": false,
 "folders": ["/media/Films", "/media/Films/Heat (1995)"],
 "added": ["/media/Films/Heat (1995)/Heat.mkv"],
 "removed": [], "modified": [], "truncated": false}
```

`folders` lists the folders to read again, parents first. `full: true` means
that anything may have changed; it is sent after every start, so **a
receiver must not restart tgdcfs**. At most 1000 files are listed
(`truncated`), the folders are always complete. A call that is not answered
with 2xx is repeated. A file still being uploaded is reported when it
appears and again when it is complete.

`scripts/change_webhook_receiver.py` is a receiver for an rclone mount: it
refreshes just those folders (`vfs/refresh`) and then runs a command of
your choice, such as a library scan.

Design notes: `docs/design/multi-instance.md`.

## Local cache

The local cache is an optional directory on the data volume, off by
default. With it on, three things change, each with its own switch:

* **Uploads are staged for the mirrors.** A PUT still streams to the
  primary store, but the bytes are also written to the cache as they
  pass. A mirror that has to re-upload (Discord, another backend,
  `mode: reupload`) then reads them from disk instead of downloading the
  file from the primary again, and mirrors that already had to
  re-upload in the background do so with the network cost of one
  upload, not one download plus one upload per mirror.
* **Repeated reads come from disk** (`keep_for_reads`). Entries stay
  after replication, and downloads fill the cache block by block, so a
  second read of the same version, a video seek or an SFTP client
  walking a file in small reads no longer goes to the store. A read
  through the cache serves what is there and fetches only the missing
  blocks; a disk error simply bypasses the cache.
* **Write-back uploads** (`write_ack: cache` per file system) answer the
  client once the bytes are in the cache and move them into the primary
  and every mirror afterwards, all at the same time. See below before
  turning this on.

```yaml
tgdcfs:
  cache:
    enabled: true
    dir: cache               # relative paths land in the data directory
    max_size_mb: 20480       # total budget, 0 = unlimited
    max_files: 0             # cached versions, 0 = unlimited
    max_file_size_mb: 4096   # larger versions are not staged whole; reads still cache per block
    block_kb: 4096           # unit the read cache fills and serves, min 64
    stage_uploads: true      # write incoming uploads to the cache for the mirrors (not with sync: tee)
    keep_for_reads: true     # keep entries after replication and fill them from downloads
    min_free_mb: 1024        # headroom left on the disk for everything else, 0 = off
    max_age_hours: 0         # drop entries unread for this long, 0 = never
    target_fill_percent: 90  # the sweep evicts down to this share of max_size_mb
```

**Sizing.** `max_size_mb` is a hard ceiling for the bytes in the
directory; `max_files` bounds the count of cached versions and
`max_file_size_mb` the largest version that is staged whole (an upload,
or a mirror download that fills the cache on the way). A staged upload
is charged its full size the moment it is admitted, a read-cache entry
is charged the blocks it holds, and every block claims its bytes before
it is written, so the sum never exceeds the budget.

**Reads are admitted per block.** A read-cache entry costs nothing
until a block lands, so a version above `max_file_size_mb`, or larger
than the whole budget, is still cached for the blocks a reader actually
touches: a few seeks into a 500 GB file leave a few blocks on disk, not
a refusal. The data file is sparse at the version's full size (`ls -l`
shows it, `du` and the budget count the blocks present), so the cache
directory needs a file system with sparse files, which every Docker
volume on ext4, xfs or btrfs is. Eviction is still per version: when
such an entry is the oldest, all of its blocks go at once. Eviction is least-recently-used over the
entries no mirror is waiting for; an entry a mirror still needs is
*pinned* and never evicted, so the budget has to hold the uploads that
are still in flight to their mirrors on top of what you want to keep
for reads. When the room cannot be made, a new version is not cached, a
read fill stops caching and continues from the stores, and an upload
the cache cannot take is mirrored the old way. Pins survive a restart.
Entries are sparse files: `ls -l` shows a version's full size, `du`
shows what is on disk, and the budget counts the latter. In Docker,
`dir` resolves inside the mounted data directory, next to
`config.yaml`, so the volume has to have the room.

**Disk headroom.** The cache shares its disk with the metadata, the
replication queue, the Telegram session and the SFTP spool, none of
which enjoy a full disk. `min_free_mb` (default 1 GiB) is the room the
cache leaves them: an entry that would eat into it is evicted for or
refused exactly like one over the budget, before any byte is written,
so a write-back upload falls back to write-through instead of failing
half-way. A disk error that still happens (another process filled the
disk) drops the entry concerned and the transfer goes on; such
warnings are logged at most once a minute.

**Background sweep.** Eviction on demand keeps the budget, but nothing
else moves on its own, so a sweep runs every 15 minutes and once at
start. It removes orphaned files, releases pins that nobody will
release any more (a day old with nothing queued for their file system,
after a crash or a lost queue file; a mirror that still wants the
version downloads it from the primary), drops entries unread for
`max_age_hours` (off by default), and evicts, oldest first, down to
`target_fill_percent` of the budget and to `min_free_mb` on the disk,
so the next upload finds its room ready instead of making it first.
`GET /api/cache` reports the free disk space and the last sweep.

**Ciphertext.** With at-rest encryption on, the cache holds exactly
what the stores hold: ciphertext. Nothing in the cache directory is
readable without the passphrase.

### Write-back uploads

By default (`write_ack: primary`) a PUT lasts as long as the upload to
the primary store, and the client's 201 means the primary has the
bytes. With `write_ack: cache` the PUT lands in the cache, the client
is answered as soon as the body is on the local disk, and a
distribution worker uploads the version from the cache file into the
primary and, concurrently, into every mirror that re-uploads. Mirrors
that forward server-side wait for the primary's message ids as before.

```yaml
filesystems:
  media:
    primary: tg-main
    mirrors: [dc-mirror]
    write_ack: cache         # primary (default) | cache; needs tgdcfs.cache.enabled
```

What it buys: the client's upload runs at the speed of the link to the
tgdcfs host, a FloodWait or a Discord rate limit never stalls a client,
and primary and mirrors fill in parallel from one local file. Together
with `transfer.upload_parts_in_flight` the Telegram store can push
several parts of one version at once, which the streaming path cannot
do because a stream is read once, front to back.

What it costs: **between the client's 201 and the primary's copy the
bytes exist only on this instance's disk.** The version is recorded in
the metadata as *pending* (size and date, no message ids yet). The
instance that holds the cache serves it to readers at once; every other
reader of the channel (a second tgdcfs instance, tgsaver, the mini app's
import) sees the previous version until distribution completes. On a
restart, pending versions resume from the cache file. If the cache file
is gone (disk lost, directory cleared), the version cannot be
materialised any more: it is dropped, the file falls back to its
previous version, the loss is logged at error level and shows up as a
failed distribution task in the task list.

Leave it off when the client's confirmation has to mean "it is in
Telegram" (backup jobs), when the data directory is not on persistent
storage, or when the disk cannot hold the uploads that are waiting for
distribution. It is refused with `strict: true`, which promises the
mirror copy at the time of the answer, and when the cache is disabled.
An upload the cache cannot take (over budget, above `max_file_size_mb`)
falls back to the write-through path for that upload.

### Parallel reads

A version that is complete in more than one store can be read from all
of them at once. With `read_parallel: true` a download above
`parallel_download_threshold_mb` is cut into pieces of
`download_piece_size_kb`, and every readable store runs a few workers
that take the next piece not yet claimed, so a fast store simply takes
more pieces than a slow one. Output stays in order through a reorder
window of `transfer.read_parallel_window` pieces, which also bounds the
memory one download can hold. A piece that fails on one store is
fetched from another; a store that fails twice in a row is benched for
the rest of the read. The read fails only when no store can serve a
piece.

```yaml
filesystems:
  media:
    primary: tg-main
    mirrors: [tg-spare, dc-mirror]
    read_parallel: true
    read_sources: [tg-main, tg-spare]   # optional; default: every store with a complete copy
```

`read_sources` limits the participants to the named stores of the file
system, useful to keep a small Discord mirror out of bulk downloads or
to spare a store's rate limit. A store without a complete copy of the
version never takes part; a version complete in only one store is read
as before. Small reads stay on one store.

### Manager API and web frontend

* `GET /api/cache` reports budget, entries, pinned bytes and the hit
  ratio; `POST /api/cache/evict` drops every entry no mirror is waiting
  for. Both answer 400 while the cache is off.
* `GET /api/filesystems` includes `write_ack`, `read_parallel` and
  `read_sources` per file system.
* The config generator has a "Local Cache (Optional)" section and, per
  file system, the write acknowledgement and parallel-read settings.
  The mini app's "Mirrors and replication" dialog shows the cache and
  offers "Drop unpinned entries".
* The config generator offers "Tee" in the Sync dropdown, the tee buffer
  under Transfer, and a switch for the Telegram backend like the one for
  Discord, so a Discord-only config leaves the Telegram block out.

## At-rest encryption

When ``encryption.enabled: true`` is set in ``config.yaml``, every byte
TGDCFS uploads to Telegram is encrypted client-side. The Telegram channel and
the metadata repository never see plaintext.

* **Cipher:** AES-256-GCM in 64 KiB chunks, each with its own nonce + auth tag.
  Random-access decryption (HTTP Range requests, video streaming) keeps working.
* **Keys:** the master key is derived from a passphrase via Argon2id at startup.
  Per-file keys are derived via HKDF-SHA256 from the master key and a 32-byte
  random salt stored in the file header.
* **Header:** each encrypted file starts with a self-describing 60-byte header
  embedded *inline* in the first Telegram message, so a file can be decrypted
  from the channel even if the TGDCFS metadata store is lost.
* **Tamper detection:** every chunk has its own GCM tag plus an HMAC on the
  header, so flipped bits or chunk reordering are caught before plaintext is
  returned.
* **Optional name obfuscation:** with ``encrypt_names: true`` the Telegram
  document name of every new upload (and the pinned metadata blob) is
  replaced with an AES-GCM ciphertext token. The plaintext names stay
  inside the (already encrypted) metadata, so WebDAV and the manager UI
  are unaffected. Only new uploads are obfuscated; pre-existing files keep
  their original document name in Telegram. With ``github_repo`` metadata
  the directory and file names in the repository paths are encrypted the
  same way, and so are the names in its commit messages. Commits made by
  earlier versions named the plaintext file and directory; that history
  stays readable in the repository until it is rewritten or the repository
  is replaced.

Set up:

```yaml
tgdcfs:
  encryption:
    enabled: true
    encrypt_names: true  # optional, hide file/dir names from channel observers
    passphrase_env: TGDCFS_MASTER_PASSPHRASE
    master_salt_file: master.salt
    chunk_size: 65536
```

### Master salt

The Argon2 master salt is the value referenced by ``master_salt_file``. It is
**not** secret, but it is required to re-derive the master key from your
passphrase, so it must survive container/host rebuilds.

* **Auto-generated on first start.** If ``master_salt_file`` does not exist
  when TGDCFS boots, 16 random bytes are written there via
  ``secrets.token_bytes`` and the file is ``chmod 0600``'d. No manual step is
  required.
* **Path resolution.** The value is resolved relative to ``TGDCFS_DATA_DIR``
  (defaults to ``~/.tgdcfs``), so ``master_salt_file: master.salt`` lands at
  ``~/.tgdcfs/master.salt`` unless you override the data dir.
* **Manual creation (optional).** If you prefer to seed the salt yourself --
  e.g. to push it into a secret manager before the first start -- generate at
  least 8 bytes (16 recommended) and drop them at the configured path:

  ```bash
  mkdir -p ~/.tgdcfs
  head -c 16 /dev/urandom > ~/.tgdcfs/master.salt
  chmod 600 ~/.tgdcfs/master.salt
  ```

* **Back it up, never rotate it in place.** Losing the salt (or replacing it
  with fresh random bytes) makes every previously uploaded file unreadable,
  even with the correct passphrase. Back ``master.salt`` up alongside your
  passphrase and your metadata.

See ``demo-config.yaml`` for the full set of options.

### Master passphrase

The master passphrase is the only secret an attacker needs to decrypt
every file in your channel, so treat it like a long-lived database
credential: never commit it, never log it, and back it up to the same
place you keep your other production secrets.

TGDCFS reads the passphrase from exactly one of three sources, checked in
this order:

1. ``passphrase_env`` -- the name of an environment variable to read
   (recommended for container deployments)
2. ``passphrase_file`` -- a path to a file containing just the
   passphrase (recommended for systemd via ``LoadCredential=``)
3. ``passphrase`` -- the literal passphrase inlined in ``config.yaml``
   (development only; the value ends up on disk in cleartext)

The recipes below all assume the default ``passphrase_env:
TGDCFS_MASTER_PASSPHRASE`` from ``demo-config.yaml``. Replace the variable
name if you picked a different one.

**Generate a strong passphrase** (only needed once -- store the output
in your password manager):

```bash
# 32 random base64 characters; ~190 bits of entropy.
python -c "import secrets; print(secrets.token_urlsafe(24))"
```

**Docker / docker-compose.** Pass the variable through to the
container -- never hard-code it into the image:

```bash
docker run -e TGDCFS_MASTER_PASSPHRASE \
  -v ~/.tgdcfs:/home/tgdcfs/.tgdcfs \
  xyvran/tgdcfs
```

```yaml
# docker-compose.yml
services:
  tgdcfs:
    image: xyvran/tgdcfs
    environment:
      TGDCFS_MASTER_PASSPHRASE: ${TGDCFS_MASTER_PASSPHRASE}
    volumes:
      - ~/.tgdcfs:/home/tgdcfs/.tgdcfs
```

Keep the actual value in a ``.env`` file next to ``docker-compose.yml``
(and add ``.env`` to ``.gitignore``):

```
TGDCFS_MASTER_PASSPHRASE=your-long-random-passphrase-here
```

**systemd.** Prefer a credential file managed by systemd so the secret
is mode-0400 and only visible to the unit:

```ini
# /etc/systemd/system/tgdcfs.service
[Service]
LoadCredential=master_passphrase:/etc/tgdcfs/master.passphrase
Environment=TGDCFS_MASTER_PASSPHRASE_FILE=%d/master_passphrase
ExecStart=/usr/local/bin/tgdcfs
```

Then set ``passphrase_file: ${TGDCFS_MASTER_PASSPHRASE_FILE}`` in
``config.yaml`` (or read the variable in a wrapper script). Make sure
``/etc/tgdcfs/master.passphrase`` is ``chmod 0400`` and owned by
``root:root``.

**Plain shell / development.** Export it in your current shell only;
do **not** persist it in ``~/.bashrc`` or ``~/.zshrc``:

```bash
read -rs TGDCFS_MASTER_PASSPHRASE && export TGDCFS_MASTER_PASSPHRASE
poetry run python main.py
```

**Kubernetes.** Store the passphrase in a Secret and project it as an
env var:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: tgdcfs-master-passphrase
type: Opaque
stringData:
  passphrase: your-long-random-passphrase-here
---
apiVersion: apps/v1
kind: Deployment
spec:
  template:
    spec:
      containers:
        - name: tgdcfs
          image: xyvran/tgdcfs
          env:
            - name: TGDCFS_MASTER_PASSPHRASE
              valueFrom:
                secretKeyRef:
                  name: tgdcfs-master-passphrase
                  key: passphrase
```

**Operational notes.**

* **Never change the passphrase in place.** TGDCFS has no built-in key
  rotation: changing the passphrase makes every previously uploaded
  file unreadable. Decrypt everything to a staging location and
  re-upload under a fresh passphrase if you really need to rotate.
* **Pair with the master salt.** Backups MUST include both the
  passphrase and ``master.salt`` -- either one missing is equivalent
  to a total key loss.
* **Forgetting the passphrase is fatal.** There is no recovery
  mechanism (that's the entire point of the design). Keep a copy in
  your password manager.


## Transfer performance

Uploads and downloads are tuned through an optional `transfer` block. Every
value has a default matching the behaviour you get without the block, so
existing configurations keep working untouched.

```yaml
tgdcfs:
  transfer:
    upload_workers_small: 3
    upload_workers_big: 8
    upload_part_size_kb: 512      # must divide 512; Telegram caps it there
    download_piece_size_kb: 4096
    download_pieces_in_flight: 4
    parallel_download_threshold_mb: 10
    connection_pool_size: 1
    chunk_cache_mb: 0
    chunk_cache_readahead: 2
    chunk_cache_block_kb: 1024
    upload_parts_in_flight: 1
    read_parallel_window: 8
    tee_buffer_mb: 64
    background:
      start_rate: 2.0                 # requests/s per bot
      min_rate: 0.2
      max_rate: 6.0
      increase_step: 0.5
      increase_interval_seconds: 60
      foreground_cooldown_seconds: 30
      stall_timeout_seconds: 120
      stall_restarts: 3
      mirror_old_versions: false
```

**Downloads** are cut into pieces and several are fetched at once. Bytes
must be handed out in order, so a piece that arrives early waits its turn:
peak buffering per download is `download_piece_size_kb x
download_pieces_in_flight`, 16 MiB at the defaults. Raising either speeds
up a single large download and costs memory for every concurrent reader.

**More bots means more parallelism.** Pieces are handed to the configured
bot tokens round-robin, so each additional token is another connection a
single download can use. With one token, raise `connection_pool_size`
instead: one MTProto connection sends its requests one after another, so
extra connections are what let a single bot overlap transfers.

**The chunk cache** (`chunk_cache_mb`, off by default) keeps downloaded
blocks in memory. It pays off for readers that revisit bytes: seeking in a
video, and SFTP clients that walk a file in small reads. A read of a few
kilobytes pulls a whole `chunk_cache_block_kb` block, so a larger block
serves more of the reads that follow it and wastes more on readers that
jump around. `chunk_cache_readahead` additionally pulls that many blocks
past each request so the next sequential read is already in memory.

**Parallel parts and multi-source reads.** `upload_parts_in_flight` is
how many parts of one version the Telegram store uploads at once when
the source is a cache file (write-back uploads and distribution to the
mirrors; a streamed upload is always sequential). `read_parallel_window`
is the reorder window of a multi-source read. Both are described under
[Local cache](#local-cache). `tee_buffer_mb` is the buffer per mirror of
a `sync: tee` upload, described under [Mirroring](#mirroring).

**Rate limits.** More parallelism means more requests per second. Telegram
answers a flood with a wait, which TGDCFS honours; if uploads start logging
flood waits, lower `upload_workers_big` and `connection_pool_size` before
raising anything else.

**Background transfers** -- the backfill and the `sync: background`
replication queue -- are paced so they cannot run the bots into flood
waits. Every bot has its own budget, because each has its own limits:
every Telegram bot, the user account and every Discord bot, in either
direction of a mirror. A budget starts at `start_rate` requests per
second. A flood wait (Telegram) or a 429 (Discord) on that bot halves it,
never below `min_rate`, and blocks the bot for as long as the server
asked. Each `increase_interval_seconds` without one raises it by
`increase_step`, up to `max_rate`. Background requests go to the bot that
is free soonest, so a bot in cooldown is left alone while the others
work.

Foreground transfers (WebDAV, SFTP, the API) are never paced. While one
runs, and for `foreground_cooldown_seconds` after the last one ended,
every bot serves the background at `min_rate` only; afterwards the budgets
ramp up again from `start_rate`. Flood waits caused by foreground requests
still count against the bot's background budget.
`GET /api/replication/throttle` shows the current rate, block and flood
wait count of every bot.

A Telegram download that receives nothing for `stall_timeout_seconds` is
restarted at the byte it had reached, at most `stall_restarts` times
before it fails. A request can hang without ever failing, and a backfill
would otherwise wait on it forever. This applies to every download.

`mirror_old_versions` (default `false`) decides which versions the
backfill and the replication queue copy to the mirrors. By default only
the current version of each file is mirrored -- the newest one that is
still readable, which is what every read serves. Older versions keep the
copies they already have and stay readable from the primary. Set it to
`true` to mirror every version the descriptor still lists; on a mirror
that re-uploads (Discord) each old version costs as much as the current
one. Copying versions into a new primary after a promotion is not
affected and always covers every version.

`scripts/measure_transfer.py` shows what the piece-level parallelism is
worth against a simulated link, without needing a channel.

## Proxy

The optional top-level `proxy` block sends the outbound traffic of each
service through a proxy: Telegram (bots, the optional account and the extra
transfer connections), Discord (API, gateway and attachment downloads),
GitHub (the `github_repo` metadata backend) and GitLab (the `gitlab_repo`
metadata backend, key `gitlab`). Without the block every connection is
direct.

```yaml
proxy:
  default: socks5h://user:pass@proxy.example:1080   # every service without its own entry
  telegram: mtproto://mt.example:443?secret=dd0123456789abcdef0123456789abcdef
  discord: https://user@proxy.example:3129
  github: none                                      # direct, also with a default
```

A value is a URL `scheme://[user[:password]@]host:port`, `none` for a
direct connection, or a mapping when the password should not be in the
file or the proxy's certificate needs special handling:

```yaml
proxy:
  discord:
    url: https://user@proxy.example:3129
    password_env: TGDCFS_PROXY_PASSWORD   # or password / password_file
    ca_file: /etc/tgdcfs/proxy-ca.pem     # https only: a private CA for the proxy
    verify: true                          # https only: false for tests (logged as a warning)
```

| Scheme    | Telegram (Telethon) | Telegram (Pyrofork) | Discord | GitHub, GitLab |
|-----------|:-------------------:|:-------------------:|:-------:|:--------------:|
| `socks5`  | yes                 | yes                 | yes     | yes    |
| `socks5h` | yes                 | yes                 | yes     | yes    |
| `socks4`  | yes                 | yes                 | yes     | yes    |
| `http`    | yes                 | yes                 | yes     | yes    |
| `https`   | yes                 | no                  | yes     | yes    |
| `mtproto` | yes                 | no                  | -       | -      |

* `socks5h` lets the proxy resolve host names, `socks5` resolves them
  locally. Telegram is reached by IP address, so both behave the same there.
* `https` means TLS to the proxy itself (HTTP CONNECT over TLS). The
  proxy's certificate is checked against the system trust store, or
  `ca_file`; the TLS of the service behind it is checked as always.
* `mtproto` is Telegram's own MTProxy and only valid under
  `proxy.telegram`. The secret is hex or base64; plain secrets and `dd`
  secrets (randomized padding) work. Fake-TLS secrets (starting with `ee`)
  are not supported and rejected at startup. A link as Telegram hands it
  out (`https://t.me/proxy?server=...&port=...&secret=...` or
  `tg://proxy?...`) can be pasted as the value, and the secret can come
  from `secret_env` or `secret_file`. MTProxy servers are often slower
  than a direct connection.
* `https` and `mtproto` for Telegram need `lib: telethon` (the default).
  With `lib: pyrogram` the config is rejected at startup.
* The proxy settings are checked at startup, before any connection is
  made. The log names the proxy of each service with the password masked
  (`Discord: using proxy https://user:***@proxy.example:3129`), and a
  login that fails through a proxy says so.
* There is no fallback to a direct connection when the proxy is down.
* `HTTPS_PROXY`, `ALL_PROXY` and similar environment variables are not
  used; only the `proxy` block counts.

### Proxy on the Docker host

Inside a container `127.0.0.1` and `localhost` are the container itself, so
a proxy that runs on the Docker host is refused there (`Errno 111`), even
though `curl` on the host reaches it. Use `host.docker.internal` instead:

```yaml
proxy:
  default: socks5h://host.docker.internal:1080
```

On Linux that name does not exist by default (`Errno -2`) and has to be added:

```bash
docker run --add-host=host.docker.internal:host-gateway \
  -v ~/.tgdcfs:/home/tgdcfs/.tgdcfs \
  -p 1900:1900 \
  xyvran/tgdcfs
```

```yaml
# docker-compose.yml
services:
  tgdcfs:
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

The proxy must listen on an address the container can reach, usually that of
the Docker bridge (`ip addr show docker0`, often `172.17.0.1`), and not only
on `127.0.0.1`; a host firewall has to allow the port from the Docker
network. Avoid `0.0.0.0` for a proxy without a password: anyone who can
reach the host could use it.

Alternatively run the container with `--network host`. Then `127.0.0.1` is
the host, and `-p` is not needed.

## Large folders

A folder listing (WebDAV `PROPFIND`, SFTP `ls`) shows the size and dates of
every file. The directory tree in the metadata only knows the names; size
and dates are in each file's descriptor message in the store. Listing a
folder of 10,000 files therefore reads 10,000 descriptors and checks that
the content messages of each one still exist: about 20,000 messages, which
on Telegram means hundreds of requests and on Discord one request per
message. Clients give up long before that.

The optional `listing` block makes this cheaper. Without it nothing changes.

```yaml
tgdcfs:
  listing:
    stat_in_metadata: false    # true: keep size and dates in the metadata
    validate_on_list: true     # false: check the content messages on read only
    message_cache_size: 1024   # messages kept in memory per channel
```

**`stat_in_metadata: true`** keeps each file's size and dates next to its
entry in the metadata, so a listing reads no descriptor at all:

* `pinned_message`: in `metadata.json`, as a `stat` field on each file.
* `github_repo`: in one `.tgdcfsstats.json` per folder, next to the file
  entries, keyed by descriptor message id. It is read on the folder's
  first listing after a start.

Nothing has to be prepared. A file whose values are not stored yet is read
from its descriptor on the first listing, and the values are written back
in the background: after 5 seconds without new values, at least once a
minute during a long listing, and on shutdown. A client that gives up on a
huge folder does not lose that work: the descriptor reads it started run to
the end, and the next attempt finds their results. An upload, overwrite or
copy stores the new values right away, so a folder that is being filled
(a bulk upload of thousands of files) lists without reading anything back.
Values that replace stored ones are written within seconds; values of new
files go with the next regular write, at most a minute later.

Keep in mind:

* **Every instance that writes must support it.** An older tgdcfs or tgfs
  that overwrites a file leaves the stored size unchanged, and listings
  keep showing the old one. Instances that only read are fine; tgfs ignores
  the extra fields. tgfs logs an "Invalid name format" warning for each
  `.tgdcfsstats.json` it finds in a `github_repo` metadata repository.
* **The metadata grows** by about 70 bytes per file. With
  `pinned_message` on a Discord primary the whole `metadata.json` has to
  fit one attachment; a tree of very many files can outgrow it there.
* **Sizes and dates go into the metadata store.** With encryption on, they
  are the plaintext sizes; for a public `github_repo` repository that is
  more than the file names alone give away.
* With `github_repo`, writing the values is a commit (`Update file stats of
  N folder(s)`). Folder dates come from the git history and ignore these
  commits, so a listing does not make a folder look changed.
* Turning the option off again removes the stored values bit by bit: the
  stats file of a folder goes on the next write in that folder
  (`github_repo`), all values go on the next write anywhere
  (`pinned_message`).

**`validate_on_list: false`** skips the check of the content messages while
listing and halves the reads. The sizes are the ones the descriptor recorded
when the file was written. A file whose messages were deleted in the channel
by hand is then listed with its old size and fails on download, instead of
showing up with 0 bytes.

**`message_cache_size`** is how many messages are kept in memory per
channel (default 1024). A folder with more files than that evicts its own
descriptors during the listing, so the next listing reads all of them
again. Descriptor messages are small; 50,000 entries cost a few tens of
megabytes.

## Web frontend

The Next.js app in `tgdcfs-gh-pages/` is published at
<https://xyvran.github.io/tgdcfs/> and as the `xyvran/tgdcfs-fe` image.
It has:

* the [config generator](https://xyvran.github.io/tgdcfs/config-generator/)
  for the stores and file systems layout described above: Telegram and
  Discord backends, any number of stores, primary and mirror stores per
  file system with copy mode, sync and strictness, metadata as pinned
  message or GitHub repository, and the WebDAV, SFTP and manager
  settings. The YAML is generated on the fly and can be copied or
  downloaded as `config.yaml`. Tokens and passphrases stay in the
  browser.
* the [getting-started guide](https://xyvran.github.io/tgdcfs/getting-started/)
  for creating the Telegram app and bots, the Discord bot and the
  channels.
* the Telegram Mini App with a file explorer, background tasks and a
  "Mirrors and replication" view (queue, retry, backfill), served by the
  manager.

A push to `master` deploys the site through the "Deploy Next.js to
GitHub Pages" workflow; the image is built by the Docker workflows.

## Development

Install the dependencies:
```bash
poetry install
```

Run the app:
```bash
poetry run python main.py
```

Typecheck && lint:
```bash
make mypy
make ruff
```

Before committing and pushing, run the following command to install git hooks:
```bash
pre-commit install
```

### Releases

Changes are recorded in [CHANGELOG.md](CHANGELOG.md) under `[Unreleased]`, in
the same commit as the change. Versions follow [SemVer](https://semver.org/);
every release is a tag `vX.Y.Z` with a
[GitHub release](https://github.com/Xyvran/tgdcfs/releases), and the Docker
images carry `X.Y.Z` and `X.Y` next to the commit tag:

```bash
docker pull xyvran/tgdcfs:0.6.1   # one release
docker pull xyvran/tgdcfs:0.6     # newest patch release of 0.6
```

To cut a release on `master`:

1. Rename `[Unreleased]` to `[X.Y.Z] - YYYY-MM-DD`, add an empty
   `[Unreleased]` above it and update the compare links at the bottom.
2. Set `version` in `pyproject.toml` to `X.Y.Z` and commit both.
3. Push the commit to `master`. The "Release" workflow sees the new version,
   tags the commit `vX.Y.Z` and releases it. Pushing the tag yourself, or
   starting the workflow by hand with the tag, works as well.

The "Release" workflow checks the version, publishes the release with that
version's changelog section as its notes, and tags the images once
`docker-build-push` has published the commit. Started by hand without a tag,
it republishes the notes of every release, e.g. after correcting an entry.

### Preview builds

Pushing any branch other than `master` runs the full test suite and, in
parallel, builds a Docker image from that exact commit so a change can be tried
out on a real machine before it is merged. The release tags are never touched.

```bash
docker pull xyvran/tgdcfs:preview-<commit>     # pinned to one commit
docker pull xyvran/tgdcfs:preview              # whichever branch built last
```

The commit-pinned tag is printed as a ready-to-copy command in the workflow run
summary; prefer it whenever more than one branch is in flight. The frontend is
built the same way as `xyvran/tgdcfs-fe:preview-<commit>`.

Preview images are amd64 only (release images are also arm64) and are built
before the test workflow finishes, so a green preview image is not a statement
about the tests. Both images are smoke-checked first, though: the backend has to
serve a working SFTP session and the frontend has to answer on `/tgdcfs/`, so a
broken build never reaches the registry.

These tags accumulate — delete them from Docker Hub once a branch is merged.

The backend smoke check runs against any image, locally too:

```bash
docker run --rm -v "$PWD/scripts:/app/scripts:ro" xyvran/tgdcfs:preview \
  python scripts/docker_smoke_check.py
```
