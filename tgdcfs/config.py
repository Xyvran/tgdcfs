import logging
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Literal, Mapping, Optional, Self, TypedDict
from urllib.parse import urlsplit

import yaml

from tgdcfs.backends import BACKEND_NAMES, BACKEND_PREFIXES, make_store_key
from tgdcfs.net.proxy import ProxiesConfig

logger = logging.getLogger(__name__)


def _env_with_legacy_fallback(name: str, legacy_name: str, default: str) -> str:
    """Read ``name`` from the environment, falling back to the tgfs name.

    tgdcfs started as a copy of tgfs, whose deployments set ``TGFS_*``
    variables. Those keep working for now so an existing container can be
    switched to the tgdcfs image without touching its environment; the
    fallback logs a deprecation warning and is scheduled for removal.
    """
    if (value := os.environ.get(name)) is not None:
        return value
    if (value := os.environ.get(legacy_name)) is not None:
        logger.warning(
            f"Environment variable {legacy_name} is deprecated, use {name} instead"
        )
        return value
    return default


DATA_DIR = _env_with_legacy_fallback(
    "TGDCFS_DATA_DIR", "TGFS_DATA_DIR", os.path.expanduser("~/.tgdcfs")
)
CONFIG_FILE = _env_with_legacy_fallback(
    "TGDCFS_CONFIG_FILE", "TGFS_CONFIG_FILE", "config.yaml"
)


@dataclass
class WebDAVConfig:
    host: str
    port: int
    path: str

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(host=data["host"], port=data["port"], path=data["path"])


@dataclass
class ManagerConfig:
    host: str
    port: int

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(host=data["host"], port=data["port"])


@dataclass
class UserConfig:
    password: str
    readonly: bool

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(password=data["password"], readonly=data.get("readonly", False))


@dataclass
class JWTConfig:
    secret: str
    algorithm: str
    life: int

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(
            secret=data["secret"], algorithm=data["algorithm"], life=data["life"]
        )


@dataclass
class EncryptionConfig:
    """Optional at-rest encryption settings.

    ``passphrase_env`` / ``passphrase`` / ``passphrase_file`` are mutually
    exclusive; the loader picks the first one that is set. A file containing
    the passphrase is the recommended option for systemd deployments (pair
    it with a ``LoadCredential=`` unit directive).

    ``master_salt_file`` stores the 16-byte master salt produced on the
    very first run. Back this up alongside your TGDCFS metadata -- without it
    the master key cannot be re-derived even with the correct passphrase.

    ``encrypt_names`` additionally replaces the Telegram-visible document
    name (and the pinned metadata document name) with an AES-GCM
    ciphertext blob, so a passive observer of the channel cannot read
    file or directory names from the document metadata. The plaintext
    name is still stored inside the TGDCFS metadata.json, which is itself
    encrypted at rest, so the WebDAV / manager UI is unaffected.
    """

    enabled: bool
    encrypt_names: bool
    passphrase: Optional[str]
    passphrase_env: Optional[str]
    passphrase_file: Optional[str]
    master_salt_file: str
    chunk_size: int

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "EncryptionConfig":
        if not data:
            return cls(
                enabled=False,
                encrypt_names=False,
                passphrase=None,
                passphrase_env=None,
                passphrase_file=None,
                master_salt_file=expand_path("master.salt"),
                chunk_size=64 * 1024,
            )
        return cls(
            enabled=bool(data.get("enabled", False)),
            encrypt_names=bool(data.get("encrypt_names", False)),
            passphrase=data.get("passphrase"),
            passphrase_env=data.get("passphrase_env"),
            passphrase_file=(
                expand_path(data["passphrase_file"])
                if data.get("passphrase_file")
                else None
            ),
            master_salt_file=expand_path(data.get("master_salt_file", "master.salt")),
            chunk_size=int(data.get("chunk_size", 64 * 1024)),
        )

    def resolve_passphrase(self) -> str:
        """Return the passphrase from whichever source is configured.

        Raises :class:`ValueError` if encryption is enabled but no source
        was configured. Stripping a trailing newline makes the
        ``passphrase_file`` flow forgiving of editors that always add one.
        """
        if self.passphrase_env:
            value = os.environ.get(self.passphrase_env)
            if value is None:
                raise ValueError(
                    f"encryption passphrase env var '{self.passphrase_env}' not set"
                )
            return value
        if self.passphrase_file:
            with open(self.passphrase_file, "r", encoding="utf-8") as fh:
                return fh.read().rstrip("\n")
        if self.passphrase:
            return self.passphrase
        raise ValueError(
            "encryption enabled but no passphrase source configured "
            "(set one of passphrase, passphrase_env, passphrase_file)"
        )


@dataclass
class GithubRepoConfig:
    repo: str
    commit: str
    access_token: str

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return cls(
            repo=data["repo"],
            commit=data["commit"],
            access_token=data["access_token"],
        )


@dataclass
class GitlabRepoConfig:
    """A GitLab project holding the directory tree, on gitlab.com or a
    self-hosted instance (``url``).

    ``ssl_verify`` is ``True``, ``False`` or the path of a CA bundle, for
    instances behind a certificate of their own.
    """

    project: str
    branch: str
    access_token: str
    url: str = "https://gitlab.com"
    ssl_verify: bool | str = True

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        for key in ("project", "branch", "access_token"):
            if not data.get(key):
                raise ValueError(f"gitlab_repo: '{key}' is required")
        ssl_verify = data.get("ssl_verify", True)
        if not isinstance(ssl_verify, (bool, str)):
            raise ValueError(
                "gitlab_repo: 'ssl_verify' must be true, false or a CA bundle path"
            )
        return cls(
            project=str(data["project"]),
            branch=str(data["branch"]),
            access_token=str(data["access_token"]),
            url=str(data.get("url") or "https://gitlab.com").rstrip("/"),
            ssl_verify=ssl_verify,
        )


class MetadataType(Enum):
    PINNED_MESSAGE = "pinned_message"
    GITHUB_REPO = "github_repo"
    GITLAB_REPO = "gitlab_repo"


class MetadataConfigDict(TypedDict, total=False):
    name: str
    type: str
    github_repo: Optional[Dict]
    gitlab_repo: Optional[Dict]
    backends: Optional[Dict]
    writer: Optional[str]
    redundancy: Optional[str]
    routes: Optional[Dict]
    flush_interval_seconds: Optional[float]
    health_interval_seconds: Optional[float]
    auto_promote: Optional[bool]
    watch: Any
    announce_changes: Optional[bool]


@dataclass
class MetadataBackendConfig:
    """One metadata backend of a file system."""

    name: str
    type: MetadataType
    github_repo: Optional[GithubRepoConfig] = None
    gitlab_repo: Optional[GitlabRepoConfig] = None

    @classmethod
    def from_dict(cls, name: str, data: dict) -> Self:
        kind = data.get("type", MetadataType.PINNED_MESSAGE.value)
        if kind == MetadataType.PINNED_MESSAGE.value:
            return cls(name=name, type=MetadataType.PINNED_MESSAGE)
        if kind == MetadataType.GITHUB_REPO.value:
            if not (gh_repo_config := data.get("github_repo")):
                raise ValueError(
                    "GitHub repo configuration is required for GITHUB_REPO type"
                )
            return cls(
                name=name,
                type=MetadataType.GITHUB_REPO,
                github_repo=GithubRepoConfig.from_dict(gh_repo_config),
            )
        if kind == MetadataType.GITLAB_REPO.value:
            if not (gl_repo_config := data.get("gitlab_repo")):
                raise ValueError(
                    "GitLab repo configuration is required for GITLAB_REPO type"
                )
            return cls(
                name=name,
                type=MetadataType.GITLAB_REPO,
                gitlab_repo=GitlabRepoConfig.from_dict(gl_repo_config),
            )
        raise ValueError(
            f"Unknown metadata type: {kind}, available options: "
            f"{', '.join(e.value for e in MetadataType)}"
        )

    @property
    def location(self) -> tuple:
        """What two backends must not share: the same repo and branch
        written by two backends would overwrite each other."""
        if self.github_repo is not None:
            return ("github", self.github_repo.repo, self.github_repo.commit)
        if self.gitlab_repo is not None:
            return (
                "gitlab",
                self.gitlab_repo.url,
                self.gitlab_repo.project,
                self.gitlab_repo.branch,
            )
        return ("pinned_message",)


@dataclass
class ChangeWebhookConfig:
    """Where the changes found by ``metadata.watch`` are posted to.

    Changes are collected until none came in for ``quiet_seconds``. With
    ``on_start`` a call saying ``full`` is made after every start, because
    nobody watched while the server was down.
    """

    url: str
    headers: Dict[str, str] = field(default_factory=dict)
    quiet_seconds: float = 5.0
    on_start: bool = True

    @classmethod
    def from_dict(cls, data: Any, where: str) -> Self:
        if isinstance(data, str):
            data = {"url": data}
        if not isinstance(data, dict):
            raise ValueError(f"{where}: expected a URL or a mapping")
        url = str(data.get("url") or "")
        if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
            raise ValueError(f"{where}.url: an http:// or https:// URL is required")
        headers = data.get("headers") or {}
        if not isinstance(headers, dict):
            raise ValueError(f"{where}.headers: expected a mapping")
        return cls(
            url=url,
            headers={str(k): str(v) for k, v in headers.items()},
            quiet_seconds=_seconds(data, "quiet_seconds", 5.0, where),
            on_start=bool(data.get("on_start", True)),
        )


@dataclass
class MetadataWatchConfig:
    """Follow the changes other instances make while the server runs,
    looking for them every ``interval_seconds``."""

    interval_seconds: float = 10.0
    webhook: Optional[ChangeWebhookConfig] = None

    MIN_INTERVAL = 2.0

    @classmethod
    def from_dict(cls, data: Any, where: str) -> Optional[Self]:
        if data is None or data is False:
            return None
        if data is True:
            return cls()
        if not isinstance(data, dict):
            raise ValueError(f"{where}: expected true, false or a mapping")
        if not data.get("enabled", True):
            return None
        interval = _seconds(data, "interval_seconds", 10.0, where)
        if interval < cls.MIN_INTERVAL:
            raise ValueError(
                f"{where}.interval_seconds: must be at least {cls.MIN_INTERVAL:g}"
            )
        webhook = data.get("webhook")
        return cls(
            interval_seconds=interval,
            webhook=(
                ChangeWebhookConfig.from_dict(webhook, f"{where}.webhook")
                if webhook
                else None
            ),
        )


def _seconds(data: Mapping[str, Any], key: str, default: float, where: str) -> float:
    value: Any = data.get(key)
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{where}.{key}: expected a number of seconds")
    if not 0 < number < float("inf"):
        raise ValueError(f"{where}.{key}: must be greater than 0")
    return number


# Minimum number of backends per route for each ``redundancy`` level.
REDUNDANCY_LEVELS: Dict[str, int] = {"single": 1, "mirror": 2, "triple": 3}


@dataclass
class MetadataRoute:
    """A subtree (``path``, ``/`` for the whole tree) and the backends
    holding it; the first one is the writer."""

    path: str
    backends: List[str]

    @property
    def segments(self) -> List[str]:
        return [part for part in self.path.split("/") if part]


def normalize_route_path(path: object, where: str) -> str:
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError(f"{where}: route '{path}' must start with '/'")
    trimmed = path.rstrip("/") or "/"
    parts = trimmed.split("/")[1:]
    if trimmed != "/" and (not all(parts) or any(p in (".", "..") for p in parts)):
        raise ValueError(f"{where}: route '{path}' is not a clean absolute path")
    return "/" + "/".join(p for p in parts if p)


@dataclass
class MetadataConfig:
    """Where the directory tree of a file system lives.

    The short form names one backend (``type`` plus its settings). The
    long form names several (``backends``) and replicates the tree
    between them: each route (a subtree, ``/`` for the rest) has one
    writer, the first backend listed, and replicas that receive
    snapshots of it every ``flush_interval_seconds``. ``redundancy``
    (``single``, ``mirror``, ``triple``) is the least number of backends
    every route must have. With ``auto_promote`` a replica takes over
    when the writer fails. ``type``/``github_repo`` describe the writer
    of ``/``.

    Several instances on one file system: the one that writes sets
    ``announce_changes`` so files it overwrites are visible in the
    metadata repo, the ones that read set ``watch`` to follow it.
    """

    name: str
    type: MetadataType
    github_repo: Optional[GithubRepoConfig]
    gitlab_repo: Optional[GitlabRepoConfig] = None
    backends: Dict[str, MetadataBackendConfig] = field(default_factory=dict)
    routes: List[MetadataRoute] = field(default_factory=list)
    redundancy: str = "single"
    flush_interval_seconds: float = 5.0
    health_interval_seconds: float = 30.0
    auto_promote: bool = True
    watch: Optional[MetadataWatchConfig] = None
    announce_changes: bool = False

    @property
    def replicated(self) -> bool:
        """Whether more than one backend (or route) is involved."""
        return len(self.backends) > 1 or len(self.routes) > 1

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        name = data.get("name", "default")
        config = cls._backends_from_dict(name, data)
        where = f"filesystems.{name}.metadata"
        config.watch = MetadataWatchConfig.from_dict(
            data.get("watch"), f"{where}.watch"
        )
        config.announce_changes = bool(data.get("announce_changes", False))
        if config.watch is not None:
            if config.replicated:
                # Such a group writes on its own (catching replicas up,
                # promoting one), which only one instance may do.
                raise ValueError(
                    f"{where}.watch: only works with a single metadata backend; "
                    f"give an instance that follows another one just the backend "
                    f"that instance writes to"
                )
            if config.type != MetadataType.GITHUB_REPO:
                raise ValueError(f"{where}.watch: needs a github_repo backend")
        if config.announce_changes and not any(
            config.backends[route.backends[0]].type == MetadataType.GITHUB_REPO
            for route in config.routes
        ):
            raise ValueError(
                f"{where}.announce_changes: needs a github_repo backend as writer"
            )
        return config

    @classmethod
    def _backends_from_dict(cls, name: str, data: Mapping[str, Any]) -> Self:
        if data.get("backends") is None:
            backend = MetadataBackendConfig.from_dict("default", dict(data))
            return cls(
                name=name,
                type=backend.type,
                github_repo=backend.github_repo,
                gitlab_repo=backend.gitlab_repo,
                backends={"default": backend},
                routes=[MetadataRoute(path="/", backends=["default"])],
            )
        return cls._from_long_form(name, data)

    @classmethod
    def _from_long_form(cls, name: str, data: Mapping[str, Any]) -> Self:
        where = f"filesystems.{name}.metadata"
        if data.get("type") or data.get("github_repo") or data.get("gitlab_repo"):
            raise ValueError(
                f"{where}: 'type', 'github_repo' and 'gitlab_repo' belong into "
                f"the entries of 'backends' once 'backends' is used"
            )
        raw_backends = data.get("backends")
        if not isinstance(raw_backends, dict) or not raw_backends:
            raise ValueError(f"{where}.backends: expected a non-empty mapping")
        backends = {
            str(key): MetadataBackendConfig.from_dict(str(key), value or {})
            for key, value in raw_backends.items()
        }

        seen: Dict[tuple, str] = {}
        for backend in backends.values():
            location = backend.location
            if location in seen:
                what = (
                    "only one pinned_message backend fits a file system (it "
                    "lives in the primary store)"
                    if backend.type == MetadataType.PINNED_MESSAGE
                    else "they would overwrite each other"
                )
                raise ValueError(
                    f"{where}.backends: '{seen[location]}' and '{backend.name}' "
                    f"point at the same place; {what}"
                )
            seen[location] = backend.name

        redundancy = str(data.get("redundancy") or "single")
        if redundancy not in REDUNDANCY_LEVELS:
            raise ValueError(
                f"{where}.redundancy: unknown level '{redundancy}', available "
                f"options: {', '.join(REDUNDANCY_LEVELS)}"
            )

        writer = data.get("writer")
        raw_routes = data.get("routes")
        if raw_routes is None:
            first = str(writer) if writer is not None else next(iter(backends))
            if first not in backends:
                raise ValueError(f"{where}.writer: unknown backend '{first}'")
            routes = [
                MetadataRoute(
                    path="/",
                    backends=[first, *(b for b in backends if b != first)],
                )
            ]
        else:
            if writer is not None:
                raise ValueError(
                    f"{where}: with 'routes' the writer of a route is the first "
                    f"backend it lists; drop 'writer'"
                )
            if not isinstance(raw_routes, dict) or not raw_routes:
                raise ValueError(f"{where}.routes: expected a non-empty mapping")
            routes = []
            for path, names in raw_routes.items():
                if isinstance(names, str):
                    names = [names]
                if not isinstance(names, list) or not names:
                    raise ValueError(
                        f"{where}.routes['{path}']: expected a list of backends"
                    )
                routes.append(
                    MetadataRoute(
                        path=normalize_route_path(path, f"{where}.routes"),
                        backends=[str(n) for n in names],
                    )
                )
            routes.sort(key=lambda r: len(r.segments))

        paths = [r.path for r in routes]
        if len(set(paths)) != len(paths):
            raise ValueError(f"{where}.routes: a path is listed twice")
        if "/" not in paths:
            raise ValueError(f"{where}.routes: a route for '/' is required")
        used: Dict[str, str] = {}
        for route in routes:
            if len(set(route.backends)) != len(route.backends):
                raise ValueError(
                    f"{where}.routes['{route.path}']: a backend is listed twice"
                )
            for backend_name in route.backends:
                if backend_name not in backends:
                    raise ValueError(
                        f"{where}.routes['{route.path}']: unknown backend "
                        f"'{backend_name}'"
                    )
                if backend_name in used:
                    raise ValueError(
                        f"{where}.routes: backend '{backend_name}' is used by "
                        f"'{used[backend_name]}' and '{route.path}'; every "
                        f"backend holds exactly one subtree"
                    )
                used[backend_name] = route.path
            if len(route.backends) < REDUNDANCY_LEVELS[redundancy]:
                raise ValueError(
                    f"{where}.routes['{route.path}']: redundancy '{redundancy}' "
                    f"needs at least {REDUNDANCY_LEVELS[redundancy]} backends, "
                    f"got {len(route.backends)}"
                )
        unused = [b for b in backends if b not in used]
        if unused:
            raise ValueError(
                f"{where}.backends: {', '.join(unused)} not used by any route"
            )

        root_writer = backends[routes[0].backends[0]]
        return cls(
            name=name,
            type=root_writer.type,
            github_repo=root_writer.github_repo,
            gitlab_repo=root_writer.gitlab_repo,
            backends=backends,
            routes=routes,
            redundancy=redundancy,
            flush_interval_seconds=_seconds(data, "flush_interval_seconds", 5.0, where),
            health_interval_seconds=_seconds(
                data, "health_interval_seconds", 30.0, where
            ),
            auto_promote=bool(data.get("auto_promote", True)),
        )


@dataclass
class ServerConfig:
    host: str
    port: int

    @classmethod
    def from_dict(cls, data: Dict) -> "ServerConfig":
        return cls(host=data["host"], port=data["port"])


@dataclass
class SFTPConfig:
    """Optional SFTP interface, served next to the HTTP/WebDAV surface.

    It exposes the very same virtual file tree and reuses ``tgdcfs.users``,
    so a readonly user stays readonly here as well. SSH cannot share the
    HTTP socket, hence the separate ``port``.

    ``host_key_file`` is created on first start (ed25519, mode 0600) when
    it is missing. Back it up: without it every restart presents a new
    host key and clients refuse to connect until their known_hosts entry
    is cleared.

    ``authorized_keys_dir`` optionally enables public key authentication.
    It holds one file per user, named after the username and written in
    the usual ``authorized_keys`` format. The user must still exist in
    ``tgdcfs.users`` so the readonly flag keeps applying.

    ``upload_buffer_size_mb`` is how much of an incoming upload is kept in
    memory before it spills over to ``upload_buffer_dir`` (the system temp
    directory when empty). SFTP never announces the file size up front
    while Telegram uploads need it, so a whole file has to be buffered
    before it can be sent.
    """

    enabled: bool
    host: str
    port: int
    host_key_file: str
    authorized_keys_dir: Optional[str]
    upload_buffer_size_mb: int
    upload_buffer_dir: Optional[str]

    DEFAULT_PORT = 2222
    DEFAULT_HOST_KEY_FILE = "sftp_host_key"
    DEFAULT_UPLOAD_BUFFER_SIZE_MB = 64

    @property
    def upload_buffer_size_bytes(self) -> int:
        return self.upload_buffer_size_mb * 1024 * 1024

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "SFTPConfig":
        data = data or {}

        port = int(data.get("port", cls.DEFAULT_PORT))
        if not 1 <= port <= 65535:
            raise ValueError(f"sftp.port must be between 1 and 65535, got {port}")

        buffer_size_mb = int(
            data.get("upload_buffer_size_mb", cls.DEFAULT_UPLOAD_BUFFER_SIZE_MB)
        )
        if buffer_size_mb < 0:
            raise ValueError(
                f"sftp.upload_buffer_size_mb must not be negative, got {buffer_size_mb}"
            )

        return cls(
            enabled=bool(data.get("enabled", False)),
            host=str(data.get("host", "0.0.0.0")),  # noqa: S104
            port=port,
            host_key_file=expand_path(
                data.get("host_key_file") or cls.DEFAULT_HOST_KEY_FILE
            ),
            authorized_keys_dir=(
                expand_path(data["authorized_keys_dir"])
                if data.get("authorized_keys_dir")
                else None
            ),
            upload_buffer_size_mb=buffer_size_mb,
            upload_buffer_dir=(
                expand_path(data["upload_buffer_dir"])
                if data.get("upload_buffer_dir")
                else None
            ),
        )


@dataclass
class BackgroundTransferConfig:
    """Pacing of background transfers: backfill and the replication queue.

    Every bot (each Telegram bot, the user account, each Discord bot) gets
    its own request budget. It starts at ``start_rate`` requests per
    second, is halved on every flood wait or Discord 429 that bot receives
    (never below ``min_rate``), and grows by ``increase_step`` after each
    ``increase_interval_seconds`` without one, up to ``max_rate``.

    While a foreground transfer (WebDAV, SFTP, the API) is running, and
    for ``foreground_cooldown_seconds`` after the last one ended, every
    bot serves the background at ``min_rate`` only; afterwards the budget
    ramps up again from ``start_rate``. Foreground requests are never
    paced.

    A Telegram download that receives nothing for
    ``stall_timeout_seconds`` is restarted at the same offset, at most
    ``stall_restarts`` times before it fails. This applies to every
    download, foreground included.

    ``mirror_old_versions`` decides what the backfill and the replication
    queue copy to the mirrors: only the current version of each file (the
    default) or every version the descriptor still lists. Older versions
    are rarely read, and on a mirror that re-uploads each one costs as much
    as the current one.
    """

    start_rate: float = 2.0
    min_rate: float = 0.2
    max_rate: float = 6.0
    increase_step: float = 0.5
    increase_interval_seconds: float = 60.0
    foreground_cooldown_seconds: float = 30.0
    stall_timeout_seconds: float = 120.0
    stall_restarts: int = 3
    mirror_old_versions: bool = False

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "BackgroundTransferConfig":
        data = data or {}
        defaults = cls()

        def positive(key: str) -> float:
            value = float(data.get(key, getattr(defaults, key)))
            if value <= 0:
                raise ValueError(
                    f"transfer.background.{key} must be positive, got {value}"
                )
            return value

        def non_negative(key: str) -> float:
            value = float(data.get(key, getattr(defaults, key)))
            if value < 0:
                raise ValueError(
                    f"transfer.background.{key} must not be negative, got {value}"
                )
            return value

        config = cls(
            start_rate=positive("start_rate"),
            min_rate=positive("min_rate"),
            max_rate=positive("max_rate"),
            increase_step=non_negative("increase_step"),
            increase_interval_seconds=positive("increase_interval_seconds"),
            foreground_cooldown_seconds=non_negative("foreground_cooldown_seconds"),
            stall_timeout_seconds=positive("stall_timeout_seconds"),
            stall_restarts=int(non_negative("stall_restarts")),
            mirror_old_versions=bool(
                data.get("mirror_old_versions", defaults.mirror_old_versions)
            ),
        )
        if not config.min_rate <= config.start_rate <= config.max_rate:
            raise ValueError(
                "transfer.background needs min_rate <= start_rate <= max_rate, got "
                f"{config.min_rate}, {config.start_rate}, {config.max_rate}"
            )
        return config


@dataclass
class TransferConfig:
    """Tuning knobs for moving file bytes to and from Telegram.

    Every value here used to be a constant in the code. The right setting
    depends on how many bots a deployment has, how much bandwidth it can
    use and how tolerant its account is of Telegram's rate limits, so none
    of them has a single good answer.

    Downloads are split into pieces of ``download_piece_size_kb`` and
    ``download_pieces_in_flight`` of them are fetched at once. Output must
    stay in order, so a finished piece waits for its turn: peak buffering
    per download is the product of the two -- 16 MiB at the defaults.
    Raising either speeds up a single large download and costs memory per
    concurrent reader.

    ``connection_pool_size`` is how many MTProto connections each bot
    opens. One connection serialises its requests, so a deployment with a
    single bot token gains the most here; with several bots the pieces
    already spread across them.

    ``chunk_cache_mb`` is the memory budget for caching downloaded bytes;
    ``0`` disables the cache. ``chunk_cache_block_kb`` is the unit it caches
    in: a read of a few kilobytes pulls a whole block, so a larger block
    serves more of the reads that follow and wastes more on the ones that
    jump around.
    """

    upload_workers_small: int
    upload_workers_big: int
    upload_part_size_kb: int
    download_piece_size_kb: int
    download_pieces_in_flight: int
    parallel_download_threshold_mb: int
    connection_pool_size: int
    chunk_cache_mb: int
    chunk_cache_readahead: int
    chunk_cache_block_kb: int
    # How many parts of one version the Telegram store uploads at once
    # when the source is seekable (a version in the local cache). A stream
    # is read front to back and always goes part by part.
    upload_parts_in_flight: int = 1
    # Multi-source reads: how many pieces may be complete and waiting for
    # their turn; the memory bound of one such read is this times the
    # piece size.
    read_parallel_window: int = 8
    # ``sync: tee``: bytes buffered per mirror between the primary's reads
    # of the upload stream and the mirror's upload; a full buffer makes
    # the primary wait.
    tee_buffer_mb: int = 64
    background: BackgroundTransferConfig = field(
        default_factory=BackgroundTransferConfig
    )

    DEFAULT_UPLOAD_PARTS_IN_FLIGHT = 1
    DEFAULT_READ_PARALLEL_WINDOW = 8
    DEFAULT_TEE_BUFFER_MB = 64
    DEFAULT_UPLOAD_WORKERS_SMALL = 3
    DEFAULT_UPLOAD_WORKERS_BIG = 8
    # 512 KiB is the largest part Telegram accepts and is valid for any file
    # size, so there is no reason to send the smaller parts the library
    # would otherwise pick for files below 750 MB.
    DEFAULT_UPLOAD_PART_SIZE_KB = 512
    DEFAULT_DOWNLOAD_PIECE_SIZE_KB = 4096
    DEFAULT_DOWNLOAD_PIECES_IN_FLIGHT = 4
    DEFAULT_PARALLEL_DOWNLOAD_THRESHOLD_MB = 10
    DEFAULT_CONNECTION_POOL_SIZE = 1
    DEFAULT_CHUNK_CACHE_MB = 0
    DEFAULT_CHUNK_CACHE_READAHEAD = 2
    DEFAULT_CHUNK_CACHE_BLOCK_KB = 1024

    @property
    def download_piece_size_bytes(self) -> int:
        return self.download_piece_size_kb * 1024

    @property
    def upload_part_size_bytes(self) -> int:
        return self.upload_part_size_kb * 1024

    @property
    def tee_buffer_bytes(self) -> int:
        return self.tee_buffer_mb * 1024 * 1024

    @property
    def parallel_download_threshold_bytes(self) -> int:
        return self.parallel_download_threshold_mb * 1024 * 1024

    @property
    def chunk_cache_bytes(self) -> int:
        return self.chunk_cache_mb * 1024 * 1024

    @property
    def chunk_cache_block_bytes(self) -> int:
        return self.chunk_cache_block_kb * 1024

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "TransferConfig":
        data = data or {}

        def positive(key: str, default: int) -> int:
            value = int(data.get(key, default))
            if value < 1:
                raise ValueError(f"transfer.{key} must be at least 1, got {value}")
            return value

        def non_negative(key: str, default: int) -> int:
            value = int(data.get(key, default))
            if value < 0:
                raise ValueError(f"transfer.{key} must not be negative, got {value}")
            return value

        part_size = positive("upload_part_size_kb", cls.DEFAULT_UPLOAD_PART_SIZE_KB)
        # Telegram only accepts part sizes that divide 512 KiB, and it caps
        # them there; anything else is rejected for every part of the file.
        if part_size > 512 or 512 % part_size != 0:
            raise ValueError(
                "transfer.upload_part_size_kb must divide 512 and not exceed it, "
                f"got {part_size}"
            )

        return cls(
            upload_workers_small=positive(
                "upload_workers_small", cls.DEFAULT_UPLOAD_WORKERS_SMALL
            ),
            upload_workers_big=positive(
                "upload_workers_big", cls.DEFAULT_UPLOAD_WORKERS_BIG
            ),
            upload_part_size_kb=part_size,
            download_piece_size_kb=positive(
                "download_piece_size_kb", cls.DEFAULT_DOWNLOAD_PIECE_SIZE_KB
            ),
            download_pieces_in_flight=positive(
                "download_pieces_in_flight", cls.DEFAULT_DOWNLOAD_PIECES_IN_FLIGHT
            ),
            parallel_download_threshold_mb=positive(
                "parallel_download_threshold_mb",
                cls.DEFAULT_PARALLEL_DOWNLOAD_THRESHOLD_MB,
            ),
            connection_pool_size=positive(
                "connection_pool_size", cls.DEFAULT_CONNECTION_POOL_SIZE
            ),
            chunk_cache_mb=non_negative("chunk_cache_mb", cls.DEFAULT_CHUNK_CACHE_MB),
            chunk_cache_readahead=non_negative(
                "chunk_cache_readahead", cls.DEFAULT_CHUNK_CACHE_READAHEAD
            ),
            chunk_cache_block_kb=positive(
                "chunk_cache_block_kb", cls.DEFAULT_CHUNK_CACHE_BLOCK_KB
            ),
            upload_parts_in_flight=positive(
                "upload_parts_in_flight", cls.DEFAULT_UPLOAD_PARTS_IN_FLIGHT
            ),
            read_parallel_window=positive(
                "read_parallel_window", cls.DEFAULT_READ_PARALLEL_WINDOW
            ),
            tee_buffer_mb=positive("tee_buffer_mb", cls.DEFAULT_TEE_BUFFER_MB),
            background=BackgroundTransferConfig.from_dict(data.get("background")),
        )


@dataclass
class CacheConfig:
    """The local cache on the data volume (design plan, section 4.10).

    Off by default. When on, uploads are staged into ``dir`` alongside
    the upload to the primary store so the mirrors read them from disk
    instead of downloading them from the primary again; with
    ``keep_for_reads`` the entries stay after replication and serve
    repeated reads. The cache holds what the stores hold, ciphertext when
    encryption is on.

    ``max_size_mb`` bounds the bytes on disk, ``max_files`` the number of
    cached versions (``0`` means unlimited for both), and a version above
    ``max_file_size_mb`` is never staged whole; reads of it are still
    cached block by block, since a read fill is admitted per block.
    ``block_kb`` is the unit the read cache fills and serves.

    ``min_free_mb`` is headroom the cache leaves on the disk for everything
    else in the data directory (``0`` turns the check off). A background
    sweep drops entries unread for ``max_age_hours`` (``0`` = never) and
    evicts down to ``target_fill_percent`` of ``max_size_mb`` so the next
    upload finds its room ready (``100`` = only evict on demand).
    """

    enabled: bool
    dir: str
    max_size_mb: int
    max_files: int
    max_file_size_mb: int
    block_kb: int
    stage_uploads: bool
    keep_for_reads: bool
    min_free_mb: int = 1024
    max_age_hours: int = 0
    target_fill_percent: int = 90

    DEFAULT_DIR = "cache"
    DEFAULT_MAX_SIZE_MB = 20 * 1024
    DEFAULT_MAX_FILES = 0
    DEFAULT_MAX_FILE_SIZE_MB = 4 * 1024
    DEFAULT_BLOCK_KB = 4 * 1024
    DEFAULT_MIN_FREE_MB = 1024
    DEFAULT_MAX_AGE_HOURS = 0
    DEFAULT_TARGET_FILL_PERCENT = 90

    @property
    def min_free_bytes(self) -> int:
        return self.min_free_mb * 1024 * 1024

    @property
    def max_age_seconds(self) -> int:
        return self.max_age_hours * 3600

    @property
    def target_bytes(self) -> Optional[int]:
        """Where a sweep evicts down to; ``None`` when there is nothing to
        aim for (no size budget, or the target is the budget itself)."""
        if not self.max_size_mb or self.target_fill_percent >= 100:
            return None
        return self.max_size_bytes * self.target_fill_percent // 100

    @property
    def directory(self) -> str:
        return expand_path(self.dir)

    @property
    def max_size_bytes(self) -> int:
        return self.max_size_mb * 1024 * 1024

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def block_bytes(self) -> int:
        return self.block_kb * 1024

    @classmethod
    def disabled(cls) -> "CacheConfig":
        return cls.from_dict(None)

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "CacheConfig":
        data = data or {}

        def non_negative(key: str, default: int) -> int:
            value = int(data.get(key, default))
            if value < 0:
                raise ValueError(f"cache.{key} must not be negative, got {value}")
            return value

        block_kb = int(data.get("block_kb", cls.DEFAULT_BLOCK_KB))
        if block_kb < 64:
            raise ValueError(f"cache.block_kb must be at least 64, got {block_kb}")
        target = int(data.get("target_fill_percent", cls.DEFAULT_TARGET_FILL_PERCENT))
        if not 1 <= target <= 100:
            raise ValueError(
                f"cache.target_fill_percent must be between 1 and 100, got {target}"
            )
        return cls(
            enabled=bool(data.get("enabled", False)),
            dir=str(data.get("dir") or cls.DEFAULT_DIR),
            max_size_mb=non_negative("max_size_mb", cls.DEFAULT_MAX_SIZE_MB),
            max_files=non_negative("max_files", cls.DEFAULT_MAX_FILES),
            max_file_size_mb=non_negative(
                "max_file_size_mb", cls.DEFAULT_MAX_FILE_SIZE_MB
            ),
            block_kb=block_kb,
            stage_uploads=bool(data.get("stage_uploads", True)),
            keep_for_reads=bool(data.get("keep_for_reads", True)),
            min_free_mb=non_negative("min_free_mb", cls.DEFAULT_MIN_FREE_MB),
            max_age_hours=non_negative("max_age_hours", cls.DEFAULT_MAX_AGE_HOURS),
            target_fill_percent=target,
        )


@dataclass
class ListingConfig:
    """How folder listings (WebDAV PROPFIND, SFTP readdir/stat) are served.

    A listing needs the size and dates of every file, and those live in
    each file's descriptor message in the store, not in the directory
    tree. A folder of ten thousand files therefore costs ten thousand
    descriptor reads plus a check of every content message.

    ``validate_on_list: false`` skips the check that a file's content
    messages still exist while listing; the check then happens on the
    first read. ``message_cache_size`` is the number of messages kept in
    memory per channel.

    ``stat_in_metadata`` keeps size and dates next to the file refs in the
    metadata (in ``metadata.json`` for ``pinned_message``, in one
    ``.tgdcfsstats.json`` per folder for ``github_repo``); a listing then
    reads no descriptor at all. A value missing there is read from the
    descriptor on the first listing and written back. Only safe when every
    instance that writes to the file system supports it: one that does not
    leaves the stored value unchanged when it overwrites a file.

    ``descriptor_cache`` keeps the last text read of every descriptor in
    the data directory, so a file can still be located in a mirror when
    the primary store does not answer, also after a restart.
    """

    stat_in_metadata: bool = False
    validate_on_list: bool = True
    message_cache_size: int = 1024
    descriptor_cache: bool = True

    DEFAULT_MESSAGE_CACHE_SIZE = 1024

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "ListingConfig":
        data = data or {}
        size = int(data.get("message_cache_size", cls.DEFAULT_MESSAGE_CACHE_SIZE))
        if size < 1:
            raise ValueError(
                f"listing.message_cache_size must be at least 1, got {size}"
            )
        return cls(
            stat_in_metadata=bool(data.get("stat_in_metadata", False)),
            validate_on_list=bool(data.get("validate_on_list", True)),
            message_cache_size=size,
            descriptor_cache=bool(data.get("descriptor_cache", True)),
        )


@dataclass
class TGFSConfig:
    users: dict[str, UserConfig]
    jwt: JWTConfig
    metadata: Dict[str, MetadataConfig]
    server: ServerConfig
    encryption: EncryptionConfig
    sftp: SFTPConfig
    transfer: TransferConfig
    cache: CacheConfig = field(default_factory=lambda: CacheConfig.disabled())
    listing: ListingConfig = field(default_factory=ListingConfig)

    @classmethod
    def from_dict(cls, data: Dict) -> Self:
        metadata_config: Dict[str, MetadataConfigDict] = data.get("metadata", {})

        return cls(
            users=(
                {
                    username: UserConfig.from_dict(user)
                    for username, user in data["users"].items()
                }
                if data["users"]
                else {}
            ),
            jwt=JWTConfig.from_dict(data["jwt"]),
            metadata={
                k: MetadataConfig.from_dict(v) for k, v in metadata_config.items()
            },
            server=ServerConfig.from_dict(data["server"]),
            encryption=EncryptionConfig.from_dict(data.get("encryption")),
            sftp=SFTPConfig.from_dict(data.get("sftp")),
            transfer=TransferConfig.from_dict(data.get("transfer")),
            cache=CacheConfig.from_dict(data.get("cache")),
            listing=ListingConfig.from_dict(data.get("listing")),
        )


def expand_path(path: str) -> str:
    return os.path.expanduser(os.path.join(DATA_DIR, path)).replace("/", os.path.sep)


@dataclass
class BotConfig:
    token: str
    session_file: str
    tokens: List[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> "BotConfig":
        return cls(
            token=data.get("token", ""),
            tokens=data.get("tokens", []),
            session_file=expand_path(data["session_file"]),
        )


@dataclass
class AccountConfig:
    session_file: str
    used_to_upload: bool
    used_to_download: bool

    @classmethod
    def from_dict(cls, data: dict) -> "AccountConfig":
        return cls(
            session_file=expand_path(data["session_file"]),
            used_to_upload=data.get("used_to_upload", False),
            used_to_download=data.get("used_to_download", False),
        )


@dataclass
class RedundancyConfig:
    """RAID-1-style mirroring of file channels.

    ``mirrors`` maps a primary channel id (as listed in
    ``private_file_channel``) to the channel ids of its mirrors. Every
    file part uploaded to the primary is copied to each mirror --
    server-side via message forwarding in ``forward`` mode (no
    re-upload bandwidth), or by downloading and re-uploading in
    ``reupload`` mode (for channels with "restrict saving content"
    enabled, where forwarding is impossible).

    With ``strict: false`` (the default) a failed mirror write is
    logged and the upload still succeeds; the backfill task can close
    the gap later. With ``strict: true`` the upload fails.
    """

    mirrors: Dict[str, List[str]]
    mode: Literal["forward", "reupload"]
    strict: bool

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> Optional["RedundancyConfig"]:
        if not data:
            return None
        raw_mirrors = data.get("mirrors") or {}
        mirrors: Dict[str, List[str]] = {}
        for primary, mirror_ids in raw_mirrors.items():
            if not mirror_ids:
                continue
            mirror_list = [str(m) for m in mirror_ids]
            if str(primary) in mirror_list:
                raise ValueError(
                    f"Channel {primary} cannot be configured as its own mirror"
                )
            if len(set(mirror_list)) != len(mirror_list):
                raise ValueError(
                    f"Duplicate mirror channel for primary channel {primary}"
                )
            mirrors[str(primary)] = mirror_list
        if not mirrors:
            return None
        mode = data.get("mode", "forward")
        if mode not in ("forward", "reupload"):
            raise ValueError(
                f"Unknown redundancy mode: {mode}, available options: forward, reupload"
            )
        return cls(
            mirrors=mirrors,
            mode=mode,
            strict=bool(data.get("strict", False)),
        )


@dataclass
class TelegramConfig:
    api_id: int
    api_hash: str
    account: Optional[AccountConfig]
    bot: BotConfig
    private_file_channel: List[str]
    lib: Literal["pyrogram", "telethon"]
    delete_messages_on_remove: bool
    redundancy: Optional[RedundancyConfig]

    @classmethod
    def disabled(cls) -> "TelegramConfig":
        """Placeholder for a deployment without Telegram stores.

        Code paths that consult the Telegram settings (the deletion gate,
        the account options) keep working; logging in never happens
        because no store asks for it.
        """
        return cls(
            api_id=0,
            api_hash="",
            account=None,
            bot=BotConfig(token="", session_file=expand_path("bot.session")),
            private_file_channel=[],
            lib="telethon",
            delete_messages_on_remove=False,
            redundancy=None,
        )

    @classmethod
    def from_dict(cls, data: dict) -> "TelegramConfig":
        # ``private_file_channel`` and ``redundancy`` belong to the legacy
        # (tgfs) layout, where the file channels were listed under the
        # backend. In the current layout they are ``stores`` and
        # ``filesystems``; see ``Config.from_dict``.
        channels = data.get("private_file_channel") or []
        if isinstance(channels, (str, int)):
            channels = [channels]
        return cls(
            api_id=data["api_id"],
            api_hash=data["api_hash"],
            account=(
                AccountConfig.from_dict(data["account"]) if "account" in data else None
            ),
            bot=BotConfig.from_dict(data["bot"]),
            private_file_channel=[str(c) for c in channels],
            lib=data.get("lib") or "telethon",
            delete_messages_on_remove=bool(
                data.get("delete_messages_on_remove", False)
            ),
            redundancy=RedundancyConfig.from_dict(data.get("redundancy")),
        )


@dataclass
class DiscordConfig:
    """Credentials and limits of the Discord backend.

    ``max_file_size_bytes`` is the largest attachment the bot may send
    in the channels it serves: 20 MB on an unboosted server (10 MB before
    August 2026), 50 MB at boost level 2 and 100 MB at level 3. The
    default is conservative; raise it to match the server, a too large
    value makes every upload fail. Files are cut into parts of this size.
    """

    bot_tokens: List[str]
    max_file_size_bytes: int
    delete_messages_on_remove: bool
    upload_max_retries: int
    upload_retry_interval: float
    max_concurrent_uploads: int
    max_concurrent_downloads: int
    max_concurrent_requests: int = 8

    DEFAULT_MAX_FILE_SIZE_BYTES = 10_000_000

    @classmethod
    def from_dict(cls, data: dict) -> "DiscordConfig":
        tokens = list(data.get("bot_tokens") or [])
        if token := data.get("bot_token"):
            tokens.insert(0, token)
        if not tokens:
            raise ValueError("backends.discord: 'bot_tokens' is required")
        max_file_size = int(
            data.get("max_file_size_bytes", cls.DEFAULT_MAX_FILE_SIZE_BYTES)
        )
        if max_file_size < 1024:
            raise ValueError(
                f"backends.discord.max_file_size_bytes is too small: {max_file_size}"
            )

        def positive(key: str, default: int) -> int:
            value = int(data.get(key, default))
            if value < 1:
                raise ValueError(f"backends.discord.{key} must be at least 1")
            return value

        return cls(
            bot_tokens=[str(t) for t in tokens],
            max_file_size_bytes=max_file_size,
            delete_messages_on_remove=bool(
                data.get("delete_messages_on_remove", False)
            ),
            upload_max_retries=positive("upload_max_retries", 10),
            upload_retry_interval=float(data.get("upload_retry_interval", 5.0)),
            # Every bot busy by default: one part in flight per bot, and at
            # least three so a single bot still overlaps its requests.
            max_concurrent_uploads=positive(
                "max_concurrent_uploads", max(3, len(tokens))
            ),
            max_concurrent_downloads=positive("max_concurrent_downloads", 3),
            # API requests in flight over all bots and stores; Discord bans
            # an address that keeps running into rate limits.
            max_concurrent_requests=positive("max_concurrent_requests", 8),
        )


@dataclass
class StoreConfig:
    """One channel of one backend, under a name of the user's choosing.

    The name is only used inside the config (file systems refer to
    stores by it); what ends up in the metadata is ``key``, built from
    the backend and the channel id, so a store can be renamed freely.
    """

    name: str
    backend: str
    channel: str

    @property
    def key(self) -> str:
        return make_store_key(BACKEND_PREFIXES[self.backend], self.channel)

    @classmethod
    def from_dict(cls, name: str, data: dict) -> "StoreConfig":
        backend = str(data.get("backend") or "telegram")
        if backend not in BACKEND_PREFIXES:
            raise ValueError(
                f"stores.{name}: unknown backend '{backend}', "
                f"available: {', '.join(BACKEND_PREFIXES)}"
            )
        if backend not in BACKEND_NAMES:
            raise ValueError(
                f"stores.{name}: backend '{backend}' is not available in this "
                f"version yet"
            )
        if (channel := data.get("channel")) is None or str(channel) == "":
            raise ValueError(f"stores.{name}: 'channel' is required")
        return cls(name=name, backend=backend, channel=str(channel))


MirrorMode = Literal["auto", "forward", "reupload"]
# ``inline``: the write waits for every mirror copy. ``background``: the
# write records the primary copy and a queue fills the mirrors later.
# ``tee``: mirrors that re-upload are fed from the upload stream while
# the primary uploads it (no read-back, no cache), the others are copied
# inline; the write lasts as long as the slowest store takes.
SyncMode = Literal["inline", "background", "tee"]
# When a write is acknowledged: once the primary store has it (today's
# behaviour) or once the local cache has it (write-back, section 4.12).
WriteAck = Literal["primary", "cache"]


@dataclass
class FilesystemConfig:
    """A virtual file system: one primary store plus mirror stores.

    ``mode`` picks how parts reach a mirror: ``auto`` copies server-side
    when the pair of stores allows it and re-uploads otherwise,
    ``forward`` insists on the server-side copy, ``reupload`` never asks
    for one. ``sync`` says whether mirroring happens inside the write
    (``inline``), from a persistent background queue (``background``) or
    from the upload stream itself (``tee``: a mirror that re-uploads
    receives the bytes while the primary does, nothing is read back or
    cached, and the write lasts as long as the slowest store takes).
    When ``sync`` is not given it is derived from the stores once they
    are known (``derive_sync``): ``background`` as soon as a mirror has
    to re-upload, since a write would otherwise wait for every byte to
    pass through the mirror, ``inline`` for Telegram-to-Telegram
    forwarding. ``strict`` fails the write when a mirror write fails and
    therefore requires ``inline``.
    """

    name: str
    primary: str
    mirrors: List[str]
    mode: MirrorMode
    sync: SyncMode
    strict: bool
    read_preference: List[str]
    metadata: MetadataConfig
    allow_shared_store: bool = False
    # True when ``sync`` was not configured and may be replaced by the
    # value derived from the stores.
    sync_is_default: bool = False
    # ``cache``: a PUT is answered once the bytes are on the local disk and
    # a worker moves them into the primary and the mirrors afterwards.
    # Requires the cache and is refused with ``strict``.
    write_ack: WriteAck = "primary"
    # Spread the pieces of one download over every store that holds the
    # version (design plan 4.11); ``read_sources`` limits the stores that
    # take part (store names, a subset of primary and mirrors).
    read_parallel: bool = False
    read_sources: List[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, name: str, data: dict) -> "FilesystemConfig":
        if not (primary := data.get("primary")):
            raise ValueError(f"filesystems.{name}: 'primary' is required")
        mirrors = [str(m) for m in (data.get("mirrors") or [])]
        if str(primary) in mirrors:
            raise ValueError(
                f"filesystems.{name}: the primary store cannot be its own mirror"
            )
        if len(set(mirrors)) != len(mirrors):
            raise ValueError(f"filesystems.{name}: duplicate mirror store")

        mode = str(data.get("mode", "auto"))
        if mode not in ("auto", "forward", "reupload"):
            raise ValueError(
                f"filesystems.{name}: unknown mode '{mode}', "
                f"available options: auto, forward, reupload"
            )
        sync_is_default = "sync" not in data
        sync = str(data.get("sync", "inline"))
        if sync not in ("inline", "background", "tee"):
            raise ValueError(
                f"filesystems.{name}: unknown sync '{sync}', "
                f"available options: inline, background, tee"
            )
        strict = bool(data.get("strict", False))
        if strict and sync != "inline":
            raise ValueError(
                f"filesystems.{name}: 'strict: true' requires 'sync: inline'"
            )
        write_ack = str(data.get("write_ack", "primary"))
        if write_ack not in ("primary", "cache"):
            raise ValueError(
                f"filesystems.{name}: unknown write_ack '{write_ack}', "
                f"available options: primary, cache"
            )
        if write_ack == "cache" and sync == "tee":
            raise ValueError(
                f"filesystems.{name}: 'sync: tee' feeds the mirrors from the upload "
                f"stream, which 'write_ack: cache' answers before any store has; "
                f"use 'sync: background' with write-back"
            )
        if strict and write_ack == "cache":
            raise ValueError(
                f"filesystems.{name}: 'strict: true' promises the mirror copy when "
                f"the write is answered and cannot be combined with 'write_ack: cache'"
            )
        # Without a type the short form means pinned_message.
        metadata_data: MetadataConfigDict = {"name": name}
        metadata_data.update(data.get("metadata") or {})  # type: ignore[typeddict-item]
        metadata = MetadataConfig.from_dict(metadata_data)
        return cls(
            name=name,
            primary=str(primary),
            mirrors=mirrors,
            mode=mode,  # type: ignore[arg-type]
            sync=sync,  # type: ignore[arg-type]
            strict=strict,
            read_preference=[str(s) for s in (data.get("read_preference") or [])],
            metadata=metadata,
            allow_shared_store=bool(data.get("allow_shared_store", False)),
            sync_is_default=sync_is_default,
            write_ack=write_ack,  # type: ignore[arg-type]
            read_parallel=bool(data.get("read_parallel", False)),
            read_sources=[str(s) for s in (data.get("read_sources") or [])],
        )

    @property
    def store_names(self) -> List[str]:
        return [self.primary, *self.mirrors]

    def reuploading_mirrors(self, stores: Dict[str, "StoreConfig"]) -> List[str]:
        """The mirrors that can only be filled by re-uploading the bytes.

        That is the case for a mirror in another backend, for any Discord
        store involved (Discord has no server-side copy) and, for every
        mirror, when ``mode: reupload`` asks for it.
        """
        if self.mode == "reupload":
            return list(self.mirrors)
        primary = stores[self.primary].backend
        return [
            m
            for m in self.mirrors
            if stores[m].backend != primary or stores[m].backend == "discord"
        ]

    def needs_reupload(self, stores: Dict[str, "StoreConfig"]) -> bool:
        """Whether some mirror can only be filled by re-uploading the bytes."""
        return bool(self.reuploading_mirrors(stores))

    def derive_sync(self, stores: Dict[str, "StoreConfig"]) -> None:
        """Pick ``background`` for a configured-by-default file system whose
        mirrors re-upload. ``strict`` keeps ``inline``, which it requires."""
        if self.sync_is_default and not self.strict and self.needs_reupload(stores):
            self.sync = "background"

    def warn_if_writes_wait_for_mirrors(self, stores: Dict[str, "StoreConfig"]) -> None:
        """Log a warning when writes block on a mirror that re-uploads.

        With ``sync: inline`` a write answers only after every mirror has
        its copy. A mirror that re-uploads streams the whole file down and
        up again first, so a large upload keeps its client waiting for
        minutes and WebDAV clients give up. The loader defaults such a
        file system to ``background``; this warns when an explicit
        ``sync: inline`` or ``strict: true`` overrides that.
        """
        if not (mirrors := self.reuploading_mirrors(stores)):
            return
        if self.sync == "tee":
            logger.info(
                f"filesystems.{self.name}: 'sync: tee' feeds "
                f"{', '.join(repr(m) for m in mirrors)} from the upload stream; "
                f"every write runs at the pace of the slowest store."
            )
            return
        if self.sync != "inline":
            return
        cause = "'strict: true'" if self.strict else "'sync: inline'"
        remedy = (
            "set 'sync: background' and drop 'strict: true'"
            if self.strict
            else "set 'sync: background' or leave 'sync' out"
        )
        logger.warning(
            f"filesystems.{self.name}: {cause} makes every write wait until "
            f"{', '.join(repr(m) for m in mirrors)} re-uploaded the bytes; large "
            f"uploads can time out on the client. Unless writes must wait for "
            f"the copy, {remedy}."
        )


def _legacy_stores_and_filesystems(
    telegram: TelegramConfig, app: TGFSConfig
) -> tuple[Dict[str, StoreConfig], Dict[str, FilesystemConfig]]:
    """Translate the tgfs layout into stores and file systems.

    ``telegram.private_file_channel`` lists the primary channels,
    ``tgfs.metadata[<channel>]`` names each file system, and
    ``telegram.redundancy.mirrors[<channel>]`` lists its mirrors. Store
    names are derived from the channel id; they never reach the
    metadata, so the choice is free.
    """
    stores: Dict[str, StoreConfig] = {}
    filesystems: Dict[str, FilesystemConfig] = {}

    def store_name(channel: str) -> str:
        name = f"tg-{channel}"
        if name not in stores:
            stores[name] = StoreConfig(name=name, backend="telegram", channel=channel)
        return name

    redundancy = telegram.redundancy
    for channel in telegram.private_file_channel:
        if (metadata := app.metadata.get(channel)) is None:
            raise ValueError(
                f"configuration tgdcfs -> metadata -> {channel} is missing"
            )
        mirror_channels = redundancy.mirrors.get(channel, []) if redundancy else []
        filesystems[metadata.name] = FilesystemConfig(
            name=metadata.name,
            primary=store_name(channel),
            mirrors=[store_name(m) for m in mirror_channels],
            mode=redundancy.mode if redundancy else "auto",
            sync="inline",
            strict=redundancy.strict if redundancy else False,
            read_preference=[],
            metadata=metadata,
            # tgfs allowed any channel arrangement; keep that.
            allow_shared_store=True,
        )
    return stores, filesystems


def _validate_filesystems(
    stores: Dict[str, StoreConfig], filesystems: Dict[str, FilesystemConfig]
) -> None:
    primaries: Dict[str, str] = {}
    for fs in filesystems.values():
        for store_name in fs.store_names:
            if store_name not in stores:
                raise ValueError(f"filesystems.{fs.name}: unknown store '{store_name}'")
        for store_name in fs.read_preference:
            if store_name not in fs.store_names:
                raise ValueError(
                    f"filesystems.{fs.name}: read_preference names '{store_name}', "
                    f"which is neither its primary nor one of its mirrors"
                )
        for store_name in fs.read_sources:
            if store_name not in fs.store_names:
                raise ValueError(
                    f"filesystems.{fs.name}: read_sources names '{store_name}', "
                    f"which is neither its primary nor one of its mirrors"
                )
        if (other := primaries.get(fs.primary)) is not None:
            raise ValueError(
                f"filesystems.{fs.name}: store '{fs.primary}' is already the "
                f"primary of '{other}'"
            )
        primaries[fs.primary] = fs.name
    for fs in filesystems.values():
        fs.derive_sync(stores)
        fs.warn_if_writes_wait_for_mirrors(stores)
        for mirror in fs.mirrors:
            if (owner := primaries.get(mirror)) and not (
                fs.allow_shared_store or filesystems[owner].allow_shared_store
            ):
                raise ValueError(
                    f"filesystems.{fs.name}: mirror '{mirror}' is the primary of "
                    f"'{owner}'; two trees writing into one store invites id "
                    f"confusion, set 'allow_shared_store: true' to allow it"
                )


@dataclass
class Config:
    """The whole configuration.

    Current layout::

        backends:
          telegram: {...}
        stores:
          <name>: {backend: telegram, channel: "..."}
        filesystems:
          <name>: {primary: <store>, mirrors: [<store>], metadata: {...}}
        tgdcfs: {...}
        proxy: {...}        # optional, see tgdcfs/net/proxy.py

    The tgfs layout (``telegram.private_file_channel``, ``tgfs.metadata``
    keyed by channel, ``telegram.redundancy``) is translated on load.
    """

    telegram: TelegramConfig
    tgdcfs: TGFSConfig
    stores: Dict[str, StoreConfig] = field(default_factory=dict)
    filesystems: Dict[str, FilesystemConfig] = field(default_factory=dict)
    discord: Optional[DiscordConfig] = None
    proxy: ProxiesConfig = field(default_factory=ProxiesConfig)

    def filesystem_for_store(self, store_name: str) -> Optional[FilesystemConfig]:
        """The file system whose primary is ``store_name``."""
        for fs in self.filesystems.values():
            if fs.primary == store_name:
                return fs
        return None

    def filesystem_for_channel(
        self, backend: str, channel: str
    ) -> Optional[FilesystemConfig]:
        """The file system whose primary store is ``channel`` of ``backend``."""
        for store in self.stores.values():
            if store.backend == backend and store.channel == str(channel):
                if fs := self.filesystem_for_store(store.name):
                    return fs
        return None

    @property
    def replication_queue_file(self) -> str:
        return expand_path("replication_queue.json")

    @property
    def backfill_state_file(self) -> str:
        return expand_path("backfill_state.json")

    @property
    def uses_backend(self) -> Dict[str, bool]:
        return {
            name: any(store.backend == name for store in self.stores.values())
            for name in BACKEND_PREFIXES
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Config":
        # A config written for tgfs keeps its ``tgfs:`` block name; it is
        # read as the ``tgdcfs:`` block so existing installations load
        # unchanged.
        if "tgdcfs" in data:
            app_data = data["tgdcfs"]
        elif "tgfs" in data:
            logger.warning(
                "The top-level config key 'tgfs' is deprecated, rename it to 'tgdcfs'"
            )
            app_data = data["tgfs"]
        else:
            raise ValueError("configuration block 'tgdcfs' is missing")

        # Backend credentials: ``backends.telegram`` in the current layout,
        # top-level ``telegram`` in the tgfs layout.
        backends = data.get("backends") or {}
        if "telegram" in backends:
            telegram = TelegramConfig.from_dict(backends["telegram"])
        elif "telegram" in data:
            telegram = TelegramConfig.from_dict(data["telegram"])
        elif "stores" in data or "filesystems" in data:
            # Discord-only deployments have no Telegram block; the stores
            # are checked below so a Telegram store cannot slip through.
            telegram = TelegramConfig.disabled()
        else:
            raise ValueError("configuration block 'backends.telegram' is missing")
        discord = (
            DiscordConfig.from_dict(backends["discord"])
            if "discord" in backends
            else None
        )
        app = TGFSConfig.from_dict(app_data)
        proxy = ProxiesConfig.from_dict(data.get("proxy"), telegram_lib=telegram.lib)

        if "stores" in data or "filesystems" in data:
            if telegram.private_file_channel:
                raise ValueError(
                    "'telegram.private_file_channel' cannot be combined with "
                    "'stores'/'filesystems'; list the channel as a store instead"
                )
            stores = {
                str(name): StoreConfig.from_dict(str(name), store or {})
                for name, store in (data.get("stores") or {}).items()
            }
            filesystems = {
                str(name): FilesystemConfig.from_dict(str(name), fs or {})
                for name, fs in (data.get("filesystems") or {}).items()
            }
        else:
            stores, filesystems = _legacy_stores_and_filesystems(telegram, app)

        for store in stores.values():
            if store.backend == "discord" and discord is None:
                raise ValueError(
                    f"stores.{store.name}: backend 'discord' needs the "
                    f"'backends.discord' block"
                )
            if store.backend == "telegram" and not telegram.api_hash:
                raise ValueError(
                    f"stores.{store.name}: backend 'telegram' needs the "
                    f"'backends.telegram' block"
                )
        _validate_filesystems(stores, filesystems)
        for fs in filesystems.values():
            if fs.write_ack == "cache" and not app.cache.enabled:
                raise ValueError(
                    f"filesystems.{fs.name}: 'write_ack: cache' needs "
                    f"'tgdcfs.cache.enabled: true'"
                )
        return cls(
            telegram=telegram,
            tgdcfs=app,
            stores=stores,
            filesystems=filesystems,
            discord=discord,
            proxy=proxy,
        )


__config_file_path = expand_path(os.path.join(DATA_DIR, CONFIG_FILE))
__config: Config | None = None


def _load_config(file_path: str) -> Config:
    with open(file_path, "r") as file:
        data = yaml.safe_load(file)
        return Config.from_dict(data)


def get_config() -> Config:
    global __config
    if __config is None:
        logger.info(f"Using configuration file: {__config_file_path}")
        __config = _load_config(__config_file_path)
    return __config
