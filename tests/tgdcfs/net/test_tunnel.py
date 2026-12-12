"""End-to-end tunnels through a local HTTPS (CONNECT) proxy.

The proxy runs in the test with a self-signed certificate, so the TLS to
the proxy, the CONNECT handshake and the proxy authentication are all
exercised for real, without Telegram or Discord.
"""

import asyncio
import base64
import datetime
import inspect
import ipaddress
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import aiohttp
import pytest
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from telethon.network.connection import ConnectionTcpFull
from telethon.network.connection.connection import Connection

from tgdcfs.backends.telegram.impl.telethon_proxy import ConnectionTcpFullHttpsProxy
from tgdcfs.net.proxy import aiohttp_connector, parse_proxy

USER, PASSWORD = "proxy-user", "p@ss:word"


@dataclass
class ConnectProxy:
    port: int = 0
    tunnels: List[Tuple[str, Optional[str]]] = field(default_factory=list)


def _self_signed(tmp_path) -> Tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_file = tmp_path / "proxy.pem"
    key_file = tmp_path / "proxy.key"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return str(cert_file), str(key_file)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


@pytest.fixture
def certificate(tmp_path):
    return _self_signed(tmp_path)


@pytest.fixture
async def https_proxy(certificate):
    """A CONNECT proxy behind TLS that records every tunnel it opens."""
    import ssl

    cert_file, key_file = certificate
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert_file, key_file)
    state = ConnectProxy()
    tasks: List[asyncio.Task] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        lines = head.split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        auth = next(
            (
                line.split(":", 1)[1].strip()
                for line in lines[1:]
                if line.lower().startswith("proxy-authorization:")
            ),
            None,
        )
        state.tunnels.append((target, auth))
        expected = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
        if method != "CONNECT" or auth != expected:
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        host, port = target.rsplit(":", 1)
        up_reader, up_writer = await asyncio.open_connection(host, int(port))
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        tasks.append(asyncio.ensure_future(_pipe(reader, up_writer)))
        tasks.append(asyncio.ensure_future(_pipe(up_reader, writer)))

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx)
    state.port = server.sockets[0].getsockname()[1]
    yield state
    for task in tasks:
        task.cancel()
    server.close()


@pytest.fixture
async def echo_server():
    async def handle(reader, writer):
        await _pipe(reader, writer)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


def proxy_cfg(port: int, certificate, password: str = PASSWORD):
    cert_file, _ = certificate
    return parse_proxy(
        {
            "url": f"https://{USER}@localhost:{port}",
            "password": password,
            "ca_file": cert_file,
        },
        "proxy.test",
    )


def telethon_loggers():
    return defaultdict(lambda: logging.getLogger("telethon-test"))


class TestTelethonHttpsProxy:
    def test_relies_only_on_known_telethon_internals(self):
        # ConnectionTcpFullHttpsProxy overrides a private method; fail here
        # instead of at runtime when Telethon changes what it builds on.
        params = list(inspect.signature(Connection._connect).parameters)
        assert params == ["self", "timeout", "ssl"]
        conn = ConnectionTcpFull("1.2.3.4", 443, 2, loggers=telethon_loggers())
        for attr in (
            "_ip",
            "_port",
            "_proxy",
            "_local_addr",
            "_reader",
            "_writer",
            "_codec",
        ):
            assert hasattr(conn, attr), attr
        assert callable(conn.packet_codec)
        assert callable(conn._init_conn)

    async def test_packets_go_through_the_tunnel(
        self, https_proxy, echo_server, certificate
    ):
        conn = ConnectionTcpFullHttpsProxy(
            "127.0.0.1",
            echo_server,
            2,
            loggers=telethon_loggers(),
            proxy=proxy_cfg(https_proxy.port, certificate),
        )
        await conn.connect(timeout=5)
        try:
            # The full codec frames the payload (length, seq, CRC); the echo
            # sends the frame back, so a clean decode proves both directions.
            await conn.send(b"0123456789abcdef")
            assert await asyncio.wait_for(conn.recv(), 5) == b"0123456789abcdef"
        finally:
            await conn.disconnect()

        target, auth = https_proxy.tunnels[0]
        assert target == f"127.0.0.1:{echo_server}"
        assert auth is not None and auth.startswith("Basic ")

    async def test_untrusted_proxy_certificate_fails(self, https_proxy, echo_server):
        cfg = parse_proxy(f"https://{USER}@localhost:{https_proxy.port}", "proxy.t")
        conn = ConnectionTcpFullHttpsProxy(
            "127.0.0.1", echo_server, 2, loggers=telethon_loggers(), proxy=cfg
        )
        with pytest.raises(Exception, match="(?i)certificate"):
            await conn.connect(timeout=5)
        assert https_proxy.tunnels == []

    async def test_wrong_password_fails(self, https_proxy, echo_server, certificate):
        conn = ConnectionTcpFullHttpsProxy(
            "127.0.0.1",
            echo_server,
            2,
            loggers=telethon_loggers(),
            proxy=proxy_cfg(https_proxy.port, certificate, password="wrong"),
        )
        with pytest.raises(Exception, match="407"):
            await conn.connect(timeout=5)

    async def test_needs_an_https_proxy_config(self):
        conn = ConnectionTcpFullHttpsProxy(
            "127.0.0.1", 1, 2, loggers=telethon_loggers(), proxy=("h", 1)
        )
        with pytest.raises(TypeError, match="https ProxyConfig"):
            await conn.connect(timeout=1)


class TestAiohttpHttpsProxy:
    async def test_request_goes_through_the_tunnel(self, https_proxy, certificate):
        async def hello(_: web.Request) -> web.Response:
            return web.Response(text="hello")

        app = web.Application()
        app.router.add_get("/", hello)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            connector = aiohttp_connector(proxy_cfg(https_proxy.port, certificate))
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.get(f"http://127.0.0.1:{port}/") as resp:
                    assert await resp.text() == "hello"
        finally:
            await runner.cleanup()
        assert https_proxy.tunnels[0][0] == f"127.0.0.1:{port}"
