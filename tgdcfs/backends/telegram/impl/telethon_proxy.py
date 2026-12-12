"""Telethon connection through an ``https`` proxy (TLS to the proxy).

Telethon opens proxied connections through the python-socks v1 API, which
returns a plain socket and cannot wrap the connection *to* the proxy in
TLS. This connection class opens the tunnel with the v2 API instead
(``proxy_ssl``) and hands the resulting streams to Telethon.

``Connection._connect`` is private to Telethon. The override mirrors the
base implementation closely and relies on ``_ip``, ``_port``, ``_proxy``,
``_local_addr``, ``_reader``, ``_writer``, ``_codec``, ``packet_codec`` and
``_init_conn``; ``TestTelethonHttpsProxy`` in ``tests/tgdcfs/net/test_tunnel.py``
fails if Telethon changes any of them.
"""

from __future__ import annotations

import ssl as ssl_mod
from typing import Optional

from python_socks import ProxyType
from python_socks.async_.asyncio.v2 import Proxy as AsyncioProxyV2
from telethon.network.connection import ConnectionTcpFull

from tgdcfs.net.proxy import ProxyConfig, proxy_ssl_context

# Same default as python-socks; Telethon passes its own when it has one.
CONNECT_TIMEOUT = 60.0


class ConnectionTcpFullHttpsProxy(ConnectionTcpFull):
    """``ConnectionTcpFull`` tunnelled through an HTTPS (CONNECT) proxy.

    ``proxy`` is the :class:`ProxyConfig` itself; Telethon only stores it
    and passes it on to every connection it opens (main sender, exported
    senders for other DCs), so all of them use the tunnel.
    """

    async def _connect(
        self, timeout: Optional[float] = None, ssl: Optional[ssl_mod.SSLContext] = None
    ) -> None:
        cfg = self._proxy
        if not isinstance(cfg, ProxyConfig) or cfg.scheme != "https":
            raise TypeError(
                "ConnectionTcpFullHttpsProxy needs an https ProxyConfig as proxy"
            )
        # Same local address forms as Telethon's base implementation.
        local_addr = self._local_addr
        if isinstance(local_addr, str):
            local_addr = (local_addr, 0)
        elif local_addr is not None and not (
            isinstance(local_addr, tuple) and len(local_addr) == 2
        ):
            raise ValueError(f"Unknown local address format: {local_addr}")
        proxy = AsyncioProxyV2(
            proxy_type=ProxyType.HTTP,
            host=cfg.host,
            port=cfg.port,
            username=cfg.username,
            password=cfg.password,
            proxy_ssl=proxy_ssl_context(cfg),
        )
        stream = await proxy.connect(
            dest_host=self._ip,
            dest_port=self._port,
            dest_ssl=ssl if isinstance(ssl, ssl_mod.SSLContext) else None,
            timeout=timeout or CONNECT_TIMEOUT,
            local_addr=local_addr,
        )
        self._reader, self._writer = stream.reader, stream.writer

        self._codec = self.packet_codec(self)
        self._init_conn()
        await self._writer.drain()
