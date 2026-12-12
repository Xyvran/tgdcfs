# Proxy support (plan)

Status: proposal, not implemented. Tracks issue #17.

## Goal

Route the outbound traffic of each external service through a proxy, chosen
per service:

- **telegram**: MTProto connections of the bots and the optional account
  (Telethon and Pyrofork), including the extra connections of
  `transfer.connection_pool_size`
- **discord**: REST API, gateway websocket and CDN downloads
- **github**: the `github_repo` metadata backend (PyGithub / `requests`)

Supported schemes: `socks5`, `socks5h`, `socks4`, `http`, `https`.

Out of scope for this step: Telegram MTProxy (`mtproto://` secret proxies),
proxy auto-config (PAC), and a proxy for the inbound side (WebDAV/SFTP).

## Where the connections are made today

| Service  | Code                                                                     | Library               |
|----------|--------------------------------------------------------------------------|-----------------------|
| Telegram | `backends/telegram/impl/telethon.py`: `login_as_account`, `login_as_bots`, `open_extra_connections` | Telethon 1.40 |
| Telegram | `backends/telegram/impl/pyrogram.py`: `login_as_account`, `login_as_bots` | Pyrofork 2.3 |
| Discord  | `backends/discord/client.py`: `_new_bot` (API + gateway), `DiscordBotAPI._session` (CDN downloads) | discord.py 2.7, aiohttp 3.14 |
| GitHub   | `core/repository/impl/metadata/github_repo/__init__.py`: `Github(config.access_token)` | PyGithub 2.8 (`requests`) |
| GitHub   | `scripts/encrypt_metadata_names.py`                                      | PyGithub              |

Every connection is built in one of these places, so a proxy can be applied
there without touching the rest of the code.

## Configuration

A new optional top-level block. Nothing changes without it.

```yaml
proxy:
  # Used by every service that has no entry of its own. Optional.
  default: socks5h://user:pass@proxy.example:1080
  telegram: socks5://10.0.0.2:1080
  discord: http://proxy.example:3128
  github: none            # "none" bypasses `default` for this service
```

- Each value is a URL: `scheme://[user[:password]@]host:port`. Credentials
  are percent-decoded, so special characters in passwords work.
- The value can also be a mapping, for passwords that should not sit in
  the file:

  ```yaml
  proxy:
    telegram:
      url: socks5://user@10.0.0.2:1080
      password_env: TGDCFS_TELEGRAM_PROXY_PASSWORD   # or password_file
  ```

- `none` (or an empty value) means a direct connection. It is needed to
  exempt one service from `default`.
- Standard environment variables (`HTTPS_PROXY`, `ALL_PROXY`, ...) are
  **not** used implicitly. Today `requests` (GitHub) and aiohttp read them
  in different ways, which would make the behaviour depend on the library.
  The config block is the single source of truth. GitHub sessions get
  `trust_env = False` once a `github` or `default` proxy is set; without a
  proxy block the current behaviour stays as it is.

Reasons for a central block instead of one `proxy` key per backend block:
one place to read and validate, `default` applies everywhere, and it also
covers the metadata backend, which lives under `filesystems.*.metadata`
and can appear more than once. One proxy per service (not per store or
file system) is what the issue asks for and keeps the GitHub side simple
(see below).

### Parsing and validation (`tgdcfs/config.py`)

- New `ProxyConfig` dataclass (`scheme`, `host`, `port`, `username`,
  `password`, plus `url` for logging with the password masked) and
  `ProxiesConfig` (`telegram`, `discord`, `github`: `Optional[ProxyConfig]`
  with `default` already resolved).
- `Config.proxy: ProxiesConfig`, empty by default.
- Errors at load time, with the config path in the message: unknown
  scheme, missing host or port, port out of range, and the combinations a
  library cannot serve (see the matrix below), so a config never fails
  only once the first connection is made.
- Logs show the proxy as `socks5://user:***@host:port`.

## Support matrix and implementation per library

| Scheme    | Telegram (Telethon) | Telegram (Pyrofork) | Discord (aiohttp) | GitHub (requests) |
|-----------|---------------------|---------------------|-------------------|-------------------|
| `socks5`  | yes (python-socks)  | yes (PySocks)       | yes (aiohttp-socks) | yes (PySocks)   |
| `socks5h` | yes, `rdns=True`    | yes, PySocks resolves remotely | yes, `rdns=True` | yes, native in `requests` |
| `socks4`  | yes                 | yes                 | yes               | yes               |
| `http`    | yes (CONNECT)       | yes (CONNECT)       | yes, native       | yes, native       |
| `https`   | needs work, see below | no                | yes, native (TLS to the proxy) | yes, native |

Note on `socks5` vs. `socks5h` for Telegram: MTProto connects to data center
IP addresses, so there is no DNS lookup that could leak. Both schemes behave
the same there; `socks5h` is accepted for consistency.

### Telegram, Telethon

- New dependency: `python-socks[asyncio]` (Telethon uses it for `proxy=`).
- One helper `telethon_proxy(cfg) -> dict | None` that returns
  `{"proxy_type": ..., "addr": ..., "port": ..., "username": ...,
  "password": ..., "rdns": ...}`.
- Pass `proxy=` to every `TelegramClient(...)`: `login_as_account`,
  `login_as_bots` (both the stored-session and the new-session branch) and
  `open_extra_connections`. The last one is easy to miss: without it the
  extra transfer connections would bypass the proxy.
- `https`: Telethon only uses the python-socks v1 API, which does not wrap
  the connection to the proxy in TLS. Options:
  1. reject `https` for Telegram at config load with a clear message
     (first version), or
  2. a small custom `Connection` class that opens the socket through the
     python-socks v2 API with `proxy_ssl` and hands it to Telethon
     (follow-up, only if someone needs it).

### Telegram, Pyrofork

- Pyrofork already depends on PySocks. Pass
  `proxy={"scheme": ..., "hostname": ..., "port": ..., "username": ...,
  "password": ...}` to every `Client(...)` in `login_as_account` and
  `login_as_bots`.
- `https` is not supported by Pyrofork; rejected at config load when
  `lib: pyrogram`.

### Discord

- New dependency: `aiohttp-socks`.
- One factory `make_connector(cfg) -> aiohttp.BaseConnector | None`:
  - `socks4/socks5/socks5h`: `aiohttp_socks.ProxyConnector` (with `rdns`
    for `socks5h`).
  - `http/https`: no special connector. discord.py takes
    `proxy=` and `proxy_auth=` directly, and aiohttp handles `https`
    proxies natively.
- `_new_bot()` gets the proxy and passes `connector=` or `proxy=` /
  `proxy_auth=` to `discord.Client`. discord.py uses the same HTTP session
  for the gateway websocket, so REST and gateway are covered.
- `DiscordBotAPI._session()` builds its `ClientSession` with the same
  connector, or passes `proxy=` to `session.get(...)` for HTTP proxies,
  so attachment downloads from the CDN also go through the proxy.
- A connector belongs to one session and is closed with it. Each bot
  and each download session gets its own connector instance.

### GitHub

- PyGithub 2.8 has no `proxy` argument. It uses a `requests.Session`
  per connection (`HTTPSRequestsConnectionClass.session`).
- Options, in order of preference:
  1. A small subclass of `HTTPSRequestsConnectionClass` that sets
     `session.proxies = {"https": url, "http": url}` and
     `session.trust_env = False`, registered through PyGithub's injection
     point `Requester.injectConnectionClasses`. That hook is a class
     method, so it applies to every `Github` instance in the process.
     This fits, because `proxy.github` is one setting for the whole
     process anyway. The hook also turns off PyGithub's connection reuse
     (a new connection object per request), so the subclass should share
     one `requests.Session` per proxy URL at module level to keep
     keep-alive connections. Verify with a test that requests still
     reuse their TCP connections.
  2. Fallback: set `HTTPS_PROXY` for the process. Rejected, because it
     would also affect the other services.
- SOCKS for `requests` needs PySocks, already installed through Pyrofork.
  Declare it explicitly (`requests[socks]`) so it does not disappear if
  Pyrofork drops it.
- `scripts/encrypt_metadata_names.py` uses the same helper.

## Shared helper

`tgdcfs/net/proxy.py`, one module that turns a `ProxyConfig` into what each
library expects:

- `telethon_proxy(cfg)`
- `pyrogram_proxy(cfg)`
- `aiohttp_connector(cfg)` / `aiohttp_proxy_kwargs(cfg)`
- `requests_proxies(cfg)`
- `masked(cfg)` for logging

This keeps the backends free of URL parsing and makes the mapping testable
on its own.

## Behaviour and errors

- On start, one log line per service: `Telegram: using proxy
  socks5://***@10.0.0.2:1080`, or nothing when the connection is direct.
- A proxy that cannot be reached, or refuses the login, fails the login
  with an error that names the service and the masked proxy URL, not
  only the library's exception. The existing Discord login retry
  (`is_transient`) treats proxy connection errors as transient.
- No silent fallback to a direct connection. Someone who sets a proxy
  usually does it because the direct route is blocked or must not be
  used.

## Tests

- `tests/test_config_proxy.py`: URL parsing (credentials with special
  characters, IPv6 hosts `[::1]`), `default` and `none`, `password_env` and
  `password_file`, rejected combinations (`https` with Pyrofork, unknown
  scheme, missing port), masking.
- `tests/test_proxy_mapping.py`: every helper in `tgdcfs/net/proxy.py` for
  every scheme.
- Backend tests with mocks: `TelegramClient` and `Client` receive `proxy=`
  in every construction path (account, bots, stored session, extra
  connections), `discord.Client` receives `connector` or `proxy`, the CDN
  session uses it, and the GitHub session has `proxies` and
  `trust_env = False`.
- Manual end-to-end check (not in CI): a local SOCKS5 proxy (for example
  `microsocks`) and an HTTP proxy (`tinyproxy`) in docker compose, one run
  per service, check the proxy's logs for the connections.

## Documentation and config generator

- README: new section "Proxy" next to "Transfer performance", with the
  example block, the support matrix and the note about `HTTPS_PROXY`.
- `demo-config.yaml`: commented-out `proxy` block.
- Config generator (`tgdcfs-gh-pages/app/config-generator`): new "Proxy"
  section with a default field and one field per service (plus "direct"),
  the same validation as the server, `types.ts` and `config-import.ts`
  extended so an imported config keeps its proxy settings.
- CHANGELOG entry.

## Order of work

1. Config parsing, validation, masking and the shared helper module, with
   tests.
2. Discord (API, gateway, CDN): most common use case, uses aiohttp and is
   the easiest to test.
3. Telegram: Telethon, then Pyrofork.
4. GitHub metadata backend and the migration script.
5. README, demo config, config generator, changelog.
6. Optional follow-ups: `https` proxy for Telethon, MTProxy.

## Open questions

- Should `https` for Telegram (Telethon) be part of the first version, or
  is rejecting it at config load enough for now?
- Should MTProxy for Telegram be added later? It is a different mechanism
  (`mtproto://` with a secret), common in regions where Telegram is
  blocked.
- Should the manager API offer a "test proxy" endpoint that opens one
  connection per service and reports the result? It would help the web
  interface from issue #18.
