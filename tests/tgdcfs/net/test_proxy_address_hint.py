import asyncio
import socket

import pytest

from tgdcfs.net.proxy import ProxyConfig, proxy_address_hint


def proxy(host: str) -> ProxyConfig:
    return ProxyConfig(scheme="socks5h", host=host, port=40000)


@pytest.fixture
def lookup(monkeypatch):
    """Replace the DNS lookup; an exception as the result is raised."""

    def install(result):
        async def getaddrinfo(*args, **kwargs):
            if isinstance(result, BaseException):
                raise result
            return result

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)

    return install


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.1.1", "::1", "LocalHost"])
async def test_loopback(host):
    hint = await proxy_address_hint(proxy(host))
    assert f"{host} is the container itself" in hint


async def test_docker_host_name_missing(lookup):
    lookup(socket.gaierror(-2, "Name or service not known"))
    hint = await proxy_address_hint(proxy("host.docker.internal"))
    assert "cannot be resolved" in hint
    assert "--add-host=host.docker.internal:host-gateway" in hint


async def test_other_unresolvable_name(lookup):
    lookup(socket.gaierror(-2, "Name or service not known"))
    hint = await proxy_address_hint(proxy("proxy.example"))
    assert "'proxy.example' cannot be resolved" in hint
    assert "--add-host" not in hint


@pytest.mark.parametrize("result", [[], OSError("network down"), TimeoutError()])
async def test_no_hint_when_the_address_is_not_the_problem(lookup, result):
    lookup(result)
    assert await proxy_address_hint(proxy("proxy.example")) == ""
