from functools import cached_property, lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    """Process configuration (environment). User-facing settings live in the DB (services.settings)."""

    model_config = SettingsConfigDict(env_prefix="PLAINBOARD_", extra="ignore")

    data_dir: Path = Path("/data")
    # Empty or "sqlite": SQLite in the data folder. A PostgreSQL database: postgresql://user:password@host:5432/name.
    # "auto" (the compose file): the bundled PostgreSQL "db", unless the data folder holds a SQLite installation
    # that was not asked to move yet (db_move.resolve_auto).
    database: str = ""
    uploads_dir: Path = Path("/uploads")
    static_dir: Path = Path("/app/static")
    gitea_servers: str = ""  # comma-separated web roots allowed for Gitea issue sources
    runnerless: bool = False
    runner_url: str = "http://runner:8090"
    # How the runner reaches this app (tool calls from agents).
    internal_url: str = "http://app:8080"
    password: str | None = None
    oidc_mode: Literal["local", "linked", "native"] = "local"
    oidc_auto_redirect: bool = False
    oidc_issuer: str = ""
    mcp_rate_limit: int = Field(default=120, ge=0)
    mcp_project_management: bool = False
    mcp_oauth_resource: str = ""
    mcp_oauth_simplified: bool = False
    # How long an approved MCP connection may last, on its own OIDC session (not the browser's).
    mcp_oauth_max_age_seconds: int = Field(default=2592000, gt=0, le=7776000)
    # Hosts besides loopback (127.0.0.1, [::1], localhost) an MCP client may send the sign-in back to.
    mcp_oauth_redirect_hosts: list[str] = Field(default_factory=lambda: ["claude.ai"])
    oidc_client_id: str = ""
    oidc_client_secret: SecretStr = SecretStr("")
    oidc_redirect_uri: str = ""
    oidc_scopes: list[str] = Field(default_factory=lambda: ["openid", "profile"])
    oidc_offline_access: bool = False
    oidc_signing_algorithm: Literal["RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512", "EdDSA"] = "RS256"
    oidc_group_claim: str = "groups"
    oidc_login_groups: list[str] = Field(default_factory=list)
    oidc_admin_groups: list[str] = Field(default_factory=list)
    oidc_admin_subjects: list[str] = Field(default_factory=list)
    oidc_admin_group_satisfies_login_requirement: bool = False
    oidc_local_admin_fallback_users: list[str] = Field(default_factory=list)
    oidc_provision_users: bool = True
    oidc_refresh_interval_seconds: int = Field(default=300, gt=0)
    oidc_session_max_age_seconds: int = Field(default=86400, gt=0, le=2592000)
    max_upload_mb: int = 50
    max_import_mb: int = 4096  # a project file (services/transfer.py), compressed; what it unpacks to is capped there
    # Security (api/guard.py). A separate address for previews, e.g. https://preview.example.com: agents'
    # servers then never run on PlainBoard's own origin. Empty: they run under /preview/<port>/ on it.
    preview_origin: str = ""
    preview_sandbox: bool = False  # without preview_origin, opt-in: the CSP sandbox (no access to PlainBoard, but a private preview loads nothing)
    secure_cookies: str = ""  # true | false; empty: Secure when the request came over HTTPS (also X-Forwarded-Proto)
    hsts: bool = True  # Strict-Transport-Security, only on responses over HTTPS
    # Proxies (addresses or networks, comma separated) whose CF-Connecting-IP / X-Forwarded-For name the client
    # (api/clients.py): rate limits of the login and of doc sites. Empty: this host and private networks.
    trusted_proxies: str = ""
    allowed_origins: str = ""  # further origins (comma separated) whose pages may use the signed-in API and sockets
    adaptive_compression: bool = True
    automatic_landing_completion: bool = True
    scheduler_interval_seconds: float = 20.0
    job_watch_interval_seconds: float = 10.0
    limits_interval_seconds: float = 900.0  # how often the plan limits of all subscriptions are read
    limit_pause_interval_seconds: float = 60.0  # how often projects are paused before their limits, or resumed
    landing_interval_seconds: float = 30.0  # how often trains of finished branches are looked at
    tidy_interval_seconds: float = 600.0  # how often it is looked whether a repository is due for removing merged branches
    cleanup_interval_seconds: float = 3600.0  # how often disk and memory are looked at for an automatic cleanup (statvfs: cheap)
    docs_interval_seconds: float = 300.0  # how often the docs watcher looks for landed changes that concern doc pages (orchestration/docs_watcher.py)
    dashboard_interval_seconds: float = 15.0  # how often the dashboard watcher looks for sources due (orchestration/dashboards.py)
    search_interval_seconds: float = 30.0  # how often the semantic search index looks for changes (orchestration/search_indexer.py)
    # Threads that embed for semantic search, at lowered priority (services/search/embedding.py). 0: up to 8, two cores left free.
    search_threads: int = 0
    signal_interval_seconds: float = 30.0  # how often new signals are looked for, to tell managers (orchestration/signals.py)
    issue_interval_seconds: float = 30.0  # how often issue sources are kept in step (orchestration/issues.py)
    standstill_interval_seconds: float = 120.0  # how often the boards are looked at for ready work next to free slots
    # A train waits this long for further branches after the first one is ready: members often
    # finish within minutes of each other, and whoever misses a train waits a whole check run.
    landing_linger_seconds: float = 90.0
    # How soon the landing watcher looks again when something is due before its next tick: a train whose
    # wait for further branches ends, a check command that may be over, a hand-over. 0: only every
    # landing_interval_seconds (checks on a git host are read at most every HOST_POLL_SECONDS).
    landing_quick_seconds: float = 5.0
    # Newer versions of PlainBoard itself: the commit this build is (written by the image build; the
    # variable overrides it), where newer ones come from (a fork names its own repository) and how
    # often to ask. See services/version.py.
    commit: str = ""
    commit_file: Path = Path("/app/commit")
    # The release this image is ("X.Y.Z", from the tag vX.Y.Z it was built for; the variable overrides
    # it); empty for a build of a commit (:edge, a local build). See RELEASING.md.
    version: str = ""
    version_file: Path = Path("/app/version")
    update_repository: str = "hthoene/plainboard"
    update_branch: str = "main"
    update_interval_seconds: float = 6 * 3600.0
    # Workspaces as seen by the runner container.
    workspaces_root: str = "/workspaces"
    runner_uploads_dir: str = "/uploads"

    @model_validator(mode="after")
    def _valid_oidc_configuration(self) -> "Config":
        if self.mcp_oauth_resource:
            resource = urlsplit(self.mcp_oauth_resource)
            if (self.oidc_mode == "local" or resource.scheme != "https" or not resource.hostname
                    or resource.username is not None or resource.path != "/mcp" or resource.query or resource.fragment):
                raise ValueError("MCP OAuth requires OIDC and an absolute HTTPS resource URL ending in /mcp")
            callback = urlsplit(self.oidc_redirect_uri)
            if (resource.scheme, resource.hostname, resource.port or 443) != (callback.scheme, callback.hostname, callback.port or 443):
                raise ValueError("MCP OAuth and the OIDC callback must use the same origin")
        if self.oidc_mode == "local":
            return self
        if not self.oidc_client_id or not self.oidc_client_secret.get_secret_value():
            raise ValueError("OIDC requires a client ID and secret")
        for setting in (self.oidc_issuer, self.oidc_redirect_uri):
            url = urlsplit(setting)
            if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
                raise ValueError("OIDC issuer and redirect URI must be absolute HTTPS URLs")
        if "openid" not in self.oidc_scopes or "offline_access" in self.oidc_scopes:
            raise ValueError("OIDC scopes must include openid; configure offline_access separately")
        return self

    @property
    def auto(self) -> bool:
        return self.database.strip().lower() == "auto"

    @cached_property
    def effective_database(self) -> str:
        """What `database` comes to: "" (SQLite) or a PostgreSQL URL. For "auto" decided once, at the first look."""
        if self.auto:
            from .db_move import resolve_auto

            return resolve_auto(self.data_dir / "plainboard.db")
        return "" if self.database.strip().lower() == "sqlite" else self.database.strip()

    def resolve_again(self) -> None:
        self.__dict__.pop("effective_database", None)

    @property
    def postgres(self) -> bool:
        return _is_postgres(self.effective_database)

    @property
    def database_url(self) -> str:
        """For the app (async)."""
        return self._postgres_url() if self.postgres else f"sqlite+aiosqlite:///{self.data_dir / 'plainboard.db'}"

    @property
    def sync_database_url(self) -> str:
        """For the migrations (sync). psycopg speaks both ways."""
        return self._postgres_url() if self.postgres else f"sqlite:///{self.data_dir / 'plainboard.db'}"

    def _postgres_url(self) -> str:
        return "postgresql+psycopg://" + self.effective_database.split("://", 1)[1]

    @model_validator(mode="after")
    def _known_database(self) -> "Config":
        value = self.database.strip()
        if value and value.lower() not in ("sqlite", "auto") and not _is_postgres(value):
            raise ValueError("PLAINBOARD_DATABASE must be empty or sqlite (SQLite), auto, or start with postgresql://")
        return self


def _is_postgres(value: str) -> bool:
    return value.startswith(("postgresql://", "postgres://", "postgresql+psycopg://"))


@lru_cache
def get_config() -> Config:
    return Config()
