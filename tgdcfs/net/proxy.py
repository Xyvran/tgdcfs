"""Outbound proxies, one per external service.

The ``proxy`` block of the configuration names a proxy for Telegram,
Discord, GitHub and GitLab, plus an optional default for all of them::

    proxy:
      default: socks5h://user:pass@proxy.example:1080
      telegram: mtproto://proxy.example:443?secret=dd...
      discord: https://proxy.example:3129
      github: none
      gitlab: http://proxy.example:3128

This module parses that block into :class:`ProxyConfig` values and turns
them into what each library expects. The libraries differ a lot (Telethon
and Pyrofork take dicts in their own shapes, discord.py an aiohttp
connector, PyGithub and python-gitlab a ``requests`` session), so the backends only call the
helpers here and never parse a proxy themselves.

Standard environment variables such as ``HTTPS_PROXY`` are deliberately
not consulted: the libraries read them in different ways, and the config
block is meant to be the single source of truth.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import logging
import os
import socket
import ssl
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit

logger = logging.getLogger(__name__)

Scheme = Literal["socks4", "socks5", "socks5h", "http", "https", "mtproto"]

SCHEMES: Tuple[str, ...] = ("socks4", "socks5", "socks5h", "http", "https", "mtproto")
SERVICES: Tuple[str, ...] = ("telegram", "discord", "github", "gitlab")

# Values that mean "connect directly", also to opt one service out of
# ``default``.
_DIRECT = ("none", "direct", "")

# Hosts whose ``/proxy`` links are MTProxy share links, not HTTP proxies.
_TELEGRAM_LINK_HOSTS = ("t.me", "telegram.me", "www.t.me")

MTProxySecretKind = Literal["plain", "dd"]


@dataclass(frozen=True)
class ProxyConfig:
    """One proxy, fully resolved (passwords and secrets already read).

    ``secret`` is only set for ``mtproto`` and holds the secret as a hex
    string, with the ``dd`` prefix for randomized-padding secrets.
    ``ca_file`` and ``verify`` only matter for ``https``: they control how
    the proxy's own certificate is checked, never the certificate of the
    service behind it.
    """

    scheme: Scheme
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None
    secret: Optional[str] = None
    ca_file: Optional[str] = None
    verify: bool = True

    @property
    def secret_kind(self) -> Optional[MTProxySecretKind]:
        if self.secret is None:
            return None
        # The length decides, not the prefix: a plain 16-byte secret may
        # start with 0xdd too (normalize_mtproxy_secret rejects those).
        return "dd" if len(self.secret) == 34 else "plain"

    @property
    def randomized_padding(self) -> bool:
        """Whether an MTProxy secret asks for padded packets (``dd``)."""
        return self.secret_kind == "dd"  # noqa: S105 (a kind, not a secret)

    @property
    def _netloc_host(self) -> str:
        return f"[{self.host}]" if ":" in self.host else self.host

    def url(self) -> str:
        """The proxy as a URL, credentials included. Not for logs."""
        auth = ""
        if self.username is not None:
            auth = quote(self.username, safe="")
            if self.password is not None:
                auth += ":" + quote(self.password, safe="")
            auth += "@"
        return f"{self.scheme}://{auth}{self._netloc_host}:{self.port}"

    def masked(self) -> str:
        """The proxy for log lines: no password, no MTProxy secret."""
        if self.scheme == "mtproto":
            return (
                f"mtproto://{self._netloc_host}:{self.port} "
                f"({self.secret_kind} secret)"
            )
        auth = ""
        if self.username is not None:
            auth = quote(self.username, safe="")
            if self.password is not None:
                auth += ":***"
            auth += "@"
        return f"{self.scheme}://{auth}{self._netloc_host}:{self.port}"

    def __repr__(self) -> str:
        # Keeps passwords and secrets out of tracebacks and debug output.
        return f"ProxyConfig({self.masked()})"


@dataclass(frozen=True)
class ProxiesConfig:
    """The proxy of each service, ``None`` for a direct connection."""

    telegram: Optional[ProxyConfig] = None
    discord: Optional[ProxyConfig] = None
    github: Optional[ProxyConfig] = None
    gitlab: Optional[ProxyConfig] = None

    @classmethod
    def from_dict(
        cls,
        data: Optional[Dict[str, Any]],
        telegram_lib: str = "telethon",
    ) -> "ProxiesConfig":
        """Parse the ``proxy`` block.

        ``telegram_lib`` is needed to reject what Pyrofork cannot do
        (``https`` and ``mtproto``) at load time rather than at the first
        connection.
        """
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("proxy: expected a mapping of services to proxies")
        unknown = set(data) - set(SERVICES) - {"default"}
        if unknown:
            raise ValueError(
                f"proxy: unknown key(s) {', '.join(sorted(map(str, unknown)))}; "
                f"expected default, {', '.join(SERVICES)}"
            )

        default = parse_proxy(data.get("default"), "proxy.default")
        if default is not None and default.scheme == "mtproto":
            raise ValueError(
                "proxy.default: an MTProxy can only carry Telegram traffic, "
                "set it as proxy.telegram instead"
            )

        resolved: Dict[str, Optional[ProxyConfig]] = {}
        for service in SERVICES:
            if service in data:
                resolved[service] = parse_proxy(data[service], f"proxy.{service}")
            else:
                resolved[service] = default

        for service in ("discord", "github", "gitlab"):
            proxy = resolved[service]
            if proxy is not None and proxy.scheme == "mtproto":
                raise ValueError(
                    f"proxy.{service}: an MTProxy can only carry Telegram traffic"
                )

        telegram = resolved["telegram"]
        if (
            telegram is not None
            and telegram_lib == "pyrogram"
            and telegram.scheme in ("https", "mtproto")
        ):
            where = "proxy.telegram" if "telegram" in data else "proxy.default"
            raise ValueError(
                f"{where}: {telegram.scheme} proxies for Telegram need "
                f"'lib: telethon' (Pyrofork supports socks4, socks5 and http)"
            )

        for service, proxy in resolved.items():
            if proxy is not None and proxy.scheme == "https" and not proxy.verify:
                logger.warning(
                    f"proxy.{service}: the certificate of {proxy.masked()} "
                    f"is not verified (verify: false)"
                )

        return cls(**resolved)

    def log_summary(self) -> None:
        for service in SERVICES:
            proxy: Optional[ProxyConfig] = getattr(self, service)
            if proxy is not None:
                logger.info(f"{service.capitalize()}: using proxy {proxy.masked()}")


# -- parsing ---------------------------------------------------------------


def parse_proxy(value: Any, where: str) -> Optional[ProxyConfig]:
    """Parse one entry of the ``proxy`` block: a URL, a mapping or ``none``."""
    if value is None:
        return None
    if isinstance(value, str):
        if value.strip().lower() in _DIRECT:
            return None
        return _parse_url(value.strip(), where)
    if isinstance(value, dict):
        return _parse_mapping(value, where)
    raise ValueError(f"{where}: expected a proxy URL, a mapping or 'none'")


def _parse_mapping(data: Dict[str, Any], where: str) -> Optional[ProxyConfig]:
    allowed = {
        "url",
        "password",
        "password_env",
        "password_file",
        "secret",
        "secret_env",
        "secret_file",
        "ca_file",
        "verify",
    }
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(
            f"{where}: unknown key(s) {', '.join(sorted(map(str, unknown)))}"
        )
    url = data.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"{where}.url is required")
    if url.strip().lower() in _DIRECT:
        return None

    password = _resolve_secret_value(data, "password", where)
    secret = _resolve_secret_value(data, "secret", where)
    proxy = _parse_url(url.strip(), where, secret_override=secret)

    if password is not None:
        if proxy.scheme == "mtproto":
            raise ValueError(f"{where}: MTProxy has no password, use 'secret'")
        if proxy.username is None:
            raise ValueError(f"{where}: a password needs a user name in the url")
        if proxy.password is not None:
            raise ValueError(
                f"{where}: the password is set both in the url and as "
                f"password/password_env/password_file"
            )
    if secret is not None and proxy.scheme != "mtproto":
        raise ValueError(f"{where}: 'secret' is only used by mtproto proxies")

    ca_file = data.get("ca_file")
    verify = data.get("verify", True)
    if not isinstance(verify, bool):
        raise ValueError(f"{where}.verify must be true or false")
    if (ca_file is not None or "verify" in data) and proxy.scheme != "https":
        raise ValueError(f"{where}: ca_file and verify only apply to https proxies")
    if ca_file is not None:
        ca_file = os.path.expanduser(str(ca_file))
        if not os.path.isfile(ca_file):
            raise ValueError(f"{where}.ca_file: {ca_file} does not exist")

    return ProxyConfig(
        scheme=proxy.scheme,
        host=proxy.host,
        port=proxy.port,
        username=proxy.username,
        password=password if password is not None else proxy.password,
        secret=proxy.secret,
        ca_file=ca_file,
        verify=verify,
    )


def _resolve_secret_value(data: Dict[str, Any], name: str, where: str) -> Optional[str]:
    """Read ``name``, ``name_env`` or ``name_file``; at most one may be set."""
    sources = [k for k in (name, f"{name}_env", f"{name}_file") if data.get(k)]
    if len(sources) > 1:
        raise ValueError(f"{where}: set only one of {', '.join(sources)}")
    if not sources:
        return None
    key = sources[0]
    if key == name:
        return str(data[key])
    if key.endswith("_env"):
        env = str(data[key])
        value = os.environ.get(env)
        if value is None:
            raise ValueError(f"{where}.{key}: environment variable {env} is not set")
        return value
    path = os.path.expanduser(str(data[key]))
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError as ex:
        raise ValueError(f"{where}.{key}: cannot read {path} ({ex.strerror})")


def _parse_url(
    url: str, where: str, secret_override: Optional[str] = None
) -> ProxyConfig:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as ex:
        raise ValueError(f"{where}: invalid proxy url ({ex})")
    scheme = parts.scheme.lower()

    # MTProxy share links as Telegram hands them out.
    if _is_mtproxy_link(scheme, parts.hostname, parts.netloc, parts.path):
        return _parse_mtproxy_query(parts.query, where, secret_override)

    if scheme not in SCHEMES:
        if not scheme:
            raise ValueError(
                f"{where}: '{url}' has no scheme, expected one of {', '.join(SCHEMES)}"
            )
        raise ValueError(
            f"{where}: unknown proxy scheme '{scheme}', "
            f"expected one of {', '.join(SCHEMES)}"
        )
    host = parts.hostname
    if not host:
        raise ValueError(f"{where}: the proxy url has no host")
    if port is None:
        raise ValueError(f"{where}: the proxy url has no port")
    if not 0 < port < 65536:
        raise ValueError(f"{where}: port {port} is out of range")
    if parts.path not in ("", "/"):
        raise ValueError(f"{where}: a proxy url has no path")

    if scheme == "mtproto":
        if parts.username or parts.password:
            raise ValueError(f"{where}: MTProxy has no user name or password")
        query = _parse_query(parts.query)
        raw = _pick_secret(_single(query, "secret", where), secret_override, where)
        if not raw:
            raise ValueError(f"{where}: the MTProxy secret is missing")
        return ProxyConfig(
            scheme="mtproto",
            host=host,
            port=port,
            secret=normalize_mtproxy_secret(raw, where),
        )

    if parts.query:
        raise ValueError(f"{where}: unexpected query in proxy url")
    username = unquote(parts.username) if parts.username is not None else None
    password = unquote(parts.password) if parts.password is not None else None
    if scheme == "socks4" and password is not None:
        raise ValueError(f"{where}: SOCKS4 has no password, only a user id")
    return ProxyConfig(
        scheme=scheme,  # type: ignore[arg-type]
        host=host,
        port=port,
        username=username or None,
        password=password,
    )


def _is_mtproxy_link(scheme: str, host: Optional[str], netloc: str, path: str) -> bool:
    if scheme == "tg" and netloc.lower() == "proxy":
        return True
    return (
        scheme in ("http", "https")
        and (host or "").lower() in _TELEGRAM_LINK_HOSTS
        and path.rstrip("/") == "/proxy"
    )


def _parse_mtproxy_query(
    query: str, where: str, secret_override: Optional[str]
) -> ProxyConfig:
    params = _parse_query(query)
    server = _single(params, "server", where)
    port_s = _single(params, "port", where)
    raw = _pick_secret(_single(params, "secret", where), secret_override, where)
    if not server or not port_s or not raw:
        raise ValueError(
            f"{where}: the MTProxy link needs server, port and secret parameters"
        )
    try:
        port = int(port_s)
    except ValueError:
        raise ValueError(f"{where}: invalid MTProxy port '{port_s}'")
    if not 0 < port < 65536:
        raise ValueError(f"{where}: port {port} is out of range")
    return ProxyConfig(
        scheme="mtproto",
        host=server.strip("[]"),
        port=port,
        secret=normalize_mtproxy_secret(raw, where),
    )


def _pick_secret(
    from_url: Optional[str], from_mapping: Optional[str], where: str
) -> Optional[str]:
    """The MTProxy secret; it may come from the url or the mapping, not both."""
    if from_url and from_mapping:
        raise ValueError(
            f"{where}: the MTProxy secret is set both in the url and as "
            f"secret/secret_env/secret_file"
        )
    return from_url or from_mapping


def _parse_query(query: str) -> Dict[str, list]:
    """Split a query string like ``parse_qs``, but keep '+' as a literal '+'.

    ``parse_qs`` decodes '+' to a space, which corrupts MTProxy secrets
    written in standard base64. Percent escapes are still decoded.
    """
    params: Dict[str, list] = {}
    for pair in query.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        if not value:
            continue
        params.setdefault(unquote(key), []).append(unquote(value))
    return params


def _single(params: Dict[str, list], key: str, where: str) -> Optional[str]:
    values = params.get(key)
    if not values:
        return None
    if len(values) > 1:
        raise ValueError(f"{where}: '{key}' is given more than once")
    return values[0]


def normalize_mtproxy_secret(raw: str, where: str = "proxy.telegram") -> str:
    """Validate an MTProxy secret and return it as a hex string.

    Accepted: 16 bytes (plain secret, intermediate transport) and 17 bytes
    starting with ``0xdd`` (randomized padding). Fake-TLS secrets start
    with ``0xee`` and carry a domain; Telethon cannot speak fake-TLS, so
    they are rejected here instead of failing at the first connection.
    """
    value = raw.strip()
    # A base64 secret can consist of hex digits only, so both readings are
    # tried. A reading with a valid length (16 or 17 bytes) wins over one
    # that merely starts with 0xee, so a hex-looking base64 secret is not
    # mistaken for a fake-TLS one.
    candidates: List[bytes] = []
    if len(value) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in value):
        candidates.append(bytes.fromhex(value))
    try:
        candidates.append(
            base64.urlsafe_b64decode(
                value.replace("+", "-").replace("/", "_") + "=" * (-len(value) % 4)
            )
        )
    except (binascii.Error, ValueError):
        pass
    data: Optional[bytes] = next(
        (c for c in candidates if len(c) in (16, 17)),
        next(
            (c for c in candidates if c[:1] == b"\xee"),
            candidates[0] if candidates else None,
        ),
    )
    if data is None:
        raise ValueError(f"{where}: the MTProxy secret is neither hex nor base64")
    if data[:1] == b"\xee" and len(data) == 16:
        raise ValueError(
            f"{where}: a 16-byte MTProxy secret starting with 'ee' cannot be "
            f"used (Telethon reads 'ee' as the fake-TLS prefix); ask the proxy "
            f"operator for another secret"
        )
    if data[:1] == b"\xee":
        raise ValueError(
            f"{where}: fake-TLS MTProxy secrets (starting with 'ee') are not "
            f"supported; ask the proxy operator for a 'dd' secret"
        )
    if len(data) == 16:
        if data[0] == 0xDD:
            # Telethon strips a leading 'dd' from every secret, which would
            # leave 15 bytes and fail at the first connection.
            raise ValueError(
                f"{where}: a 16-byte MTProxy secret starting with 'dd' cannot "
                f"be used (Telethon reads 'dd' as the padding prefix); ask the "
                f"proxy operator for another secret"
            )
        return data.hex()
    if len(data) == 17 and data[0] == 0xDD:
        return data.hex()
    raise ValueError(
        f"{where}: invalid MTProxy secret (expected 16 bytes, or 17 bytes "
        f"starting with 'dd'; got {len(data)} bytes)"
    )


def is_proxy_network_error(ex: BaseException) -> bool:
    """Whether ``ex`` is a network failure that a proxy may have caused.

    File errors (an ``OSError`` with a file name, such as a session file
    that cannot be read) and auth errors are not; they should reach the
    user without a hint at the proxy.
    """
    from python_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError

    if isinstance(
        ex, (ProxyError, ProxyConnectionError, ProxyTimeoutError, TimeoutError)
    ):
        return True
    try:
        import aiohttp

        if isinstance(ex, aiohttp.ClientConnectionError):
            return True
    except ImportError:  # pragma: no cover
        pass
    return isinstance(ex, OSError) and ex.filename is None


async def proxy_address_hint(cfg: ProxyConfig, timeout: float = 5.0) -> str:
    """A hint for the two proxy addresses that go wrong inside a container.

    Loopback is the container itself there, and on Linux
    ``host.docker.internal`` only exists when it is added. Returns an empty
    string when the address of the proxy looks fine. Only meant for error
    messages, so it never raises on a failing lookup.
    """
    try:
        loopback = ipaddress.ip_address(cfg.host).is_loopback
    except ValueError:
        loopback = cfg.host.lower() == "localhost"
    if loopback:
        return (
            f"If tgdcfs runs in a container, {cfg.host} is the container itself, "
            f"not the host; see 'Proxy' in the README"
        )
    try:
        await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(
                cfg.host, cfg.port, type=socket.SOCK_STREAM
            ),
            timeout,
        )
    except socket.gaierror:
        hint = f"The proxy host name '{cfg.host}' cannot be resolved"
        if cfg.host.lower() == "host.docker.internal":
            hint += (
                "; on Linux start the container with "
                "--add-host=host.docker.internal:host-gateway"
            )
        return hint
    except (OSError, UnicodeError, asyncio.TimeoutError):
        # UnicodeError: a name that cannot be encoded for DNS.
        pass
    return ""


# -- TLS to the proxy -----------------------------------------------------


def proxy_ssl_context(cfg: ProxyConfig) -> ssl.SSLContext:
    """The TLS context for the connection *to* an ``https`` proxy."""
    ctx = ssl.create_default_context()
    if cfg.ca_file:
        ctx.load_verify_locations(cafile=cfg.ca_file)
    if not cfg.verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


# -- Telethon ----------------------------------------------------------------


def telethon_client_kwargs(cfg: Optional[ProxyConfig]) -> Dict[str, Any]:
    """Keyword arguments for ``TelegramClient`` (``proxy`` / ``connection``)."""
    if cfg is None:
        return {}
    if cfg.scheme == "mtproto":
        from telethon.network.connection import (
            ConnectionTcpMTProxyIntermediate,
            ConnectionTcpMTProxyRandomizedIntermediate,
        )

        connection = (
            ConnectionTcpMTProxyRandomizedIntermediate
            if cfg.randomized_padding
            else ConnectionTcpMTProxyIntermediate
        )
        return {"connection": connection, "proxy": (cfg.host, cfg.port, cfg.secret)}
    if cfg.scheme == "https":
        from tgdcfs.backends.telegram.impl.telethon_proxy import (
            ConnectionTcpFullHttpsProxy,
        )

        return {"connection": ConnectionTcpFullHttpsProxy, "proxy": cfg}
    return {
        "proxy": {
            "proxy_type": "socks5" if cfg.scheme == "socks5h" else cfg.scheme,
            "addr": cfg.host,
            "port": cfg.port,
            "username": cfg.username,
            "password": cfg.password,
            # Telegram is reached by IP address, so this only matters if a
            # host name ever shows up; it follows the scheme for clarity.
            "rdns": cfg.scheme == "socks5h",
        }
    }


# -- Pyrofork ----------------------------------------------------------------


def pyrogram_proxy(cfg: Optional[ProxyConfig]) -> Optional[Dict[str, Any]]:
    """The ``proxy`` argument for a Pyrofork ``Client``."""
    if cfg is None:
        return None
    if cfg.scheme in ("https", "mtproto"):
        # Rejected at config load already; this guards direct callers.
        raise ValueError(f"Pyrofork does not support {cfg.scheme} proxies")
    return {
        "scheme": "socks5" if cfg.scheme == "socks5h" else cfg.scheme,
        "hostname": cfg.host,
        "port": cfg.port,
        "username": cfg.username,
        "password": cfg.password,
    }


# -- aiohttp (Discord) -------------------------------------------------------


def aiohttp_connector(
    cfg: Optional[ProxyConfig], limit: int = 100, **kwargs: Any
) -> Any:
    """An aiohttp connector that tunnels every connection through ``cfg``.

    One connector type for all schemes keeps the TLS of the proxy apart
    from the TLS of the service: aiohttp's own ``proxy=`` would check the
    certificates of both with the same context. A connector belongs to one
    session and is closed with it, so call this once per session.

    ``limit`` caps simultaneous connections like ``TCPConnector(limit=)``;
    the default matches aiohttp's, pass ``0`` for no cap. Further keyword
    arguments (such as ``family``) go to the connector unchanged.
    """
    if cfg is None:
        return None
    if cfg.scheme == "mtproto":
        raise ValueError("An MTProxy can only carry Telegram traffic")
    from aiohttp_socks import ProxyConnector, ProxyType

    proxy_type = {
        "socks4": ProxyType.SOCKS4,
        "socks5": ProxyType.SOCKS5,
        "socks5h": ProxyType.SOCKS5,
        "http": ProxyType.HTTP,
        "https": ProxyType.HTTP,
    }[cfg.scheme]
    return ProxyConnector(
        proxy_type=proxy_type,
        host=cfg.host,
        port=cfg.port,
        username=cfg.username,
        password=cfg.password,
        rdns=cfg.scheme in ("socks5h", "http", "https"),
        proxy_ssl=proxy_ssl_context(cfg) if cfg.scheme == "https" else None,
        limit=limit,
        **kwargs,
    )


# -- requests (GitHub, GitLab) -------------------------------------------------------


def requests_proxies(cfg: ProxyConfig) -> Dict[str, str]:
    """The ``proxies`` mapping of a ``requests.Session``."""
    if cfg.scheme == "mtproto":
        raise ValueError("An MTProxy can only carry Telegram traffic")
    return {"http": cfg.url(), "https": cfg.url()}


def requests_adapter(cfg: Optional[ProxyConfig], **kwargs: Any) -> Any:
    """An ``HTTPAdapter`` that checks an ``https`` proxy with its own context.

    ``requests`` has no setting for the proxy's certificate; urllib3 does
    (``proxy_ssl_context``), so the adapter passes it through. Other
    schemes get a plain adapter.
    """
    from requests.adapters import HTTPAdapter

    if cfg is None or cfg.scheme != "https":
        return HTTPAdapter(**kwargs)

    context = proxy_ssl_context(cfg)

    class _HttpsProxyAdapter(HTTPAdapter):
        def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
            proxy_kwargs.setdefault("proxy_ssl_context", context)
            return super().proxy_manager_for(proxy, **proxy_kwargs)

    return _HttpsProxyAdapter(**kwargs)
