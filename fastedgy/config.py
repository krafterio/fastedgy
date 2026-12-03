# Copyright Krafter SAS <developer@krafter.io>
# MIT License (see LICENSE file).

import os
import re
import sys
import tomllib
import warnings
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

from pydantic import BeforeValidator
from pydantic_settings import (
    BaseSettings as PydanticBaseSettings,
)
from pydantic_settings import (
    NoDecode,
    SettingsConfigDict,
)

from fastedgy.dependencies import Inject, get_service, has_service, register_service
from fastedgy.logger import LogFormat, LogLevel, LogOutput
from fastedgy.schemas import field_validator


def _parse_csv_list(v):
    if isinstance(v, str):
        return [s.strip() for s in v.split(",") if s.strip()]
    return v


CsvList = Annotated[list[str], NoDecode, BeforeValidator(_parse_csv_list)]


SERVER_FILES = [
    "__init__.py",
    "__main__.py",
    "main.py",
    "app.py",
]


SETTINGS_PACKAGES = [
    "config:Settings",
    "config:AppSettings",
    "settings:Settings",
    "settings:AppSettings",
    "main:Settings",
    "main:AppSettings",
    "app:Settings",
    "app:AppSettings",
]


def _find_project_path() -> str:
    """Find project root by looking for pyproject.toml in current dir and parents."""
    current = Path.cwd()

    for path in [current] + list(current.parents):
        if (path / "pyproject.toml").exists():
            return str(path)

    return str(current)


def _find_server_path() -> str:
    """Find server directory by looking for app files in current dir or direct children."""
    current = Path.cwd()

    for file_name in SERVER_FILES:
        if (current / file_name).exists():
            return str(current)

    try:
        for child in current.iterdir():
            if child.is_dir() and not child.name.startswith("."):
                for file_name in SERVER_FILES:
                    if (child / file_name).exists():
                        return str(child)
    except PermissionError:
        pass

    return str(current)


_PROJECT_PATH = _find_project_path()
_SERVER_PATH = _find_server_path()


if _SERVER_PATH not in sys.path:
    sys.path.insert(0, _SERVER_PATH)


def discover_settings_class():
    """
    Discover and return project settings class.

    Searches for custom settings in project and falls back to BaseSettings if not found.
    """
    from fastedgy.modules import ImportFromStringError, import_from_string

    for settings_package in SETTINGS_PACKAGES:
        try:
            settings_class = import_from_string(settings_package)
            if settings_class and issubclass(settings_class, BaseSettings):
                return settings_class
        except ImportFromStringError, AttributeError, TypeError:
            continue

    return BaseSettings


class BaseSettings(PydanticBaseSettings):
    model_config = SettingsConfigDict(
        case_sensitive=False,
        env_prefix="",
        extra="ignore",
    )

    # App factory
    app_factory: str = "main:app"

    # App
    title: str = "FastEdgy"
    base_url_app: str = ""

    # HTTP
    http_workers: int | None = None
    http_limit_concurrency: int | None = None

    # CORS
    # Comma separated origins. An entry carrying a `*` (`http://localhost:*`) is
    # a pattern: CORS itself has no wildcard beyond the bare `*`, so these are
    # served through `allow_origin_regex` instead.
    cors_allow_origins: str | None = None

    # Workspace
    # The path parameter a workspace router names its workspace by, and the slug
    # that stands for the member's default workspace (`BaseWorkspaceUser.default_for`)
    # when a route receives it in place of a real one.
    workspace_path_param: str = "workspace"
    workspace_default_slug: str | None = None

    # Workspace Shareable
    workspace_shared_record_header: str = "X-Workspace-Shared-Record"

    # Workspace Extra Field
    # The palette an option of a "List of values" custom field indexes into,
    # defined by the application. The option stores the index, never the colour,
    # so a change of shade is made in one place. Empty leaves it unbounded.
    workspace_extra_field_option_colors: list[str] = []
    # Seconds a worker reuses the fields it read for a workspace, rather than
    # reading them again on every request that enters one.
    #
    # This is only the safety net: a write is announced on a Postgres channel
    # and every listener drops that workspace at once, so the window matters
    # only for a notification nobody received. 0 reads every time.
    workspace_extra_field_cache_seconds: float = 300.0
    # The Postgres channel a write announces itself on, so every other process
    # forgets what it read for that workspace.
    workspace_extra_field_notify_channel: str = "fastedgy_extra_fields"

    # Health / graceful shutdown
    # Seconds a worker keeps serving after SIGTERM before the real shutdown:
    # /health answers 503 during the drain so the orchestrator stops routing
    # to this replica before its sockets close. 0 disables the drain.
    shutdown_drain_seconds: int = 15
    # Name of the deploy advisory lock held by the deployment orchestrator
    # for the exact duration of a deploy (see Health.deploy_lock_key for the
    # derived Postgres key); advisory locks are per-database, so the default
    # cannot clash across apps. Empty = no orchestrator-driven deploy window.
    deploy_lock_name: str = "fastedgy-deploy"
    # Answer 503 maintenance to every request but /health: a planned window,
    # or a rehearsal of the clients' maintenance path in development.
    maintenance_mode: bool = False

    # Logging
    log_level: LogLevel = LogLevel.INFO
    log_output: LogOutput = LogOutput.CONSOLE
    log_format: LogFormat | str = LogFormat.TEXT_LIGHT
    log_file: str = ""

    # Database
    database_url: str = ""
    database_pool_size: int | None = None
    database_max_overflow: int | None = None
    database_isolation_level: str = "READ COMMITTED"

    # Auth
    auth_secret_key: str = ""
    auth_algorithm: str = "HS256"
    auth_access_token_expire_minutes: int = 15
    auth_refresh_token_expire_days: int = 30
    auth_password_fingerprint_tokens: bool = False
    auth_revoke_tokens_on_password_change: bool = False
    auth_password_min_length: int = 8
    # Failed sign-ins of one identifier from one address before each new attempt
    # waits, and the longest wait (seconds). Needs a model on LoginThrottleMixin.
    auth_login_free_attempts: int = 5
    auth_login_max_delay: int = 900
    api_token_prefix: str = "fet_"

    # Vault: the Fernet key that seals the secrets the application keeps (`fastedgy.vault`)
    secrets_encryption_key: str = ""

    # Password
    strict_password_hash: bool = False

    # Realtime
    # The Postgres channel events travel on. A worker listens on this one for
    # what belongs to no scope, and on `<channel>_<scope id>` for each scope it
    # actually holds a socket for.
    realtime_channel: str = "fastedgy_realtime"
    # Seconds an unauthenticated socket is held open. A browser cannot set
    # headers on a WebSocket handshake, so the bearer arrives as the first
    # frame, and the socket waits for it.
    realtime_auth_timeout: float = 30.0
    # Seconds one socket may hold up an event before it is treated as gone. A
    # client that cannot take a frame in this long is not reading: dropping it
    # lets it reconnect, and lets everyone else hear the event now.
    realtime_send_timeout: float = 5.0
    # Seconds between two checks of what a socket was let in with. A bearer
    # expires or is revoked, an account goes, a membership ends: none of it
    # reaches a socket already open. Its bearer is resolved again, and a socket
    # it no longer stands for is refused; its scope is resolved again, and one
    # the account lost is left.
    realtime_recheck_interval: float = 60.0
    # Channels one socket may hold. A client subscribes to what its views read,
    # a few dozen at most: past this, what it asks for is ignored rather than
    # held in memory.
    realtime_max_channels: int = 1000
    # Characters a client frame may hold. A client sends a bearer, a scope and
    # channel names: a heavier frame closes its socket before it is parsed.
    realtime_max_frame_size: int = 65_536
    # Frames a socket may send in any ten seconds. A client speaks when a view
    # changes what it reads: one sending more closes its socket, and reconnects.
    realtime_frame_limit: int = 200
    # Sockets one account may hold on a worker. A person opens a tab or two, an
    # agent a socket: one more past this is refused.
    realtime_max_sockets_per_user: int = 20
    # Concurrent consumers draining the NOTIFY queue, so one slow delivery does
    # not hold the rest behind it.
    realtime_consumer_pool_size: int = 4
    # Payloads a worker may hold before it starts dropping them.
    realtime_notify_queue_size: int = 10_000
    # Seconds between probes on the LISTEN connection. It sits idle between
    # NOTIFYs, and a Docker Swarm overlay (IPVS/conntrack) evicts an idle flow
    # after a few minutes, leaving a half-open socket that delivers nothing and
    # says nothing. A probe well inside that window keeps the flow warm and
    # surfaces a dead connection so it can be re-established. Lower it on a
    # network that is less patient than that.
    realtime_heartbeat_interval: float = 30.0
    # Seconds to wait for a probe before treating the LISTEN connection as dead.
    realtime_heartbeat_timeout: float = 10.0
    # First delay before re-establishing LISTEN, and the cap the exponential
    # backoff climbs to.
    realtime_reconnect_backoff_start: float = 1.0
    realtime_reconnect_backoff_max: float = 30.0
    # Seconds between the checks that restart a listener or a consumer that died
    # on its own, and that reconcile what this worker listens to with what it
    # actually holds.
    realtime_supervise_interval: float = 15.0
    # TCP keepalive on the LISTEN socket: the same idle eviction, guarded
    # against a second way. The Linux default idle of two hours is far longer
    # than an overlay network's patience.
    realtime_tcp_keepidle: int = 30
    realtime_tcp_keepintvl: int = 10
    realtime_tcp_keepcnt: int = 3
    realtime_cascade_limit: int = 100

    # Storage
    data_path: str | None = None
    storage_adapter: str = "filesystem"
    storage_cache_adapter: str = "filesystem"
    storage_workspace_folder: str = "workspace"
    storage_cache_max_age_days: int | None = 30
    # The largest file an upload stores (bytes); None takes any size.
    storage_max_upload_size: int | None = 1024 * 1024 * 1024

    # S3
    s3_endpoint: str | None = None
    s3_region: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None
    s3_bucket: str | None = None
    s3_prefix: str | None = None
    s3_storage_class: str | None = None

    # Queued Task
    queued_task_log_level: LogLevel | None = None

    # Scheduled Tasks
    enabled_scheduled_tasks: CsvList = []
    disabled_scheduled_tasks: CsvList = []

    # Filters
    # The relations a filter path crosses at most, those of its sub-filters
    # included: a path that walks a relation and back has no end otherwise.
    filter_max_depth: int = 8

    # Batches
    # The records one batch route reaches at most, 0 for no bound: a batch past
    # its bound is refused whole, never trimmed.
    orm_max_limit_write: int = 10_000
    orm_max_limit_delete: int = 10_000

    # Images
    image_quality: int = 80
    image_max_pixels: int | None = None
    # Resized variants rendered at once by a process: each decodes its source in memory.
    image_render_concurrency: int = 2

    # Mail: no email is delivered with the adapter "false", or with "smtp" and no host.
    mail_adapter: str = "smtp"
    mail_templates_path: str | None = None
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_use_tls: bool = True
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_default_from: str = ""
    # Headers added to every email that does not set them, e.g. the SES configuration set of the project.
    mail_default_headers: dict[str, str] = {}

    # I18n
    fallback_locale: str = "en"
    available_locales: list[str] = ["en"]
    source_locale: str | None = None
    package_source_locales: dict[str, str] = {}
    translations_paths: list[str] = []

    # Timezone
    timezone: str = "UTC"

    @classmethod
    def from_env_file(cls, env_file: str):
        """Create Settings with custom env file path."""
        overrides: dict[str, Any] = {"_env_file": env_file}
        return cls(**overrides)

    @property
    def _cors_entries(self) -> list[str]:
        if not self.cors_allow_origins:
            return []
        return [origin.strip() for origin in self.cors_allow_origins.split(",") if origin.strip()]

    @property
    def cors_origins(self) -> list[str]:
        """The origins matched as they are written, the bare `*` included."""
        return [origin for origin in self._cors_entries if origin == "*" or "*" not in origin]

    @property
    def cors_origin_regex(self) -> str | None:
        """The patterns, as the one regex `CORSMiddleware` takes; None when there is none."""
        patterns = [
            re.escape(origin).replace(r"\*", ".*") for origin in self._cors_entries if "*" in origin and origin != "*"
        ]
        if not patterns:
            return None
        return "|".join(patterns)

    @property
    def project_path(self) -> str:
        """Get the project root path."""
        return _PROJECT_PATH

    @property
    def server_path(self) -> str:
        """Get the server directory path."""
        return _SERVER_PATH

    @cached_property
    def log_path(self) -> str:
        if not self.log_file:
            return os.path.join(self.project_path, "logs", "server.log")

        if os.path.isabs(self.log_file):
            return self.log_file

        return os.path.join(self.project_path, self.log_file)

    @cached_property
    def storage_data_path(self) -> str:
        if not self.data_path:
            return os.path.join(self.project_path, "data")

        if os.path.isabs(self.data_path):
            return self.data_path

        return os.path.join(self.project_path, self.data_path)

    @cached_property
    def mail_template_path(self) -> str:
        if not self.mail_templates_path:
            return os.path.join(self.server_path, "templates")

        if os.path.isabs(self.mail_templates_path):
            return self.mail_templates_path

        return os.path.join(self.project_path, self.mail_templates_path)

    @cached_property
    def db_migration_path(self) -> str:
        return os.path.join(self.server_path, "migrations")

    @cached_property
    def db_name(self) -> str:
        return urlparse(self.database_url).path.lstrip("/")

    @cached_property
    def computed_database_pool_size(self) -> int:
        """
        Calculate optimal database pool size based on available CPU cores.

        Formula: (cpu_cores * 2) + spare_connections
        - Development (1-2 cores): 5
        - Small production (2-4 cores): 10-20
        - Medium production (4-8 cores): 20-30

        Returns user-defined value if set, otherwise calculates automatically.
        """
        if self.database_pool_size is not None:
            return self.database_pool_size

        cpu_count = os.cpu_count() or 2

        # Formula: (cpu_cores * 2) + 5 spare connections
        # Capped between 5 and 50 for safety
        calculated = min(max((cpu_count * 2) + 5, 5), 50)
        return calculated

    @cached_property
    def computed_database_max_overflow(self) -> int:
        """
        Calculate optimal database max overflow based on pool size.

        Formula: pool_size / 2 (50% overflow capacity)

        Returns user-defined value if set, otherwise calculates automatically.
        """
        if self.database_max_overflow is not None:
            return self.database_max_overflow

        # 50% of pool size as overflow capacity
        return max(self.computed_database_pool_size // 2, 5)

    @cached_property
    def computed_translations_paths(self) -> list[str]:
        paths = []

        # 1. Fastedgy built-in translations (lowest priority)
        fastedgy_translations = os.path.join(os.path.dirname(__file__), "translations")

        if os.path.exists(fastedgy_translations):
            paths.append(fastedgy_translations)

        # 2. Server translations (higher priority)
        server_translations = os.path.join(self.server_path, "translations")
        if os.path.exists(server_translations):
            paths.append(server_translations)

        # 3. Custom translations paths (highest priority)
        paths.extend(self.translations_paths)

        return paths

    @field_validator("log_format")
    def validate_log_format(cls, v):
        if isinstance(v, str) and v in [item.value for item in LogFormat]:
            return LogFormat(v)
        return v

    @field_validator("auth_secret_key")
    def validate_auth_secret_key(cls, v):
        if not v:
            raise ValueError("AUTH_SECRET_KEY is required")

        if len(v.encode()) < 32:
            warnings.warn("AUTH_SECRET_KEY holds fewer than the 32 bytes HMAC SHA-256 asks for", stacklevel=2)

        return v

    @field_validator("database_url")
    def validate_database_url(cls, v):
        if v:
            return v
        raise ValueError("DATABASE_URL is required")


def init_settings(env_file: str | None = None):
    if not has_service(BaseSettings):
        import hashlib
        import os

        sha = hashlib.sha256(__file__.encode()).hexdigest()[:12]
        existing_env_file = f"FASTEDGY_ENV_FILE_{sha}"

        if existing_env_file in os.environ:
            env_file = os.environ[existing_env_file]
        else:
            if not env_file:
                env_file = ".env"

            os.environ[existing_env_file] = env_file

        settings_class: type[BaseSettings] = discover_settings_class()

        settings = settings_class.from_env_file(env_file)
        register_service(settings, BaseSettings)

        if settings_class is not BaseSettings:
            register_service(settings, settings_class)

        return settings

    return get_service(BaseSettings)


type Settings[S: BaseSettings = BaseSettings] = Annotated[S, Inject(BaseSettings)]


def get_project_version() -> str:
    """
    Extract project version from pyproject.toml.

    Returns:
        str: Project version from pyproject.toml, or "0.0.0" if not found.
    """
    try:
        settings = get_service(BaseSettings)
        pyproject_path = Path(settings.project_path) / "pyproject.toml"

        if not pyproject_path.exists():
            return "0.0.0"

        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
            return data.get("project", {}).get("version", "0.0.0")
    except Exception:
        return "0.0.0"


__all__ = [
    "SERVER_FILES",
    "SETTINGS_PACKAGES",
    "BaseSettings",
    "Settings",
    "discover_settings_class",
    "get_project_version",
    "init_settings",
]
