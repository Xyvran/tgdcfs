# Proxy support

Status: implemented (issue #17). The sections below are the plan as it
was written; "Deviations from the plan" at the end lists what changed
during the implementation.

## Goal

Route the outbound traffic of each external service through a proxy, chosen
per service:

- **telegram**: MTProto connections of the bots and the optional account
  (Telethon and Pyrofork), including the extra connections of
  `transfer.connection_pool_size`
- **discord**: REST API, gateway websocket and CDN downloads
- **github**: the `github_repo` metadata backend (PyGithub / `requests`)

Supported schemes: `socks5`, `socks5h`, `socks4`, `http`, `https`, and for
Telegram additionally MTProxy (`mtproto`).

Part of the first version:

- `https` proxies (TLS to the proxy) for every service, Telegram with
  Telethon included.
- Telegram MTProxy with plain and `dd` secrets.

Out of scope: a "test proxy" endpoint in the manager API (may come with the
web interface, issue #18), proxy auto-config (PAC), MTProxy fake-TLS (`ee`)
secrets (see open questions), and the inbound side (WebDAV/SFTP).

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
  discord: https://user:pass@proxy.example:3129
  github: none            # "none" bypasses `default` for this service
```

- Each value is a URL: `scheme://[user[:password]@]host:port`. Credentials
  are percent-decoded, so special characters in passwords work.
- The value can also be a mapping, for passwords that should not sit in
  the file:

  ```yaml
  proxy:
    discord:
      url: https://user@proxy.example:3129
      password_env: TGDCFS_DISCORD_PROXY_PASSWORD   # or password_file
  ```

- `https` proxies verify the proxy's certificate against the system trust
  store. Optional keys in the mapping form: `ca_file` for a private CA,
  and `verify: false` for test setups (logged as a warning at start).
- `none` (or an empty value) means a direct connection. It is needed to
  exempt one service from `default`.
- Standard environment variables (`HTTPS_PROXY`, `ALL_PROXY`, ...) are
  **not** used implicitly. Today `requests` (GitHub) and aiohttp read them
  in different ways, which would make the behaviour depend on the library.
  The config block is the single source of truth. GitHub sessions get
  `trust_env = False` once a `github` or `default` proxy is set; without a
  proxy block the current behaviour stays as it is.

### MTProxy (Telegram only)

```yaml
proxy:
  telegram: mtproto://proxy.example:443?secret=dd0123456789abcdef0123456789abcdef
```

- Also accepted: the links Telegram itself hands out,
  `tg://proxy?server=...&port=...&secret=...` and
  `https://t.me/proxy?server=...&port=...&secret=...`, so a link can be
  pasted as it is.
- Mapping form with `secret_env` / `secret_file`, like the passwords above.
- The secret is hex or base64. A plain 16-byte secret uses the
  intermediate transport, a `dd` secret the randomized intermediate
  transport (padding, harder to detect). The connection class is picked
  from the secret; nothing else to configure.
- `ee` (fake-TLS) secrets are rejected at load with a clear message.
  Telethon cuts off their domain part and then fails to connect, so
  accepting them would only move the error to the first connection.
- `mtproto` is only valid under `proxy.telegram`. Under `default` it is
  rejected, because it cannot carry Discord or GitHub traffic.
- MTProxy replaces the SOCKS/HTTP proxy for Telegram, it cannot be chained
  behind one.

Reasons for a central block instead of one `proxy` key per backend block:
one place to read and validate, `default` applies everywhere, and it also
covers the metadata backend, which lives under `filesystems.*.metadata`
and can appear more than once. One proxy per service (not per store or
file system) is what the issue asks for and keeps the GitHub side simple
(see below).

### Parsing and validation (`tgdcfs/config.py`)

- New `ProxyConfig` dataclass (`scheme`, `host`, `port`, `username`,
  `password`, `secret`, `ca_file`, `verify`) with a masked form for logging,
  and `ProxiesConfig` (`telegram`, `discord`, `github`:
  `Optional[ProxyConfig]`, with `default` already resolved).
- `Config.proxy: ProxiesConfig`, empty by default.
- Errors at load time, with the config path in the message: unknown
  scheme, missing host or port, port out of range, an invalid or `ee`
  MTProxy secret, `mtproto` outside `proxy.telegram`, and the
  combinations a library cannot serve (see the matrix below), so a config
  never fails only once the first connection is made.
- Logs show the proxy as `socks5://user:***@host:port` and
  `mtproto://host:port (dd secret)`, never the secret itself.

## Support matrix

| Scheme    | Telegram (Telethon) | Telegram (Pyrofork) | Discord (aiohttp) | GitHub (requests) |
|-----------|---------------------|---------------------|-------------------|-------------------|
| `socks5`  | yes (python-socks)  | yes (PySocks)       | yes (aiohttp-socks) | yes (PySocks)   |
| `socks5h` | yes, `rdns=True`    | yes, PySocks resolves remotely | yes, `rdns=True` | yes, native in `requests` |
| `socks4`  | yes                 | yes                 | yes               | yes               |
| `http`    | yes (CONNECT)       | yes (CONNECT)       | yes, native       | yes, native       |
| `https`   | yes, own connection class (see below) | no, rejected at load | yes, native (TLS to the proxy) | yes, native |
| `mtproto` | yes, plain and `dd` secrets | no, rejected at load | n/a | n/a           |

`https` and `mtproto` for Telegram therefore need `lib: telethon`, which is
the default. The error message for Pyrofork says so.

Note on `socks5` vs. `socks5h` for Telegram: MTProto connects to data center
IP addresses, so there is no DNS lookup that could leak. Both schemes behave
the same there; `socks5h` is accepted for consistency.

## Implementation per library

### Shared helper

`tgdcfs/net/proxy.py`, one module that turns a `ProxyConfig` into what each
library expects:

- `telethon_client_kwargs(cfg)`: the `proxy=` and `connection=` arguments
  for `TelegramClient`
- `pyrogram_proxy(cfg)`
- `aiohttp_connector(cfg)` / `aiohttp_proxy_kwargs(cfg)`
- `requests_proxies(cfg)`
- `ssl_context(cfg)` for `https` proxies (`ca_file`, `verify`)
- `masked(cfg)` for logging

This keeps the backends free of URL parsing and makes the mapping testable
on its own. Telethon-specific connection classes live in
`tgdcfs/backends/telegram/impl/telethon_proxy.py`.

### Telegram, Telethon

- New dependency: `python-socks[asyncio]` (Telethon uses it for `proxy=`,
  and its v2 API is needed for `https`).
- Pass the result of `telethon_client_kwargs(cfg)` to every
  `TelegramClient(...)`: `login_as_account`, `login_as_bots` (both the
  stored-session and the new-session branch) and `open_extra_connections`.
  The last one is easy to miss: without it the extra transfer connections
  would bypass the proxy.
- **SOCKS / HTTP:** `proxy={"proxy_type": ..., "addr": ..., "port": ...,
  "username": ..., "password": ..., "rdns": ...}`, default connection
  class.
- **HTTPS:** Telethon only uses the python-socks v1 API, which returns a
  plain socket and cannot speak TLS to the proxy. A connection class
  `ConnectionTcpFullHttpsProxy(ConnectionTcpFull)` overrides `_connect`:
  it opens the tunnel with `python_socks.async_.asyncio.v2.Proxy`
  (`proxy_type=HTTP`, `proxy_ssl=ssl_context(cfg)`), takes the stream's
  `reader` and `writer`, and then runs the same codec setup as the base
  class. `_connect` is a private method of Telethon, so:
  - keep the override short and mirror the base implementation,
  - pin Telethon to `>=1.40,<1.41` until it is checked against a newer
    release,
  - add a test that fails when the signature or the attributes it relies
    on (`_reader`, `_writer`, `_codec`, `_init_conn`) change.
- **MTProxy:** `connection=ConnectionTcpMTProxyRandomizedIntermediate`
  for `dd` secrets, `ConnectionTcpMTProxyIntermediate` for plain secrets,
  and `proxy=(host, port, secret)`. Telethon marks these classes as
  experimental. Points to check during implementation:
  - reconnects after a dropped connection and a DC migration (the bot
    login moves to another DC),
  - file transfers over several DCs (`connection_pool_size` > 1),
  - throughput compared with a direct connection; MTProxy servers are
    often slow, worth a note in the README.

### Telegram, Pyrofork

- Pyrofork already depends on PySocks. Pass
  `proxy={"scheme": ..., "hostname": ..., "port": ..., "username": ...,
  "password": ...}` to every `Client(...)` in `login_as_account` and
  `login_as_bots`.
- `https` and `mtproto` are not supported by Pyrofork; rejected at config
  load when `lib: pyrogram`, with a hint to use `lib: telethon`.

### Discord

- New dependency: `aiohttp-socks`.
- One factory `aiohttp_connector(cfg) -> aiohttp.BaseConnector | None`:
  - `socks4/socks5/socks5h`: `aiohttp_socks.ProxyConnector` (with `rdns`
    for `socks5h`).
  - `http/https`: no special connector. discord.py takes `proxy=` and
    `proxy_auth=` directly, and aiohttp handles `https` proxies natively
    (TLS to the proxy, the `ssl_context` from the helper for `ca_file` /
    `verify`).
- `_new_bot()` gets the proxy and passes `connector=` or `proxy=` /
  `proxy_auth=` to `discord.Client`. discord.py uses the same HTTP session
  for the gateway websocket, so REST and gateway are covered.
- `DiscordBotAPI._session()` builds its `ClientSession` with the same
  kind of connector, or passes `proxy=` to `session.get(...)` for HTTP
  proxies, so attachment downloads from the CDN also go through the
  proxy.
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
- `https` proxies work natively in `requests` (urllib3 ≥ 2); `ca_file` /
  `verify` map to the session's proxy TLS settings.
- SOCKS for `requests` needs PySocks, already installed through Pyrofork.
  Declare it explicitly (`requests[socks]`) so it does not disappear if
  Pyrofork drops it.
- `scripts/encrypt_metadata_names.py` uses the same helper.

## Behaviour and errors

- On start, one log line per service: `Telegram: using proxy
  socks5://***@10.0.0.2:1080`, or nothing when the connection is direct.
- A proxy that cannot be reached, or refuses the login, fails the login
  with an error that names the service and the masked proxy URL, not
  only the library's exception. The existing Discord login retry
  (`is_transient`) treats proxy connection errors as transient.
- A TLS error on an `https` proxy names the proxy and hints at `ca_file`.
- No silent fallback to a direct connection. Someone who sets a proxy
  usually does it because the direct route is blocked or must not be
  used.

## Tests

- `tests/test_config_proxy.py`: URL parsing (credentials with special
  characters, IPv6 hosts `[::1]`), `default` and `none`, `password_env` /
  `password_file` / `secret_env` / `secret_file`, `tg://proxy` and
  `t.me/proxy` links, hex and base64 secrets, rejected combinations
  (`https` or `mtproto` with Pyrofork, `mtproto` under `default`, `ee`
  secrets, unknown scheme, missing port), masking of passwords and
  secrets.
- `tests/test_proxy_mapping.py`: every helper in `tgdcfs/net/proxy.py` for
  every scheme, including the connection class picked for each MTProxy
  secret type.
- Telethon `https` connection class: a local TLS-terminating proxy in the
  test (asyncio server with a self-signed certificate that answers
  `CONNECT` and forwards to a local echo server), so the override is
  covered without Telegram. Plus the signature guard test mentioned above.
- Backend tests with mocks: `TelegramClient` and `Client` receive the
  proxy in every construction path (account, bots, stored session, extra
  connections), `discord.Client` receives `connector` or `proxy`, the CDN
  session uses it, and the GitHub session has `proxies` and
  `trust_env = False`.
- Manual end-to-end check (not in CI): docker compose with a SOCKS5 proxy
  (for example `microsocks`), an HTTP proxy (`tinyproxy`), an HTTPS proxy
  (tinyproxy behind stunnel or similar) and an MTProxy server with a `dd`
  secret. One run per service and scheme; check the proxy logs for the
  connections, and for MTProxy also a large upload and download.

## Documentation and config generator

- README: new section "Proxy" next to "Transfer performance", with the
  example blocks, the support matrix, the MTProxy notes (`dd` vs. `ee`,
  speed) and the note about `HTTPS_PROXY`.
- `demo-config.yaml`: commented-out `proxy` block.
- Config generator (`tgdcfs-gh-pages/app/config-generator`): new "Proxy"
  section with a default field and one field per service (plus "direct"),
  an MTProxy option for Telegram that also accepts a pasted `t.me/proxy`
  link, the same validation as the server (including the Pyrofork
  restrictions), `types.ts` and `config-import.ts` extended so an imported
  config keeps its proxy settings.
- CHANGELOG entry.

## Order of work

1. Config parsing, validation, masking and the shared helper module, with
   tests.
2. Discord (API, gateway, CDN), all schemes including `https`.
3. Telegram with Telethon: SOCKS/HTTP, then the `https` connection class,
   then MTProxy.
4. Telegram with Pyrofork (SOCKS/HTTP).
5. GitHub metadata backend and the migration script.
6. README, demo config, config generator, changelog.

## Open questions

- MTProxy fake-TLS (`ee`) secrets are common on public proxies. Supporting
  them means implementing the fake-TLS handshake ourselves, since Telethon
  1.x does not have it. Worth a separate issue if someone needs it.

## Deviations from the plan

- **Discord:** every scheme goes through an `aiohttp_socks.ProxyConnector`,
  `http` and `https` included. aiohttp's own `proxy=` checks the proxy's
  certificate with the same TLS context as Discord's, so `ca_file` and
  `verify: false` would have leaked into the connection to Discord.
- **GitHub, `https`:** `requests` has no setting for the proxy's
  certificate; the session mounts an adapter that passes
  `proxy_ssl_context` to urllib3.
- **Telethon pin:** not pinned to 1.40.x. The guard test
  (`tests/tgdcfs/net/test_tunnel.py`) checks the private interface the
  https connection class builds on, and the tunnel test runs it against a
  local TLS proxy, so an incompatible Telethon release fails the test suite
  instead of production.
- **Config generator:** entries the form marks as invalid are left out of
  the generated YAML, as incomplete stores are.

