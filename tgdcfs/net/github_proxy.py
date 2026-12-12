"""Route PyGithub through the configured GitHub proxy.

PyGithub has no proxy argument. Its only public hook is
``Requester.injectConnectionClasses``, which swaps the connection classes
for every ``Github`` instance in the process. That fits: ``proxy.github``
is a single setting for the whole process anyway.

The hook also switches PyGithub to a new connection object per request,
which would mean a new ``requests.Session`` (and a new TLS handshake with
the proxy) for every API call. The classes below therefore share one
session, created on first use, and never close it themselves.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Optional

import requests
from github.Requester import (
    HTTPRequestsConnectionClass,
    HTTPSRequestsConnectionClass,
    Requester,
)

from tgdcfs.net.proxy import ProxyConfig, requests_adapter, requests_proxies

_lock = threading.Lock()
_proxy: Optional[ProxyConfig] = None
_session: Optional[requests.Session] = None


def install_github_proxy(proxy: Optional[ProxyConfig]) -> None:
    """Make every ``Github`` instance use ``proxy``; ``None`` undoes it."""
    global _proxy, _session
    with _lock:
        if proxy == _proxy:
            return
        if _session is not None:
            _session.close()
            _session = None
        _proxy = proxy
        if proxy is None:
            Requester.resetConnectionClasses()
        else:
            Requester.injectConnectionClasses(
                _ProxiedHTTPConnection, _ProxiedHTTPSConnection
            )


def _env_ca_bundle() -> Optional[str]:
    """The CA bundle from REQUESTS_CA_BUNDLE / CURL_CA_BUNDLE, if any.

    trust_env=False stops requests from reading these variables, which
    PyGithub's own sessions honour.
    """
    return os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE")


def _apply_env_ca_bundle(connection: Any) -> None:
    """Keep the CA bundle variables working for proxied connections.

    PyGithub passes ``verify=self.verify`` (default ``True``) with every
    request, and a request-level value wins over ``session.verify``. So the
    bundle has to go on the connection object, and only where PyGithub
    still has its default: an explicit ``verify`` given to ``Github`` wins.
    """
    if connection.verify is True:
        ca_bundle = _env_ca_bundle()
        if ca_bundle:
            connection.verify = ca_bundle


def _shared_session(retry: Any, pool_size: int) -> requests.Session:
    global _session
    with _lock:
        if _session is None:
            if _proxy is None:
                raise RuntimeError("install_github_proxy was not called")
            session = requests.Session()
            # Same as PyGithub: keeps requests from falling back to ~/.netrc.
            session.auth = Requester.noopAuth
            # Only the config decides about proxies, not HTTPS_PROXY & co.
            session.trust_env = False
            session.proxies = requests_proxies(_proxy)
            adapter = requests_adapter(
                _proxy,
                max_retries=retry,
                pool_connections=pool_size,
                pool_maxsize=pool_size,
            )
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            _session = session
        return _session


class _ProxiedHTTPSConnection(HTTPSRequestsConnectionClass):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.session.close()
        self.session = _shared_session(self.retry, self.pool_size)
        _apply_env_ca_bundle(self)

    def close(self) -> None:
        # The session is shared by every connection object; keep it open.
        pass


class _ProxiedHTTPConnection(HTTPRequestsConnectionClass):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.session.close()
        self.session = _shared_session(self.retry, self.pool_size)
        _apply_env_ca_bundle(self)

    def close(self) -> None:
        pass
