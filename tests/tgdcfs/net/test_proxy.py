# mypy: disable-error-code="union-attr,index"
"""Parsing of the ``proxy`` block and the per-library mappings."""

import base64
import socket
import ssl

import pytest

from tgdcfs.config import Config
from tgdcfs.net.proxy import (
    ProxiesConfig,
    ProxyConfig,
    aiohttp_connector,
    normalize_mtproxy_secret,
    parse_proxy,
    proxy_ssl_context,
    pyrogram_proxy,
    requests_adapter,
    requests_proxies,
    telethon_client_kwargs,
)

PLAIN_SECRET = "0123456789abcdef0123456789abcdef"
DD_SECRET = "dd" + PLAIN_SECRET
EE_SECRET = "ee" + PLAIN_SECRET + "676f6f676c652e636f6d"  # + "google.com"


def p(value, where="proxy.x"):
    return parse_proxy(value, where)


class TestParseUrl:
    @pytest.mark.parametrize("scheme", ["socks4", "socks5", "socks5h", "http", "https"])
    def test_schemes(self, scheme):
        cfg = p(f"{scheme}://proxy.example:1080")
        assert cfg == ProxyConfig(scheme=scheme, host="proxy.example", port=1080)

    def test_scheme_is_case_insensitive(self):
        assert p("SOCKS5://h:1").scheme == "socks5"

    def test_credentials_are_percent_decoded(self):
        cfg = p("socks5://us%40er:p%3Aa%2Fss%40@h:1080")
        assert cfg.username == "us@er"
        assert cfg.password == "p:a/ss@"

    def test_user_without_password(self):
        cfg = p("http://user@h:3128")
        assert cfg.username == "user"
        assert cfg.password is None

    def test_ipv6_host(self):
        cfg = p("socks5://[::1]:1080")
        assert cfg.host == "::1"
        assert cfg.url() == "socks5://[::1]:1080"

    @pytest.mark.parametrize("value", [None, "none", "NONE", "direct", "", "  "])
    def test_direct(self, value):
        assert p(value) is None

    @pytest.mark.parametrize(
        "value, message",
        [
            ("ftp://h:1", "unknown proxy scheme 'ftp'"),
            ("h:1080", "unknown proxy scheme 'h'"),
            ("proxy.example", "has no scheme"),
            ("socks5://h", "has no port"),
            ("socks5://:1080", "has no host"),
            ("socks5://h:0", "out of range"),
            ("socks5://h:70000", "invalid proxy url"),
            ("socks5://h:1080/path", "has no path"),
            ("http://h:1080?x=1", "unexpected query"),
            ("socks4://u:pw@h:1080", "SOCKS4 has no password"),
        ],
    )
    def test_invalid(self, value, message):
        with pytest.raises(ValueError, match=message):
            p(value)

    def test_error_names_the_config_path(self):
        with pytest.raises(ValueError, match=r"^proxy\.discord: "):
            parse_proxy("ftp://h:1", "proxy.discord")

    def test_wrong_type(self):
        with pytest.raises(ValueError, match="expected a proxy URL"):
            p(1080)


class TestMTProxy:
    def test_mtproto_url_plain(self):
        cfg = p(f"mtproto://mt.example:443?secret={PLAIN_SECRET}")
        assert cfg.scheme == "mtproto"
        assert (cfg.host, cfg.port, cfg.secret) == ("mt.example", 443, PLAIN_SECRET)
        assert cfg.secret_kind == "plain"
        assert not cfg.randomized_padding

    def test_mtproto_url_dd(self):
        cfg = p(f"mtproto://mt.example:443?secret={DD_SECRET.upper()}")
        assert cfg.secret == DD_SECRET
        assert cfg.secret_kind == "dd"
        assert cfg.randomized_padding

    @pytest.mark.parametrize(
        "link",
        [
            "tg://proxy?server=mt.example&port=443&secret={s}",
            "https://t.me/proxy?server=mt.example&port=443&secret={s}",
            "http://telegram.me/proxy/?server=mt.example&port=443&secret={s}",
        ],
    )
    def test_share_links(self, link):
        cfg = p(link.format(s=DD_SECRET))
        assert (cfg.scheme, cfg.host, cfg.port, cfg.secret) == (
            "mtproto",
            "mt.example",
            443,
            DD_SECRET,
        )

    def test_base64_secret(self):
        b64 = base64.urlsafe_b64encode(bytes.fromhex(DD_SECRET)).decode().rstrip("=")
        assert normalize_mtproxy_secret(b64) == DD_SECRET

    def test_base64_secret_of_hex_digits_only(self):
        # 16 bytes whose unpadded base64 form happens to be hex digits.
        raw = base64.urlsafe_b64decode("0123456789abcdef012345==")
        b64 = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        assert normalize_mtproxy_secret(b64) == raw.hex()

    def test_standard_base64_secret_with_plus_in_url(self):
        # Standard base64 keeps '+' and '/'; '+' must not turn into a space.
        raw = bytes.fromhex(PLAIN_SECRET[:-2] + "fb")
        b64 = base64.b64encode(raw).decode().rstrip("=")
        assert "+" in b64
        cfg = p(f"mtproto://mt.example:443?secret={b64}")
        assert cfg.secret == raw.hex()
        cfg = p(f"tg://proxy?server=mt.example&port=443&secret={b64}")
        assert cfg.secret == raw.hex()

    def test_percent_encoded_secret_in_url(self):
        raw = bytes.fromhex(PLAIN_SECRET[:-2] + "fb")
        b64 = base64.b64encode(raw).decode().rstrip("=")
        quoted = b64.replace("+", "%2B").replace("/", "%2F")
        assert p(f"mtproto://mt.example:443?secret={quoted}").secret == raw.hex()

    def test_hex_looking_base64_starting_with_ee(self):
        # 22 hex digits read as hex give 11 bytes starting with 0xee; the
        # base64 reading is a valid 16-byte secret and must win.
        value = "ee0123456789abcdef0123"
        raw = base64.urlsafe_b64decode(value + "==")
        assert len(raw) == 16
        assert normalize_mtproxy_secret(value) == raw.hex()

    @pytest.mark.parametrize("prefix", ["dd", "ee"])
    def test_plain_secret_with_reserved_first_byte_is_rejected(self, prefix):
        # 16 bytes: a plain secret, but Telethon would strip the prefix.
        secret = prefix + PLAIN_SECRET[2:]
        with pytest.raises(
            ValueError, match=f"16-byte MTProxy secret starting with '{prefix}'"
        ):
            p(f"mtproto://mt.example:443?secret={secret}")

    def test_secret_kind_follows_length(self):
        cfg = ProxyConfig(
            scheme="mtproto", host="h", port=1, secret="dd" + PLAIN_SECRET[2:]
        )
        assert cfg.secret_kind == "plain"

    def test_fake_tls_secret_is_rejected(self):
        with pytest.raises(ValueError, match="fake-TLS"):
            p(f"mtproto://mt.example:443?secret={EE_SECRET}")

    @pytest.mark.parametrize("secret", ["abcd", "dd" + "00" * 20, "zz!!"])
    def test_invalid_secret(self, secret):
        with pytest.raises(ValueError, match="MTProxy secret"):
            p(f"mtproto://mt.example:443?secret={secret}")

    def test_missing_secret(self):
        with pytest.raises(ValueError, match="secret is missing"):
            p("mtproto://mt.example:443")

    def test_link_needs_all_parameters(self):
        with pytest.raises(ValueError, match="server, port and secret"):
            p(f"tg://proxy?server=mt.example&secret={DD_SECRET}")

    def test_mtproto_has_no_credentials(self):
        with pytest.raises(ValueError, match="no user name or password"):
            p(f"mtproto://u:pw@mt.example:443?secret={DD_SECRET}")


class TestMapping:
    def test_password_env(self, monkeypatch):
        monkeypatch.setenv("PROXY_PW", "s3cret")
        cfg = p({"url": "socks5://user@h:1080", "password_env": "PROXY_PW"})
        assert cfg.password == "s3cret"

    def test_password_env_missing(self, monkeypatch):
        monkeypatch.delenv("PROXY_PW", raising=False)
        with pytest.raises(ValueError, match="PROXY_PW is not set"):
            p({"url": "socks5://user@h:1080", "password_env": "PROXY_PW"})

    def test_password_file(self, tmp_path):
        path = tmp_path / "pw"
        path.write_text("from-file\n")
        cfg = p({"url": "http://user@h:3128", "password_file": str(path)})
        assert cfg.password == "from-file"

    def test_password_file_missing(self, tmp_path):
        with pytest.raises(ValueError, match="cannot read"):
            p({"url": "http://user@h:3128", "password_file": str(tmp_path / "x")})

    def test_only_one_password_source(self, monkeypatch):
        monkeypatch.setenv("PROXY_PW", "x")
        with pytest.raises(ValueError, match="set only one of"):
            p({"url": "http://u@h:1", "password": "a", "password_env": "PROXY_PW"})

    def test_password_needs_user(self):
        with pytest.raises(ValueError, match="needs a user name"):
            p({"url": "http://h:1", "password": "a"})

    def test_password_not_twice(self):
        with pytest.raises(ValueError, match="both in the url"):
            p({"url": "http://u:x@h:1", "password": "a"})

    def test_secret_env(self, monkeypatch):
        monkeypatch.setenv("MT_SECRET", DD_SECRET)
        cfg = p({"url": "mtproto://mt.example:443", "secret_env": "MT_SECRET"})
        assert cfg.secret == DD_SECRET

    def test_secret_file_on_share_link(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text(PLAIN_SECRET + "\n")
        cfg = p(
            {
                "url": "tg://proxy?server=mt.example&port=443",
                "secret_file": str(path),
            }
        )
        assert cfg.secret == PLAIN_SECRET

    @pytest.mark.parametrize(
        "url",
        [
            f"mtproto://mt.example:443?secret={DD_SECRET}",
            f"tg://proxy?server=mt.example&port=443&secret={DD_SECRET}",
        ],
    )
    def test_secret_in_url_and_mapping_is_rejected(self, url):
        with pytest.raises(ValueError, match="set both in the url"):
            p({"url": url, "secret": PLAIN_SECRET})

    def test_secret_only_for_mtproto(self):
        with pytest.raises(ValueError, match="only used by mtproto"):
            p({"url": "socks5://h:1", "secret": PLAIN_SECRET})

    def test_ca_file_and_verify(self, tmp_path):
        ca = tmp_path / "ca.pem"
        ca.write_text("x")
        cfg = p({"url": "https://h:3129", "ca_file": str(ca), "verify": False})
        assert cfg.ca_file == str(ca)
        assert cfg.verify is False

    def test_ca_file_must_exist(self, tmp_path):
        with pytest.raises(ValueError, match="does not exist"):
            p({"url": "https://h:3129", "ca_file": str(tmp_path / "nope.pem")})

    def test_tls_options_only_for_https(self):
        with pytest.raises(ValueError, match="only apply to https"):
            p({"url": "http://h:3128", "verify": False})

    def test_verify_must_be_bool(self):
        with pytest.raises(ValueError, match="true or false"):
            p({"url": "https://h:3129", "verify": "no"})

    def test_unknown_key(self):
        with pytest.raises(ValueError, match="unknown key"):
            p({"url": "http://h:1", "pasword": "typo"})

    def test_url_required(self):
        with pytest.raises(ValueError, match=r"\.url is required"):
            p({"password": "x"})

    def test_url_none(self):
        assert p({"url": "none"}) is None


class TestMasking:
    def test_password_is_masked(self):
        cfg = p("socks5://user:secret@h:1080")
        assert cfg.masked() == "socks5://user:***@h:1080"
        assert "secret" not in repr(cfg)
        assert cfg.url() == "socks5://user:secret@h:1080"

    def test_mtproxy_secret_is_masked(self):
        cfg = p(f"mtproto://mt.example:443?secret={DD_SECRET}")
        assert cfg.masked() == "mtproto://mt.example:443 (dd secret)"
        assert PLAIN_SECRET not in repr(cfg)

    def test_url_quotes_credentials(self):
        cfg = ProxyConfig(
            scheme="http", host="h", port=1, username="a@b", password="c:d"
        )
        assert cfg.url() == "http://a%40b:c%3Ad@h:1"
        assert p(cfg.url()) == cfg


class TestProxiesConfig:
    def test_empty(self):
        assert ProxiesConfig.from_dict(None) == ProxiesConfig()
        assert ProxiesConfig.from_dict({}) == ProxiesConfig()

    def test_default_applies_to_all(self):
        proxies = ProxiesConfig.from_dict({"default": "socks5h://h:1080"})
        assert proxies.telegram == proxies.discord == proxies.github
        assert proxies.github.scheme == "socks5h"

    def test_per_service_and_none(self):
        proxies = ProxiesConfig.from_dict(
            {
                "default": "socks5://h:1080",
                "discord": "https://d:3129",
                "github": "none",
                "telegram": None,
            }
        )
        assert proxies.discord.scheme == "https"
        assert proxies.github is None
        assert proxies.telegram is None

    def test_unknown_service(self):
        with pytest.raises(ValueError, match="unknown key"):
            ProxiesConfig.from_dict({"dropbox": "socks5://h:1"})

    def test_gitlab_has_its_own_proxy_and_follows_default(self):
        own = ProxiesConfig.from_dict({"gitlab": "socks5://h:1"})
        assert own.gitlab is not None and own.github is None
        default = ProxiesConfig.from_dict({"default": "http://h:2"})
        assert default.gitlab == default.github

    def test_not_a_mapping(self):
        with pytest.raises(ValueError, match="expected a mapping"):
            ProxiesConfig.from_dict("socks5://h:1")  # type: ignore[arg-type]

    def test_mtproxy_only_for_telegram(self):
        mt = f"mtproto://mt.example:443?secret={DD_SECRET}"
        assert ProxiesConfig.from_dict({"telegram": mt}).telegram.scheme == "mtproto"
        with pytest.raises(ValueError, match=r"proxy\.default: an MTProxy"):
            ProxiesConfig.from_dict({"default": mt})
        with pytest.raises(ValueError, match=r"proxy\.discord: an MTProxy"):
            ProxiesConfig.from_dict({"discord": mt})
        with pytest.raises(ValueError, match=r"proxy\.github: an MTProxy"):
            ProxiesConfig.from_dict({"github": mt})

    @pytest.mark.parametrize(
        "value",
        ["https://h:3129", f"mtproto://mt.example:443?secret={DD_SECRET}"],
    )
    def test_pyrogram_rejects_https_and_mtproto(self, value):
        with pytest.raises(ValueError, match="need 'lib: telethon'"):
            ProxiesConfig.from_dict({"telegram": value}, telegram_lib="pyrogram")
        # Fine with Telethon.
        ProxiesConfig.from_dict({"telegram": value}, telegram_lib="telethon")

    def test_pyrogram_rejects_https_default(self):
        with pytest.raises(ValueError, match=r"^proxy\.default: https"):
            ProxiesConfig.from_dict({"default": "https://h:1"}, telegram_lib="pyrogram")
        # Unless Telegram is opted out.
        proxies = ProxiesConfig.from_dict(
            {"default": "https://h:1", "telegram": "none"}, telegram_lib="pyrogram"
        )
        assert proxies.telegram is None

    def test_verify_false_is_logged(self, caplog):
        ProxiesConfig.from_dict({"discord": {"url": "https://h:1", "verify": False}})
        assert "is not verified" in caplog.text

    def test_log_summary_masks(self, caplog):
        caplog.set_level("INFO")
        ProxiesConfig.from_dict({"github": "http://u:pw@h:1"}).log_summary()
        assert "Github: using proxy http://u:***@h:1" in caplog.text
        assert "pw" not in caplog.text


class TestConfigIntegration:
    BASE = {
        "backends": {
            "telegram": {
                "api_id": 1,
                "api_hash": "x",
                "bot": {"token": "1:a", "session_file": "bot.session"},
            }
        },
        "stores": {"tg": {"backend": "telegram", "channel": "-100"}},
        "filesystems": {"default": {"primary": "tg"}},
        "tgdcfs": {
            "users": {},
            "jwt": {"secret": "jwt_secret", "algorithm": "HS256", "life": 3600},
            "server": {"host": "0.0.0.0", "port": 8080},
        },
    }

    def test_without_block(self):
        assert Config.from_dict(dict(self.BASE)).proxy == ProxiesConfig()

    def test_with_block(self):
        cfg = Config.from_dict({**self.BASE, "proxy": {"telegram": "socks5://h:1080"}})
        assert cfg.proxy.telegram.host == "h"
        assert cfg.proxy.discord is None

    def test_uses_the_telegram_lib(self):
        data = {
            **self.BASE,
            "backends": {
                "telegram": {**self.BASE["backends"]["telegram"], "lib": "pyrogram"}
            },
            "proxy": {"telegram": "https://h:1"},
        }
        with pytest.raises(ValueError, match="lib: telethon"):
            Config.from_dict(data)


class TestTelethonMapping:
    def test_direct(self):
        assert telethon_client_kwargs(None) == {}

    @pytest.mark.parametrize(
        "url, proxy_type, rdns",
        [
            ("socks5://u:pw@h:1080", "socks5", False),
            ("socks5h://u:pw@h:1080", "socks5", True),
            ("socks4://u@h:1080", "socks4", False),
            ("http://u:pw@h:1080", "http", False),
        ],
    )
    def test_socks_and_http(self, url, proxy_type, rdns):
        kwargs = telethon_client_kwargs(p(url))
        assert set(kwargs) == {"proxy"}
        assert kwargs["proxy"]["proxy_type"] == proxy_type
        assert kwargs["proxy"]["addr"] == "h"
        assert kwargs["proxy"]["port"] == 1080
        assert kwargs["proxy"]["username"] == "u"
        assert kwargs["proxy"]["rdns"] is rdns

    def test_https_uses_own_connection_class(self):
        from tgdcfs.backends.telegram.impl.telethon_proxy import (
            ConnectionTcpFullHttpsProxy,
        )

        cfg = p("https://u:pw@h:3129")
        kwargs = telethon_client_kwargs(cfg)
        assert kwargs == {"connection": ConnectionTcpFullHttpsProxy, "proxy": cfg}

    def test_mtproxy_plain(self):
        from telethon.network.connection import ConnectionTcpMTProxyIntermediate

        kwargs = telethon_client_kwargs(p(f"mtproto://mt:443?secret={PLAIN_SECRET}"))
        assert kwargs == {
            "connection": ConnectionTcpMTProxyIntermediate,
            "proxy": ("mt", 443, PLAIN_SECRET),
        }

    def test_mtproxy_dd(self):
        from telethon.network.connection import (
            ConnectionTcpMTProxyRandomizedIntermediate,
        )

        kwargs = telethon_client_kwargs(p(f"mtproto://mt:443?secret={DD_SECRET}"))
        assert kwargs["connection"] is ConnectionTcpMTProxyRandomizedIntermediate
        # Telethon accepts the dd-prefixed hex secret as it is.
        assert kwargs["connection"].normalize_secret(
            kwargs["proxy"][2]
        ) == bytes.fromhex(PLAIN_SECRET)

    def test_telethon_accepts_the_proxy_dict(self):
        from telethon.network.connection.connection import Connection

        parsed = Connection._parse_proxy(
            **telethon_client_kwargs(p("socks5h://u:pw@h:1"))["proxy"]
        )
        # python-socks layout: (type, addr, port, username, password, rdns)
        assert parsed[1:] == ("h", 1, "u", "pw", True)


class TestPyrogramMapping:
    def test_direct(self):
        assert pyrogram_proxy(None) is None

    @pytest.mark.parametrize(
        "url, scheme",
        [
            ("socks5h://u:pw@h:1", "socks5"),
            ("socks4://h:1", "socks4"),
            ("http://h:1", "http"),
        ],
    )
    def test_schemes(self, url, scheme):
        proxy = pyrogram_proxy(p(url))
        assert proxy["scheme"] == scheme
        assert proxy["hostname"] == "h"
        assert proxy["port"] == 1

    def test_pyrofork_knows_the_schemes(self):
        from pyrogram.connection.transport.tcp.tcp import proxy_type_by_scheme

        for url in ("socks5h://h:1", "socks4://h:1", "http://h:1"):
            assert pyrogram_proxy(p(url))["scheme"].upper() in proxy_type_by_scheme

    @pytest.mark.parametrize(
        "url", ["https://h:1", f"mtproto://h:1?secret={DD_SECRET}"]
    )
    def test_unsupported(self, url):
        with pytest.raises(ValueError, match="does not support"):
            pyrogram_proxy(p(url))


class TestAiohttpMapping:
    def test_direct(self):
        assert aiohttp_connector(None) is None

    @pytest.mark.parametrize(
        "url, proxy_type, rdns, tls",
        [
            ("socks5://h:1", "SOCKS5", False, False),
            ("socks5h://h:1", "SOCKS5", True, False),
            ("socks4://h:1", "SOCKS4", False, False),
            ("http://h:1", "HTTP", True, False),
            ("https://u:pw@h:1", "HTTP", True, True),
        ],
    )
    async def test_connector(self, url, proxy_type, rdns, tls):
        connector = aiohttp_connector(p(url))
        try:
            assert connector._proxy_type.name == proxy_type
            assert connector._proxy_host == "h"
            assert connector._proxy_port == 1
            assert connector._rdns is rdns
            assert isinstance(connector._proxy_ssl, ssl.SSLContext) is tls
        finally:
            await connector.close()

    async def test_connection_limit(self):
        connector = aiohttp_connector(p("socks5://h:1"))
        try:
            assert connector.limit == 100
        finally:
            await connector.close()
        connector = aiohttp_connector(p("socks5://h:1"), limit=0)
        try:
            assert connector.limit == 0
        finally:
            await connector.close()

    async def test_extra_connector_arguments(self):
        connector = aiohttp_connector(p("socks5://h:1"), family=socket.AF_INET)
        try:
            assert connector._family == socket.AF_INET
        finally:
            await connector.close()

    def test_mtproxy(self):
        with pytest.raises(ValueError, match="only carry Telegram"):
            aiohttp_connector(p(f"mtproto://h:1?secret={DD_SECRET}"))


class TestRequestsMapping:
    def test_proxies(self):
        assert requests_proxies(p("socks5h://u:p%40ss@h:1")) == {
            "http": "socks5h://u:p%40ss@h:1",
            "https": "socks5h://u:p%40ss@h:1",
        }

    def test_plain_adapter(self):
        adapter = requests_adapter(p("socks5://h:1"), max_retries=3)
        assert type(adapter).__name__ == "HTTPAdapter"
        assert adapter.max_retries.total == 3

    def test_https_adapter_passes_proxy_context(self):
        adapter = requests_adapter(p("https://h:3129"))
        manager = adapter.proxy_manager_for("https://h:3129")
        assert isinstance(manager.proxy_ssl_context, ssl.SSLContext)


class TestSslContext:
    def test_default_verifies(self):
        ctx = proxy_ssl_context(p("https://h:1"))
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname

    def test_verify_false(self):
        ctx = proxy_ssl_context(p({"url": "https://h:1", "verify": False}))
        assert ctx.verify_mode == ssl.CERT_NONE
        assert not ctx.check_hostname
