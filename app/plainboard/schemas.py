"""Pydantic models for the HTTP API, WebSocket events and service inputs."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from plainboard_protocol import LimitWindow
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, PlainSerializer, model_validator

from .models import ProjectRole


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value.replace(microsecond=0).isoformat() + "Z"


UTCDateTime = Annotated[datetime, PlainSerializer(_iso_utc, return_type=str, when_used="json")]
Priority = Literal["low", "medium", "high", "urgent"]
Status = Literal["backlog", "todo", "in_progress", "review", "done"]
ToolsetName = Literal["full", "board"]


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- users ----------------------------------------------------------------------------------


class UserOut(ORM):
    id: int
    username: str
    name: str
    is_admin: bool
    may_create_projects: bool
    # What the projects this person owns may use (services/permissions.py); null: no limit.
    max_projects: int | None = None
    account_ids: list[int] | None = None
    runner_ids: list[int] | None = None  # 0: the built-in runner
    max_parallel: int | None = None
    may_use_shared: bool = False
    enabled: bool
    avatar_version: int = 0  # 0: no picture; otherwise part of its address (/api/avatars/{id}?v=...)
    show_mentions: bool = True
    created_at: UTCDateTime
    oidc_linked: bool = False  # an identity of the configured OIDC provider is linked (services/oidc.py)
    admin_from_oidc: bool = False  # is_admin comes from the provider's groups, not from here


class PersonOut(ORM):
    """What everyone signed in may know about a user."""

    id: int
    username: str
    name: str
    avatar_version: int = 0


class MentionOut(ORM):
    """Someone named the user with @username (services/mentions.py)."""

    id: int
    project_id: int
    project_name: str = ""
    kind: str  # chat | comment | decision
    task_id: int | None = None
    task_number: int | None = None
    task_title: str = ""
    agent_id: int | None = None  # the chat it is in
    author: str = ""
    excerpt: str = ""
    read_at: UTCDateTime | None = None
    created_at: UTCDateTime


class MentionsOut(BaseModel):
    unread: int
    items: list[MentionOut]


class MentionsRead(BaseModel):
    ids: list[int] | None = Field(default=None, max_length=500)  # None: all


class UserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=60)
    name: str = Field(default="", max_length=100)
    password: str = Field(min_length=8, max_length=200)
    is_admin: bool = False
    may_create_projects: bool = False


class UserUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    username: str | None = Field(default=None, max_length=100)
    password: str | None = Field(default=None, min_length=8, max_length=200)
    is_admin: bool | None = None
    may_create_projects: bool | None = None
    may_use_shared: bool | None = None
    enabled: bool | None = None
    # Sent: set to this, null being no limit. Not sent: as it is.
    max_projects: int | None = Field(default=None, ge=0, le=1000)
    account_ids: list[int] | None = Field(default=None, max_length=200)
    runner_ids: list[int] | None = Field(default=None, max_length=200)
    max_parallel: int | None = Field(default=None, ge=0, le=100)


class MemberIn(BaseModel):
    role: ProjectRole


class MemberOut(BaseModel):
    user_id: int
    username: str
    name: str
    role: ProjectRole
    project_owner: bool = False  # the person whose limits hold for the project (Project.owner_id), not the role


class OwnerChangeOut(BaseModel):
    """What changes for a project if this person owned it (services/ownership.py)."""

    user_id: int
    name: str
    runner: str  # the project's runner; "": the built-in one
    runner_allowed: bool  # False: the change is refused until the project moves to another runner
    lost_accounts: list[str]  # subscriptions the project may use now and then no longer
    unpinned: list[str]  # "the project" and agents whose chosen subscription is then chosen automatically
    loses_shared: bool  # the installation's secrets, GitHub token and MCP servers
    max_parallel_before: int | None
    max_parallel_after: int | None


# --- repositories ---------------------------------------------------------------------------


RepoAuth = Literal["default", "token", "ssh"]


class RepositoryCreate(BaseModel):
    url: str = Field(min_length=1, max_length=500)
    name: str | None = Field(default=None, max_length=100, description="Folder name; default from URL")
    default_branch: str | None = None
    description: str = ""
    check_command: str = Field(default="", max_length=2000)  # decides whether finished branches may land
    quick_check_command: str = Field(default="", max_length=2000)  # run on a branch when it is handed over
    land_first: bool = False  # merge finished branches at once, check the base branch afterwards
    release_branch: str = Field(default="", max_length=200, pattern=r"^[^\s~^:?*\[\\]*$")  # promoted to on request (#129); empty: none
    tidy_branches: bool = True  # remove branches whose content is all on the base branch (orchestration/tidy.py)
    check_target_seconds: int = Field(default=0, ge=0, le=7 * 86400)  # how long a check run should take; 0: no target
    agent_ids: list[int] | None = None  # explicit access for agents restricted to selected repos
    auth: RepoAuth = "default"
    token: str | None = None  # write-only
    token_user: str = Field(default="", max_length=200)
    ssh_private_key: str | None = None  # write-only; empty with auth "ssh": a key pair is created


class RenameChange(BaseModel):
    what: Literal["name", "folder", "repository", "url"]
    old: str
    new: str


class RenameOut(BaseModel):
    """What a rename changed (services/renames.py): the folders moved on the runner, and where the old path
    or address is still named."""

    changes: list[RenameChange] = []
    moved: int = 0
    mentions: list[str] = []


class ProjectRename(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    folder: str | None = Field(default=None, max_length=60)  # its short name and folder below the workspaces root


class RepositoryUpdate(BaseModel):
    url: str | None = Field(default=None, min_length=1, max_length=500)
    name: str | None = Field(default=None, max_length=100)
    default_branch: str | None = None
    description: str | None = None
    check_command: str | None = Field(default=None, max_length=2000)
    quick_check_command: str | None = Field(default=None, max_length=2000)
    land_first: bool | None = None
    release_branch: str | None = Field(default=None, max_length=200, pattern=r"^[^\s~^:?*\[\\]*$")  # "": no promotion step
    tidy_branches: bool | None = None
    check_target_seconds: int | None = Field(default=None, ge=0, le=7 * 86400)  # 0: no target
    checks_baseline_seconds: int | None = Field(default=None, ge=0, le=7 * 86400)  # the verdict of a speed-up: what a check run takes now
    checks_verdict: str | None = Field(default=None, max_length=300)
    agent_ids: list[int] | None = None
    auth: RepoAuth | None = None
    token: str | None = None  # write-only; empty keeps the stored one
    token_user: str | None = Field(default=None, max_length=200)
    ssh_private_key: str | None = None  # write-only; empty keeps the stored key
    new_ssh_key: bool = False  # replace the key pair with a new one


class LimitForecast(BaseModel):
    name: str  # the weekly window this is about
    status: Literal["ok", "tight", "over"]
    daily: float  # expected use per day, as a fraction of the limit
    budget: float  # use per day that would last until the reset
    projected: float  # expected utilization at the reset; can pass 1
    runs_out_at: int | None = None  # unix seconds
    basis_days: int = 0  # complete days behind `daily`; 0: the pace of this week so far


class AccountLimits(BaseModel):
    account_id: int
    provider: str
    label: str
    available: bool = True  # False: this login has no plan limits at all (an API key)
    windows: list[LimitWindow] = Field(default_factory=list)
    forecasts: list[LimitForecast] = Field(default_factory=list)
    updated_at: int | None = None  # unix seconds, like the windows' resets_at
    plan: str | None = None  # the plan as the provider names it, where it can tell
    plan_size: float | None = None  # its size as the provider says (Account.plan_size: as the user gave it)


class LimitsOut(BaseModel):
    accounts: list[AccountLimits] = Field(default_factory=list)  # the enabled accounts


# --- disk and memory ------------------------------------------------------------------------


class VolumeOut(BaseModel):
    kinds: list[str]  # what is on it: data, uploads, workspaces, home
    total: int
    used: int
    free: int
    low: bool  # little room left


class AgentUsageOut(BaseModel):
    id: int
    name: str
    disk: int | None = None  # its workspace; None: not measured yet, or a folder its project shares
    memory: int = 0  # of the processes working in its workspace: its turn, jobs, servers
    processes: int = 0
    cpu: float = 0  # cores in use now
    cpu_avg: list[float] = Field(default_factory=list)  # cores used on average over the last 1, 6 and 24 hours
    cpu_history: list[float] = Field(default_factory=list)  # cores per slot, aligned with UsageOut.cpu_start


class ProjectUsageOut(BaseModel):
    id: int
    name: str
    agents: list[AgentUsageOut]
    uploads: int  # its attachments
    dashboards: int = 0  # values and history of its dashboards (#217), in the database
    doc_questions: int = 0  # visitors' questions to its doc sites' assistants (#225), in the database
    other_disk: int  # a folder all its agents share, folders of former agents, the clones its branches land in
    other_memory: int
    other_cpu: float = 0  # the same for what runs in no agent's folder of it: shared folder, former agents, landing checks
    other_cpu_avg: list[float] = Field(default_factory=list)
    other_cpu_history: list[float] = Field(default_factory=list)


class FolderOut(BaseModel):
    name: str
    bytes: int


class CleanedOut(BaseModel):
    path: str
    what: str  # build | cache | folder | workdir | logs | home | tmp | server
    bytes: int = 0


class CleanupOut(BaseModel):
    """A cleanup (services/cleanup.py): by the manager, in an emergency by itself, or servers stopped for memory."""

    at: UTCDateTime
    level: str  # manager | emergency | trim | routine | after | builds | gap | memory
    freed: int = 0
    free_before: int = 0
    total: int = 0
    items: list[CleanedOut] = Field(default_factory=list)  # the biggest
    kept: list[str] = Field(default_factory=list)  # folders left alone, with the reason
    told: bool = False  # the manager was told
    by: str = ""  # the member who deleted it
    project: str = ""


class StorageNoticeOut(BaseModel):
    """A notice to managers that the disk is (soon) above the target (services/storage.py)."""

    at: UTCDateTime
    reason: str  # over | soon | emergency
    percent: float
    rate: float | None = None  # bytes per hour
    hours_target: float | None = None
    hours_full: float | None = None
    projects: list[str] = Field(default_factory=list)  # whose managers were told, the cause first


class StorageOut(BaseModel):
    """The agents' volume against its target: trend and forecast, and the last notices."""

    notify_percent: float
    emergency_percent: float
    percent: float | None = None
    rate: float | None = None  # bytes per hour; None: not known yet
    hours_target: float | None = None  # until the target is crossed (0: it is); None: not growing
    hours_95: float | None = None
    hours_full: float | None = None
    notices: list[StorageNoticeOut] = Field(default_factory=list)


class MachineOut(BaseModel):
    """What one runner's machine uses: disk, memory and CPU, with the projects that run on it."""

    runner_ok: bool
    measured_at: UTCDateTime | None = None  # when the folders were last measured
    measuring: bool = False
    volumes: list[VolumeOut] = Field(default_factory=list)
    projects: list[ProjectUsageOut] = Field(default_factory=list)
    shared: list[FolderOut] = Field(default_factory=list)  # parts of the agents' home: caches, toolchains
    other_disk: int = 0  # folders in the workspaces of no project
    memory_total: int = 0
    memory_used: int = 0
    memory_other: int = 0  # processes of the runner that work in no agent's folder: the runner itself, browsers
    cpu_cores: int = 0
    cpu_step: int = 300  # seconds per slot of the histories
    cpu_start: UTCDateTime | None = None  # the first slot of the histories (24 hours, oldest first)
    cpu_load: list[float] = Field(default_factory=list)  # host load average over 1, 5, 15 minutes
    cpu_load_history: list[float] = Field(default_factory=list)  # mean 1-minute load per slot
    cpu_other: float = 0  # cores used by what works in no project's folder: the runner itself, browsers, the system
    cpu_other_avg: list[float] = Field(default_factory=list)
    cpu_other_history: list[float] = Field(default_factory=list)


class RunnerUsageOut(MachineOut):
    """An external runner: connected, its numbers are current; away, they are the last known ones (if any)."""

    id: int
    name: str
    connected: bool
    last_seen_at: UTCDateTime | None = None  # when it was last connected
    known_at: UTCDateTime | None = None  # when the numbers are from; None: nothing known


class SearchModelState(BaseModel):
    name: str
    label: str
    state: str  # absent | downloading | loading | ready | failed
    progress: float | None = None  # while downloading: the share done
    error: str = ""


class SearchModelOption(BaseModel):
    """One of the models the settings offer (services/search/embedding.MODELS)."""

    name: str
    label: str
    tier: str  # small (lean) | balanced | large (best quality)
    description: str
    dim: int
    max_tokens: int
    licence: str
    download_mb: int
    ram_mb: int
    mmteb: float | None = None
    mmteb_retrieval: float | None = None
    recommended: bool = False
    estimate_seconds: int | None = None  # a full index of what is indexed now, with it, on this server


class SearchKindOut(BaseModel):
    items: int = 0  # indexed
    total: int | None = None  # in the source (projects with search on); None: not known (commits)
    chunks: int = 0
    embedded: int = 0  # chunks with a vector of the current model


class SearchErrorOut(BaseModel):
    at: UTCDateTime
    message: str


class SearchStatusOut(BaseModel):
    available: bool  # PostgreSQL with pgvector
    enabled: bool  # the setting
    model: SearchModelState  # what search uses
    next: SearchModelState | None = None  # the model the index is being made anew for
    documents: int = 0  # chunks in the index
    embedded: int = 0  # of them with a vector of the current model; the rest waits (backfill, changes)
    next_embedded: int = 0  # of them with a vector of the next model
    by_kind: dict[str, SearchKindOut] = Field(default_factory=dict)
    rate: float | None = None  # chunks embedded per second here, lately
    eta_seconds: int | None = None  # until every chunk has its vector (of the next model, while switching)
    errors: list[SearchErrorOut] = Field(default_factory=list)  # the indexer's last failures
    models: list[SearchModelOption] = Field(default_factory=list)


class SearchHitOut(BaseModel):
    kind: str  # ticket, report, decision, comment, note, commit, idea, doc, file
    ref: str
    title: str
    snippet: str  # the part of its text around the words searched for
    at: UTCDateTime
    changed_at: UTCDateTime
    ticket_number: int | None = None
    task_id: int | None = None  # the ticket it belongs to, to open it
    note_id: int | None = None
    idea_id: int | None = None
    doc_page_id: int | None = None  # a doc page (#118): open it in its site
    attachment_id: int | None = None  # a file (#157): its ticket (task_id) or idea opens it
    filename: str | None = None
    repo: str | None = None
    sha: str | None = None  # a commit's whole hash
    url: str | None = None  # a commit's page, where its repository has one


class ProjectSearchOut(BaseModel):
    # ok: by meaning and words; preparing: the model is not ready, by words only; off: the project's or the
    # installation's switch is off; unavailable: no PostgreSQL with pgvector here
    state: Literal["ok", "preparing", "off", "unavailable"]
    hits: list[SearchHitOut] = Field(default_factory=list)


class SearchModelIn(BaseModel):
    model: str = Field(min_length=1, max_length=100)


class UsageOut(MachineOut):
    """The built-in runner's machine (the fields of ``MachineOut``) and the app's, and the external runners'."""

    data: int | None = None  # the database and the key, in the app's data folder
    runners: list[RunnerUsageOut] = Field(default_factory=list)  # external runners that projects use, by name
    storage: StorageOut | None = None
    cleanups: list[CleanupOut] = Field(default_factory=list)  # newest first
    servers_stopped: CleanupOut | None = None  # by the memory cleanup, the last time


# --- provider accounts ----------------------------------------------------------------------


class AccountCreate(BaseModel):
    provider: str
    label: str = Field(default="", max_length=100)
    auth_mode: str
    secret: str | None = None  # token or API key
    endpoint_url: str = Field(default="", max_length=500)
    models: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=list, max_length=200)
    context_tokens: int = Field(default=0, ge=0, le=10_000_000)
    plan_size: float | None = Field(default=None, gt=0, le=1000)


class AccountUpdate(BaseModel):
    label: str | None = Field(default=None, max_length=100)
    auth_mode: str | None = None
    secret: str | None = None  # None = keep, "" = clear (then the environment's applies)
    enabled: bool | None = None
    endpoint_url: str | None = Field(default=None, max_length=500)
    models: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(default=None, max_length=200)
    context_tokens: int | None = Field(default=None, ge=0, le=10_000_000)
    plan_size: float | None = Field(default=None, ge=0, le=1000)  # 0 = as the provider says
    # Of a person's own subscription: who else may use it (services/permissions.may_use).
    share: Literal["private", "people", "everyone"] | None = None
    shared_with: list[int] | None = Field(default=None, max_length=1000)


class AccountOut(ORM):
    id: int
    provider: str
    label: str
    auth_mode: str
    enabled: bool
    secret_set: bool = False
    secret_from_env: bool = False  # no own secret, but the environment has one for this mode
    endpoint_url: str = ""
    models: list[str] = []
    context_tokens: int = 0
    plan_size: float | None = None
    owner_id: int | None = None  # None: the installation's; else a person's own
    owner_name: str = ""
    share: str = "private"
    shared_with: list[int] | None = None  # to its managers only
    can_manage: bool = False  # the viewer may change, test, share and delete it
    home_login: bool = False  # the installation's sign-in is still in the built-in runner's home (accounts.take_over)
    project_ids: list[int] | None = None  # the projects its owner gave it to (#93); to its managers only


class ProjectAccountOut(BaseModel):
    """A person's own subscription in a project's list of what members gave it (#93). Never a secret."""

    id: int
    provider: str
    label: str
    enabled: bool
    owner_id: int | None
    owner_name: str = ""
    mine: bool = False  # the viewer's own: they give it or take it back
    given: bool = False  # its owner gave it to this project
    blocked: bool = False  # the project's owner switched it off for the project
    used: bool = False  # the project's runs may use it now (also one shared with its owner)


class ProjectAccountGiveIn(BaseModel):
    given: bool


class ProjectAccountBlockIn(BaseModel):
    blocked: bool


class RepositoryOut(ORM):
    id: int
    project_id: int
    name: str
    url: str
    default_branch: str | None
    description: str
    check_command: str = ""
    quick_check_command: str = ""
    land_first: bool = False
    release_branch: str = ""
    tidy_branches: bool = True
    check_target_seconds: int = 0
    checks_baseline_seconds: int | None = None
    checks_verdict: str = ""
    agent_ids: list[int] = Field(default_factory=list)
    auth: RepoAuth = "default"
    token_user: str = ""
    has_token: bool = False
    ssh_public_key: str = ""  # to add at the git host, e.g. as a deploy key
    red_base: str | None = None  # the base branch, while its checks fail
    renamed: RenameOut | None = None  # the answer to a change that renamed it (services/renames.py)
    created_at: UTCDateTime


# --- projects -------------------------------------------------------------------------------


WorkspacePath = Annotated[str | None, Field(max_length=500)]


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    workspace_path: WorkspacePath = None
    github_token: str | None = None
    parallel_agents: int | None = Field(default=None, ge=0, le=20)
    account_id: int | None = None
    runner_id: int | None = None  # where it starts (None: the built-in runner); not sent: the owner's first allowed one
    repositories: list[RepositoryCreate] = Field(default_factory=list)
    first_steps: bool = False  # start with the three tickets that set a new project up (services/projects.FIRST_STEPS)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    language: str | None = Field(default=None, max_length=50)  # "" : the language each person writes in
    customer_languages: list[LanguageCode] | None = Field(default=None, min_length=1, max_length=30)  # the first is the default
    workspace_path: WorkspacePath = None
    setup_script: str | None = None
    github_token: str | None = None  # "" clears the override
    auto_wake_manager: bool | None = None
    continue_with_backlog: bool | None = None
    fast_checks: bool | None = None
    semantic_search: bool | None = None
    limit_pause: bool | None = None
    parallel_agents: int | None = Field(default=None, ge=0, le=20)  # null: the number from the settings again
    agent_limit: int | None = Field(default=None, ge=0, le=1000)  # team members it may have; null: no limit
    account_id: int | None = None  # null: the subscription with the most room again
    auto_archive_days: int | None = Field(default=None, ge=0, le=3650)
    review_days: int | None = Field(default=None, ge=0, le=365)
    attachment_retention_days: int | None = Field(default=None, ge=0, le=3650)  # files of done tickets; 0: never deleted; null: the PlainBoard default
    attachment_retention_min_mb: int | None = Field(default=None, ge=0, le=100000)  # only files from this size; 0: all; null: the default
    signal_retention_days: int | None = Field(default=None, ge=0, le=3650)  # signals nobody handled; 0: never deleted
    ask_provider: str | None = Field(default=None, max_length=50)  # questions: "" the default again
    ask_model: str | None = Field(default=None, max_length=100)
    ask_effort: str | None = Field(default=None, max_length=20)
    idea_provider: str | None = Field(default=None, max_length=50)  # sorting ideas: "" the same as questions again
    idea_model: str | None = Field(default=None, max_length=100)
    idea_effort: str | None = Field(default=None, max_length=20)
    cleanup_provider: str | None = Field(default=None, max_length=50)  # cleanup runs: "" the manager's provider again
    cleanup_model: str | None = Field(default=None, max_length=100)
    cleanup_effort: str | None = Field(default=None, max_length=20)


class ProjectAccountsIn(BaseModel):
    account_ids: list[int] = Field(max_length=200)  # the only accounts the project may use; empty: any


class ProjectOut(ORM):
    id: int
    name: str
    slug: str
    description: str
    language: str = ""
    customer_languages: list[str] = Field(default_factory=lambda: ["en"])  # the first is the default
    paused_at: UTCDateTime | None = None  # paused for good by a person, since then
    paused_by: str = ""
    limit_paused_at: UTCDateTime | None = None  # paused by PlainBoard: its subscriptions are nearly used up
    limit_resumes_at: UTCDateTime | None = None  # expected to go on then; None: unknown
    limit_pause: bool = True  # off: it never pauses before its limits
    workspace_path: str | None
    has_github_token: bool = False
    auto_wake_manager: bool
    continue_with_backlog: bool = True
    fast_checks: bool = True
    semantic_search: bool = True
    parallel_agents: int | None = None
    agent_limit: int | None = None  # team members it may have (manager and doc agents do not count); None: no limit
    account_id: int | None = None
    account_ids: list[int] = []  # the only accounts it may use, set by an admin; empty: any
    runner_id: int | None = None  # its external runner; None: the built-in one
    role: ProjectRole | None = None  # the asking user's role; not part of events, which go to everyone
    auto_archive_days: int
    review_days: int = 3
    attachment_retention_days: int | None = None  # None: follows the PlainBoard default (settings)
    attachment_retention_min_mb: int | None = None
    signal_retention_days: int = 30
    ask_provider: str = ""
    ask_model: str = ""
    ask_effort: str = ""
    idea_provider: str = ""
    idea_model: str = ""
    idea_effort: str = ""
    cleanup_provider: str = ""
    cleanup_model: str = ""
    cleanup_effort: str = ""
    label_colors: dict[str, str] = Field(default_factory=dict)
    created_at: UTCDateTime


# --- secrets --------------------------------------------------------------------------------


class SecretCreate(BaseModel):
    name: str = Field(pattern=r"^[A-Z_][A-Z0-9_]*$", max_length=100, description="Environment variable name")
    value: str = Field(min_length=1)
    description: str = Field(default="", max_length=300)


class SecretUpdate(BaseModel):
    value: str | None = None  # empty = keep
    description: str | None = Field(default=None, max_length=300)


class SecretOut(ORM):
    id: int
    project_id: int | None
    name: str
    description: str
    updated_at: UTCDateTime


# --- agents ---------------------------------------------------------------------------------


class AgentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: str = ""
    description: str = ""
    instructions: str = ""
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    toolset: ToolsetName = "full"
    context_limit_tokens: int | None = Field(default=None, ge=5000)
    keep_recent_messages: int | None = Field(default=None, ge=0, le=50)
    summary_model: str | None = None
    summary_effort: str | None = None  # "" or None: the installation's
    max_turns: int | None = Field(default=None, ge=1)
    color: str | None = None
    mcp_server_ids: list[int] | None = None
    all_repos: bool = True
    repository_ids: list[int] | None = None
    account_id: int | None = None  # None = automatic


class AgentUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    role: str | None = None
    description: str | None = None
    instructions: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    toolset: ToolsetName | None = None
    context_limit_tokens: int | None = Field(default=None, ge=5000)
    keep_recent_messages: int | None = Field(default=None, ge=0, le=50)
    summary_model: str | None = None
    summary_effort: str | None = None  # "" or None: the installation's
    max_turns: int | None = Field(default=None, ge=1)
    enabled: bool | None = None
    color: str | None = None
    mcp_server_ids: list[int] | None = None
    all_repos: bool | None = None
    repository_ids: list[int] | None = None
    account_id: int | None = None  # None = automatic


class AgentOut(ORM):
    id: int
    project_id: int
    name: str
    slug: str
    role: str
    is_manager: bool
    doc_site_id: int | None = None  # the doc agent of this doc site: hidden from team and board, set up in the site's settings
    description: str
    instructions: str
    provider: str
    model: str
    effort: str | None
    toolset: str
    context_limit_tokens: int
    keep_recent_messages: int
    summary_model: str
    summary_effort: str | None
    max_turns: int | None
    enabled: bool
    color: str
    mcp_server_ids: list[int] = Field(default_factory=list)
    all_repos: bool = True
    repository_ids: list[int] = Field(default_factory=list)
    account_id: int | None = None
    # live state
    status: Literal["idle", "queued", "running", "background"] = "idle"
    # queued: what its turn waits for, if not for another turn of it (a summary, a pause, its runner away or updating)
    waits_for: Literal["summary", "paused", "runner", "update"] | None = None
    running_jobs: int = 0
    job_commands: list[str] = Field(default_factory=list)  # what the running jobs are (shortened)
    open_todos: int = 0
    own_notes: int = 0
    context_tokens: int = 0
    base_context_tokens: int = 0  # fixed part of the context (system prompt, tools, memory)
    total_cost_usd: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0


# --- board ----------------------------------------------------------------------------------


CUSTOMER_TITLE_MAX = 150
CUSTOMER_DESCRIPTION_MAX = 400
USER_ACTION_MAX = 500
LanguageCode = Annotated[str, Field(pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$")]


class CustomerTextIn(BaseModel):
    title: str | None = Field(default=None, max_length=CUSTOMER_TITLE_MAX)
    description: str | None = Field(default=None, max_length=CUSTOMER_DESCRIPTION_MAX)


class CustomerText(BaseModel):
    title: str = ""
    description: str = ""


LabelColor = Literal["gray", "red", "orange", "amber", "green", "teal", "blue", "indigo", "purple", "pink"]


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    description: str = ""
    customer_title: str = Field(default="", max_length=CUSTOMER_TITLE_MAX)
    customer_description: str = Field(default="", max_length=CUSTOMER_DESCRIPTION_MAX)
    customer_texts: dict[LanguageCode, CustomerTextIn] = Field(default_factory=dict)  # per customer language; the default's = the two above
    status: Status = "backlog"
    priority: Priority = "medium"
    labels: list[str] = Field(default_factory=list)


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = None
    customer_title: str | None = Field(default=None, max_length=CUSTOMER_TITLE_MAX)
    customer_description: str | None = Field(default=None, max_length=CUSTOMER_DESCRIPTION_MAX)
    customer_texts: dict[LanguageCode, CustomerTextIn] | None = None  # merged per language and field
    status: Status | None = None
    priority: Priority | None = None
    labels: list[str] | None = None
    position: float | None = None
    user_action: str | None = Field(default=None, max_length=USER_ACTION_MAX)
    archived: bool | None = None


class UserActionDone(BaseModel):
    note: str = ""


class TaskIssue(BaseModel):
    """The issue a ticket was made of (#252)."""

    id: int
    title: str
    url: str
    number: str | None
    source_name: str
    source_kind: str


class TaskOut(ORM):
    id: int
    project_id: int
    number: int
    title: str
    description: str
    customer_title: str
    customer_description: str
    customer_texts: dict[str, CustomerText] = Field(default_factory=dict)  # the other customer languages
    status: str
    position: float
    priority: str
    labels: list[str]
    user_action: str
    archived_at: UTCDateTime | None = None
    created_by_agent_id: int | None
    created_at: UTCDateTime
    updated_at: UTCDateTime
    comment_count: int = 0
    attachment_count: int = 0
    active_agent_ids: list[int] = Field(default_factory=list)  # agents with open assignments
    manager_active: bool = False
    open_decisions: int = 0
    # Work is finished and only waits to land (no open assignment): its branch waits for a train, is checked, or is repaired.
    landing: Literal["waiting", "checking", "repairing", "held"] | None = None
    # Real work on the ticket (all turns of everyone, without waiting for jobs or queueing): work_seconds
    # plus, for each turn working now, the time since its anchor in working_since.
    work_seconds: int = 0
    working_since: list[UTCDateTime] = Field(default_factory=list)
    waiting_job: str | None = None  # the job its open assignments wait for while no turn works
    issue: TaskIssue | None = None  # the issue it was made of (#252)


class StatsDay(BaseModel):
    date: str  # UTC
    tickets_created: int = 0
    tickets_done: int = 0
    runs: int = 0
    failed_runs: int = 0
    tokens: int = 0  # input + output
    cost_usd: float = 0.0
    # How fast work reaches the base branch (see StatsPeriod).
    branches_landed: int = 0
    landing_seconds: int | None = None  # median from handing a branch over to it being on the base branch
    check_runs: int = 0
    check_runs_failed: int = 0
    assignments_done: int = 0
    repairs: int = 0  # of those: repairs for landing (a failed check run, a conflict)
    updates: int = 0  # times PlainBoard itself started with another version


class StatsPeriod(BaseModel):
    """What a period brought and what it cost: the same numbers for the period shown and the one
    before it, so that a change (a new version of PlainBoard, another way of working) can be seen."""

    tickets_done: int = 0
    branches_landed: int = 0
    landing_seconds: int | None = None
    check_runs: int = 0
    check_runs_failed: int = 0
    assignments_done: int = 0
    repairs: int = 0
    cost_usd: float = 0.0


class FlowFinding(BaseModel):
    """Something PlainBoard's own checks found that slows the team down (services/flow_check.py)."""

    key: str
    title: str
    detail: str
    action: str


class StatsVersion(BaseModel):
    at: UTCDateTime
    commit: str


class StatsAgent(BaseModel):
    agent_id: int
    runs: int = 0
    failed_runs: int = 0
    assignments_done: int = 0
    busy_seconds: int = 0
    tokens: int = 0
    cost_usd: float = 0.0


class StatsOut(BaseModel):
    days: list[StatsDay]
    agents: list[StatsAgent]
    open_tickets: int
    median_cycle_seconds: int | None = None  # from starting work on a ticket to done
    current: StatsPeriod = Field(default_factory=StatsPeriod)
    previous: StatsPeriod = Field(default_factory=StatsPeriod)  # the same number of days right before
    versions: list[StatsVersion] = Field(default_factory=list)  # PlainBoard's own updates in the period


class TokenProject(BaseModel):
    id: int
    name: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float = 0.0
    runs: int = 0
    tokens: list[int] = Field(default_factory=list)  # input + output per day, as TokenUsageOut.days
    costs: list[float] = Field(default_factory=list)  # per day


class TokenUsageOut(BaseModel):
    """Tokens and cost of the projects the user sees, per day (UTC) and in total, most expensive first."""

    days: list[str]
    projects: list[TokenProject]


class PublicTask(BaseModel):
    number: int
    lang: str  # the language of title and description: the one asked for, else the default
    title: str
    description: str
    status: str
    updated_at: UTCDateTime
    archived_at: UTCDateTime | None = None  # off the board (only with ?archived=include|only)


class PublicBoard(BaseModel):
    project: str
    languages: list[str]  # the customer languages, the default first
    default_language: str
    tasks: list[PublicTask]


class PublicIdea(BaseModel):
    id: int
    lang: str  # the language of title and description: the one asked for, else the default
    title: str
    description: str
    votes: int
    created_at: UTCDateTime
    updated_at: UTCDateTime


class PublicIdeas(BaseModel):
    project: str
    languages: list[str]
    default_language: str
    ideas: list[PublicIdea]


class PublicApiKeyIn(BaseModel):
    label: str = Field(default="", max_length=200)


class PublicApiKeyOut(ORM):
    id: int
    project_id: int
    label: str
    hint: str  # last characters of the key
    created_at: UTCDateTime
    last_used_at: UTCDateTime | None
    key: str | None = None  # only in the answer that creates the key


class AccessKeyOut(ORM):
    id: int
    label: str
    hint: str  # last characters of the key
    created_at: UTCDateTime
    last_used_at: UTCDateTime | None
    key: str | None = None  # only in the answer that creates the key


class PersonalTokenIn(BaseModel):
    label: str = Field(default="", max_length=200)
    read_only: bool = False
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)  # None: until revoked


class PersonalTokenOut(ORM):
    id: int
    label: str
    hint: str  # last characters of the token
    read_only: bool
    expires_at: UTCDateTime | None
    created_at: UTCDateTime
    last_used_at: UTCDateTime | None
    token: str | None = None  # only in the answer that creates the token


class McpConnectionOut(BaseModel):
    """An MCP client a person let in through OAuth (services/mcp_oauth.py)."""
    id: str
    client: str  # its name; empty: it gave none
    destination: str  # where its sign-in went back to
    read_only: bool
    created_at: UTCDateTime
    last_used_at: UTCDateTime | None
    expires_at: UTCDateTime


class CommentCreate(BaseModel):
    body: str = Field(min_length=1)


class CommentOut(ORM):
    id: int
    task_id: int
    author_kind: str
    author_agent_id: int | None
    author_name: str | None = None
    body: str
    created_at: UTCDateTime


class AttachmentOut(ORM):
    id: int
    task_id: int | None
    idea_id: int | None = None
    doc_site_id: int | None = None
    filename: str
    content_type: str
    size: int
    uploaded_by_agent_id: int | None
    created_at: UTCDateTime
    purged_at: UTCDateTime | None = None  # its file was deleted by the project's retention; the entry stays
    purged_after_days: int | None = None


class SignalOut(ORM):
    id: int
    source: str
    category: str
    title: str
    severity: str
    dedupe_key: str | None
    count: int
    status: str
    created_at: UTCDateTime
    last_at: UTCDateTime
    files: int = 0


class SignalPage(BaseModel):
    items: list[SignalOut]
    total: int
    counts: dict[str, int]  # the whole inbox per severity
    categories: list[str]
    sources: list[str]


class SignalDetail(SignalOut):
    body: str
    attachments: list[AttachmentOut]


class SignalTicketIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)
    title: str = Field(default="", max_length=300)
    ticket_number: int | None = None  # add them to this ticket instead


class SignalIdsIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)


class SignalKeyIn(BaseModel):
    label: str = Field(default="", max_length=200)
    expires_at: datetime | None = None


class SignalKeyOut(ORM):
    """In the shape of ``ApiKey`` (the UI's key list): ``label`` is the key's name."""

    id: int
    label: str
    hint: str
    created_by: str = ""
    created_at: UTCDateTime
    expires_at: UTCDateTime | None = None
    last_used_at: UTCDateTime | None = None
    key: str | None = None


class IssueSourceIn(BaseModel):
    kind: Literal["github", "gitea", "api"]
    name: str = Field(default="", max_length=200)
    repo: str = Field(default="", max_length=200)  # github, gitea: owner/name
    base_url: str = Field(default="", max_length=300)  # gitea: its installation (one an admin trusts, #283)
    repository_id: int | None = None  # github: a repository of the project (its token, its GitHub name)
    token: str | None = Field(default=None, max_length=500)  # github, gitea: its own token (issues read and write)
    pulls: bool = False  # github, gitea: read its pull requests too (#258)


class IssueSourcePatch(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    enabled: bool | None = None
    token: str | None = Field(default=None, max_length=500)  # github: its own token; "" removes it
    pulls: bool | None = None


class IssueSourceOut(BaseModel):
    id: int
    kind: str
    name: str
    repo: str
    base_url: str = ""  # gitea: its installation
    repository_id: int | None
    enabled: bool
    last_sync_at: UTCDateTime | None
    last_error: str
    issue_count: int = 0
    open_count: int = 0
    new_count: int = 0
    hint: str
    webhook_url: str = ""
    token_set: bool = False  # github: an own token (never shown)
    token_login: str = ""  # its GitHub account, read when it was saved
    pulls: bool = False  # github: its pull requests are read too
    created_at: UTCDateTime
    secret: str | None = None  # this once, when made or renewed


class IssuePull(BaseModel):
    """A pull request's state (#258): its branches, draft, merged, its checks (success|failure|pending|"")."""

    head: str = ""
    base: str = ""
    draft: bool = False
    merged: bool = False
    checks: str = ""


class IssueOut(BaseModel):
    attention_since: UTCDateTime | None
    id: int
    source_id: int
    source_name: str
    source_kind: str
    number: str | None
    title: str
    state: str
    new: bool
    author: str
    url: str
    labels: list[str]
    assignee: str
    comment_count: int
    task_id: int | None
    task_number: int | None = None
    task_status: str | None = None
    created_at: UTCDateTime
    updated_at: UTCDateTime
    kind: str = "issue"  # issue | pull
    pull: IssuePull | None = None


class IssueCommentOut(BaseModel):
    id: int
    author: str
    body: str
    created_at: UTCDateTime
    url: str
    outgoing: bool
    sent: bool | None = None
    attachments: list[AttachmentOut] = Field(default_factory=list)


class IssueGithubStatus(BaseModel):
    status: str  # GitHub's issue status PlainBoard last set (#269): Backlog, Todo, In progress, In review
    sent: bool
    error: str = ""  # GitHub's refusal (no rights, no issue statuses in the repository)


class IssueDetail(IssueOut):
    body: str
    comments: list[IssueCommentOut]
    attachments: list[AttachmentOut]
    github_status: IssueGithubStatus | None = None


class IssuePage(BaseModel):
    items: list[IssueOut]
    total: int
    counts: dict[str, int]


class IssueTicketIn(BaseModel):
    title: str = Field(default="", max_length=300)
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    status: Literal["backlog", "todo"] = "backlog"
    ticket_number: int | None = None  # link to this ticket instead of making one


class IssueReplyIn(BaseModel):
    body: str = Field(min_length=1, max_length=65000)


class IssueIdsIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)


class IssueTemplates(BaseModel):
    accepted: str | None = Field(default=None, max_length=4000)
    in_progress: str | None = Field(default=None, max_length=4000)
    done: str | None = Field(default=None, max_length=4000)


class IssueAttentionIn(BaseModel):
    pending: bool


IssueNotifications = Literal["off", "inbox", "wake"]


class IssueSettingsIn(BaseModel):
    manager_notifications: IssueNotifications | None = None
    auto_reply: bool | None = None
    templates: IssueTemplates | None = None
    set_assignee: bool | None = None
    manager_manages: bool | None = None
    pull_templates: IssueTemplates | None = None  # pull requests: each sent only with a text (#258)


class IssueSettingsOut(BaseModel):
    manager_notifications: IssueNotifications
    auto_reply: bool
    templates: dict[str, str]
    set_assignee: bool
    manager_manages: bool
    pull_templates: dict[str, str]


class RetentionCount(BaseModel):
    count: int
    bytes: int


class RetentionPreviewOut(BaseModel):
    """What a retention setting would delete: at once, and within the next ``soon_days``."""

    now: RetentionCount
    soon: RetentionCount
    soon_days: int
    projects: int | None = None  # the PlainBoard default: how many projects follow it


class AssignmentOut(ORM):
    id: int
    project_id: int
    task_id: int | None
    agent_id: int
    created_by_agent_id: int | None
    title: str
    instructions: str
    effort: str | None = None
    status: str
    result: str | None
    run_id: int | None
    created_at: UTCDateTime
    finished_at: UTCDateTime | None
    scratchpad: str | None = None


class DecisionOption(BaseModel):
    label: str = Field(min_length=1, max_length=200)
    description: str = ""
    attachment_ids: list[int] = Field(default_factory=list, description="Files showing this option")


class DecisionAnswer(BaseModel):
    option_index: int | None = Field(default=None, ge=0)
    text: str = ""


class DecisionOut(ORM):
    id: int
    task_id: int
    requested_by_agent_id: int | None
    question: str
    details: str
    options: list[DecisionOption]
    attachment_ids: list[int]
    status: str
    answer_option: int | None
    answer_text: str
    answered_by: str | None
    answered_at: UTCDateTime | None
    created_at: UTCDateTime


CommitRepository = Annotated[str, Field(max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9._~:/-]*$")]
CommitSha = Annotated[str, Field(pattern=r"^(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})$")]


class CommitRefKey(BaseModel):
    repository: CommitRepository
    sha: CommitSha


class CommitRefCreate(CommitRefKey):
    url: AnyHttpUrl | None = None

    @model_validator(mode="after")
    def no_credentials_in_url(self) -> "CommitRefCreate":
        if self.url is not None and (self.url.username is not None or self.url.password is not None):
            raise ValueError("Use a commit URL without credentials")
        return self


class CommitRefOut(ORM):
    repository: str
    sha: str
    url: str | None


class TaskDetail(TaskOut):
    commit_refs: list[CommitRefOut] = Field(default_factory=list)
    # Where the ticket stands, kept by PlainBoard from the reports ("" while it has only a few).
    state: str = ""
    state_updated_at: UTCDateTime | None = None
    comments: list[CommentOut] = Field(default_factory=list)
    attachments: list[AttachmentOut] = Field(default_factory=list)
    assignments: list[AssignmentOut] = Field(default_factory=list)
    decisions: list[DecisionOut] = Field(default_factory=list)


# --- chat & runs ----------------------------------------------------------------------------


class ChatMessageIn(BaseModel):
    text: str = ""
    attachment_ids: list[int] = Field(default_factory=list)
    # Chosen by the browser per message: sent again (no answer came, the server restarted), it is not taken twice.
    client_key: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def not_empty(self) -> ChatMessageIn:
        if not self.text.strip() and not self.attachment_ids:
            raise ValueError("Message is empty")
        return self


class MessageOut(ORM):
    id: int
    conversation_id: int
    role: str
    kind: str
    content: str
    meta: dict[str, Any]
    run_id: int | None
    created_at: UTCDateTime


class ConversationOut(ORM):
    id: int
    agent_id: int
    provider_session_id: str | None
    context_tokens: int
    session_base_tokens: int = 0
    context_limit_tokens: int = 0
    compressions: int
    has_summary: bool = False
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float
    messages: list[MessageOut] = Field(default_factory=list)
    has_more: bool = False


class ChatPartOut(BaseModel):
    """One message of a chat run: several wait for the same turn when people write before it starts."""

    id: int
    author: str | None = None
    text: str = ""
    attachment_ids: list[int] = Field(default_factory=list)
    at: UTCDateTime
    key: str | None = None  # the sender's own id of it (``ChatMessageIn.client_key``): its outbox lets go of it


class RunOut(ORM):
    id: int
    project_id: int
    agent_id: int
    trigger: str
    status: str
    input_text: str
    attachment_ids: list[int] = Field(default_factory=list)
    effort: str | None = None
    task_id: int | None
    assignment_id: int | None
    schedule_id: int | None
    source_agent_id: int | None
    parent_run_id: int | None
    author_name: str | None = None  # a chat message: the person who wrote it
    parts: list[ChatPartOut] | None = None  # a chat run: its messages, each shown on its own
    result_text: str | None
    error: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cost_usd: float
    num_turns: int
    context_tokens: int
    created_at: UTCDateTime
    started_at: UTCDateTime | None
    finished_at: UTCDateTime | None
    stop_requested_at: UTCDateTime | None = None
    read_at: UTCDateTime | None = None  # a waiting chat message: when its busy agent read it


# --- notes / schedules / mcp ----------------------------------------------------------------


class NoteCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    content: str = ""
    pinned: bool = False


class NoteUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    content: str | None = None
    pinned: bool | None = None


class NoteOut(ORM):
    id: int
    project_id: int
    title: str
    content: str
    pinned: bool
    created_by_agent_id: int | None
    created_at: UTCDateTime
    updated_at: UTCDateTime


class AgentNoteBody(BaseModel):
    text: str = Field(min_length=1, max_length=500)


class AgentNoteOut(ORM):
    id: int
    project_id: int
    agent_id: int
    text: str
    created_by_agent_id: int | None
    created_at: UTCDateTime
    updated_at: UTCDateTime


TodoState = Literal["open", "done", "archived"]


class TodoCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", description="Markdown, as detailed as needed")


class TodoUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = None
    done: bool | None = None
    agent_id: int | None = None


class TodoOut(ORM):
    id: int
    project_id: int
    agent_id: int
    title: str
    description: str
    done_at: UTCDateTime | None
    created_by_agent_id: int | None
    created_at: UTCDateTime
    updated_at: UTCDateTime


class TodoPage(BaseModel):
    items: list[TodoOut]
    total: int


class ScheduleCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    agent_id: int
    prompt: str = Field(min_length=1)
    kind: Literal["once", "cron"]
    run_at: datetime | None = None  # naive = in `timezone`
    cron: str | None = None
    timezone: str | None = None
    enabled: bool = True
    skip_quiet: bool = False  # leave out a run when nothing happened in the project since the last one


class ScheduleUpdate(BaseModel):
    name: str | None = None
    agent_id: int | None = None
    prompt: str | None = None
    kind: Literal["once", "cron"] | None = None
    run_at: datetime | None = None
    cron: str | None = None
    timezone: str | None = None
    enabled: bool | None = None
    skip_quiet: bool | None = None


class ScheduleOut(ORM):
    id: int
    project_id: int
    agent_id: int
    name: str
    prompt: str
    kind: str
    run_at: UTCDateTime | None
    cron: str | None
    timezone: str
    enabled: bool
    skip_quiet: bool = False
    next_run_at: UTCDateTime | None
    last_run_at: UTCDateTime | None
    last_run_id: int | None
    created_at: UTCDateTime


class McpServerCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")
    transport: Literal["stdio", "http", "sse"]
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    all_agents: bool = True
    global_scope: bool = False  # available in every project


class McpServerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")
    transport: Literal["stdio", "http", "sse"] | None = None
    command: str | None = None
    args: list[str] | None = None
    url: str | None = None
    env: dict[str, str] | None = None  # values "***" keep the stored secret
    headers: dict[str, str] | None = None
    enabled: bool | None = None
    all_agents: bool | None = None


class McpServerOut(ORM):
    id: int
    project_id: int | None
    name: str
    transport: str
    command: str | None
    args: list[str]
    url: str | None
    env: dict[str, str] = Field(default_factory=dict)  # values masked
    headers: dict[str, str] = Field(default_factory=dict)  # values masked
    enabled: bool
    all_agents: bool
    agent_ids: list[int] = Field(default_factory=list)


class SkillOut(ORM):
    id: int
    name: str
    description: str
    enabled: bool
    all_agents: bool
    agent_ids: list[int] = Field(default_factory=list)
    source: str
    source_url: str
    source_ref: str
    source_path: str
    content_hash: str
    size: int
    file_count: int
    updated_at: UTCDateTime


class SkillImport(BaseModel):
    url: str = Field(max_length=500)
    ref: str = Field(default="", max_length=200)
    path: str = Field(default="", max_length=300)
    all_agents: bool = True
    agent_ids: list[int] = Field(default_factory=list)


class SkillUpdate(BaseModel):
    enabled: bool | None = None
    all_agents: bool | None = None
    agent_ids: list[int] | None = None


# --- settings -------------------------------------------------------------------------------


class SettingsOut(BaseModel):
    values: dict[str, Any]  # secrets are returned as bool "is set"
    secrets: list[str]
    env_fallbacks: dict[str, bool]


class SettingsUpdate(BaseModel):
    values: dict[str, Any]


class CheckOut(BaseModel):
    ok: bool
    detail: str


class ExportIn(BaseModel):
    passphrase: str = ""  # seals the credentials into the file; without one they stay behind
    chats: bool = True


class ImportOut(BaseModel):
    project: ProjectOut
    counts: dict[str, int]  # what came along, by table
    missing: list[str]  # credentials that did not, to enter again


class PauseMoving(BaseModel):
    """Something that still moves while everything is being paused."""

    what: Literal["turn", "job", "check"]  # an agent's turn, a job an assignment waits for, a check of finished branches
    project: str
    agent: str = ""
    detail: str = ""


class PauseOut(BaseModel):
    paused: bool
    by: str = ""
    since: UTCDateTime | None = None
    standing: bool = False  # paused, and nothing moves any more: PlainBoard can be restarted
    moving: list[PauseMoving] = Field(default_factory=list)
    servers: int = 0  # servers (previews) agents left running: they end if the runner restarts


class PreviewOut(BaseModel):
    """A web server an agent has started and left running, as the UI lists it."""

    port: int
    title: str  # of the page it starts with; may be empty
    local: bool  # listens on 127.0.0.1 only: it opens in the browser window, not at /preview/<port>/
    base: bool = False  # it has /preview-base/<port>/ as its base path: that is where it opens
    job_id: int
    agent_id: int
    command: str
    started_at: UTCDateTime
    access: Literal["private", "password", "public"]  # who opens it without the login (share_preview)
    shared_until: UTCDateTime | None = None


# --- runners --------------------------------------------------------------------------------


class RunnerIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class RunnerOut(BaseModel):
    """An external runner, as Settings > Runners lists it. Disk and memory only while it is connected."""

    id: int
    name: str
    connected: bool
    version: str = ""  # the commit it runs, short; empty: not known
    version_ok: bool = True  # the same as the app's (or one of them is not known)
    updating: bool = False  # it runs idle to update itself to the app's version, or restarts for it
    restart_by: UTCDateTime | None = None  # while updating: it restarts at the latest then, whatever still runs
    last_seen_at: UTCDateTime | None = None
    created_at: UTCDateTime
    projects: list[str] = []
    disk_total: int = 0
    disk_used: int = 0
    memory_total: int = 0
    memory_used: int = 0


class RunnerCreated(BaseModel):
    """Shown once: the token is stored only as a hash."""

    runner: RunnerOut
    token: str
    command: str  # docker run ...
    compose: str  # the same as a docker-compose.yml


class RunnerChoice(BaseModel):
    id: int | None  # None: the built-in runner
    name: str
    connected: bool


class ProjectRunnerOut(BaseModel):
    runner_id: int | None
    runners: list[RunnerChoice]
    busy: str = ""  # why it can't be switched right now; empty: it can


class UnpushedItem(BaseModel):
    agents: list[str]  # whose workspace it is (several: a project folder they share)
    repo: str  # the clone, relative to the workspace
    problems: list[str]


class UnpushedOut(BaseModel):
    """Work in the project's workspaces on its current runner that is on no remote: it stays behind on a move."""

    runner: str  # the current runner's name
    checked: bool  # False: the runner could not be asked (``detail`` says why)
    detail: str = ""
    items: list[UnpushedItem] = []


class ProjectRunnerIn(BaseModel):
    runner_id: int | None


# --- events ---------------------------------------------------------------------------------


class Event(BaseModel):
    type: str
    data: dict[str, Any] = Field(default_factory=dict)


# --- flow: what works where, is checked and lands (services/flow.py) ----------------------------


class FlowRepo(BaseModel):
    id: int
    name: str
    base: str  # the base branch
    land_first: bool  # branches land before their checks (a development branch)
    typical_check_seconds: int | None  # the median of the last check runs that landed; None until there is one
    check_target_seconds: int
    red: bool  # the base branch fails its checks
    release: str = ""  # the release branch it is promoted to on request (#129); empty: none


class FlowJob(BaseModel):
    id: int
    command: str
    started_at: UTCDateTime


class FlowWork(BaseModel):
    """What an agent is busy with right now: a turn (or one waiting to start) and the jobs it left running."""

    agent_id: int
    status: Literal["running", "queued", "background"]
    run_id: int | None = None
    trigger: str | None = None
    since: UTCDateTime | None = None
    task_id: int | None = None
    task_number: int | None = None
    title: str = ""  # the work order, if the turn is one
    repair: bool = False  # PlainBoard ordered it: a branch or train that failed its checks
    branch: str | None = None  # the branch it repairs, if one
    jobs: list[FlowJob] = Field(default_factory=list)


class FlowBranch(BaseModel):
    id: int
    repository_id: int
    branch: str
    title: str
    agent_id: int | None
    task_id: int | None
    task_number: int | None
    status: Literal["waiting", "checking", "repairing", "merged", "stuck", "closed"]
    train_id: int | None
    failures: int  # times it went back to its author
    since: UTCDateTime  # when it entered this state
    merged_at: UTCDateTime | None
    conflict_files: list[str] = Field(default_factory=list)
    held: Literal["message", "manager"] | None = None  # it does not land until its author hands it over again / the manager releases it
    held_reason: str = ""


class FlowTrain(BaseModel):
    id: int
    repository_id: int
    status: Literal["checking", "blocked", "landed", "failed", "aborted"]
    direct: bool  # its branches landed first, the checks look at the base branch afterwards
    size: int  # branches on it; 0: a look at the base branch
    started_at: UTCDateTime
    finished_at: UTCDateTime | None
    check_seconds: int
    failed_checks: list[str] = Field(default_factory=list)
    repaired_group: bool = False  # branches that failed together, checked again as a group
    escalated: bool = False
    branches: list[str] = Field(default_factory=list)


class PromotionTicket(BaseModel):
    task_id: int | None
    task_number: int | None
    title: str  # the ticket's, else the branch's
    branch: str


class PromotionCommit(BaseModel):
    sha: str
    author: str
    date: str
    message: str  # its subject line


class PromotionOut(BaseModel):
    id: int
    repository_id: int
    base: str
    release: str
    sha: str
    tag: str
    status: Literal["checking", "promoted", "pull_request", "failed"]
    how: str
    url: str
    detail: str
    commits: int
    tickets: int
    by: str
    started_at: UTCDateTime
    finished_at: UTCDateTime | None


class PromotionPreview(BaseModel):
    """What a promotion of the base branch to the release branch would bring now (#129)."""

    repository_id: int
    base: str
    release: str
    sha: str
    release_sha: str | None
    fast_forward: bool  # else a merge commit (the release branch has commits of its own)
    total: int  # commits the release branch lacks
    commits: list[PromotionCommit]
    tickets: list[PromotionTicket]  # branches that landed on the base branch since the last promotion
    checked: bool  # this exact commit passed its checks already: no check run needed
    running: PromotionOut | None = None  # a promotion that is on its way


class PromoteIn(BaseModel):
    tag: str = Field(default="", max_length=100, pattern=r"^[^\s~^:?*\[\\]*$")
    sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,64}$")  # the commit the preview showed; None: the head now


class FlowLive(BaseModel):
    now: UTCDateTime
    repositories: list[FlowRepo]
    work: list[FlowWork]
    branches: list[FlowBranch]  # on their way (waiting, checking, repairing, stuck) and the last ones that landed
    trains: list[FlowTrain]  # being checked now (or blocked)
    promotions: list[PromotionOut] = Field(default_factory=list)  # per repository: the running one and the last one


class FlowRepair(BaseModel):
    agent_id: int | None
    assignment_id: int | None
    at: UTCDateTime


class FlowHistoryItem(BaseModel):
    id: str
    kind: Literal["train", "sweep", "stuck"]
    at: UTCDateTime
    repository_id: int | None
    train: FlowTrain | None = None
    repairs: list[FlowRepair] = Field(default_factory=list)  # who was ordered to repair what failed
    detail: str = ""  # a sweep: the branches removed; stuck: why


class FlowHistory(BaseModel):
    items: list[FlowHistoryItem]
    next_before: UTCDateTime | None  # ask for the next page with this; None: that was all


class FlowStep(BaseModel):
    key: Literal["handed", "failed", "repair", "checking", "landed", "stuck", "released"]
    state: Literal["done", "now", "todo"]
    at: UTCDateTime | None = None
    detail: str = ""


class FlowTicketBranch(BaseModel):
    branch: FlowBranch
    repository: str
    train: FlowTrain | None
    steps: list[FlowStep]


# --- ideas (services/ideas.py, orchestration/ideas.py) -----------------------------------------

IDEA_TEXT_MAX = 100_000  # the ideas field says so when a paste is longer (frontend: IDEA_TEXT_MAX)


class IdeaCreate(BaseModel):
    text: str = Field(min_length=1, max_length=IDEA_TEXT_MAX)
    title: str = Field(default="", max_length=200)
    topic_id: int | None = None  # placed by a person: the model leaves its topic alone
    x: float | None = None
    y: float | None = None


class IdeaUpdate(BaseModel):
    text: str | None = Field(default=None, min_length=1, max_length=IDEA_TEXT_MAX)
    title: str | None = Field(default=None, max_length=200)
    topic_id: int | None = None  # sent as null: out of its topic (unsorted)
    x: float | None = None
    y: float | None = None
    votes: int | None = Field(default=None, ge=0, le=1000000)
    customer_title: str | None = Field(default=None, max_length=CUSTOMER_TITLE_MAX)
    customer_description: str | None = Field(default=None, max_length=CUSTOMER_DESCRIPTION_MAX)
    customer_texts: dict[LanguageCode, CustomerTextIn] | None = None  # merged per language and field


class IdeaOption(BaseModel):
    label: str
    description: str = ""
    resolve: str = ""  # an option of a conflict question, done without the model: keep:<kept>:<left out> | both:<a>:<b>


class IdeaOut(ORM):
    id: int
    project_id: int
    title: str
    text: str
    author: str
    status: str  # open | reading (typed, the model reads it soon) | taken | dismissed | merged
    topic_id: int | None
    topic_manual: bool
    task_id: int | None
    task_number: int | None = None
    merged_into_id: int | None
    hint: str
    sort_state: str  # pending | sorted | failed
    x: float | None
    y: float | None
    votes: int
    similar: list[int] = Field(default_factory=list)  # open ideas kept apart from it on purpose (not merged although close)
    duplicate_of: int | None = None  # to be merged into this one
    conflicts: list[int] = Field(default_factory=list)  # open ideas it contradicts, until the person decides
    question: str  # the model's question to the person; "" none
    question_options: list[IdeaOption]  # the first is recommended; a free answer is possible too
    question_status: str  # "" | open | answered | withdrawn
    question_answer: str
    question_at: UTCDateTime | None
    closed_at: UTCDateTime | None
    closed_reason: str
    handed_over_at: UTCDateTime | None = None  # handed to the manager, not yet taken or left out (#163)
    customer_title: str = ""  # public via the API while open (#220)
    customer_description: str = ""
    customer_texts: dict[str, CustomerText] = Field(default_factory=dict)  # the other customer languages
    attachments: list[AttachmentOut] = Field(default_factory=list)
    created_at: UTCDateTime
    updated_at: UTCDateTime


class IdeaVersionOut(ORM):
    id: int
    idea_id: int
    title: str
    text: str
    source: str  # who replaced it: user | ai | undo
    created_at: UTCDateTime


class IdeaAnswer(BaseModel):
    option_index: int | None = Field(default=None, ge=0)
    text: str = Field(default="", max_length=IDEA_TEXT_MAX)


class IdeaTopicIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    color: int | None = Field(default=None, ge=0, le=9)
    x: float | None = None
    y: float | None = None


class IdeaTopicOut(ORM):
    id: int
    project_id: int
    name: str
    color: int
    hint: str
    manual: bool
    x: float | None
    y: float | None


class IdeaChangeOut(ORM):
    """One step on the board of ideas, to show ("added to 'Booking'") and undo (POST .../changes/{id}/undo)."""

    id: int
    project_id: int
    kind: str  # new | several | amend | merge | split | resolve | question | edit | reorder
    source: str  # input | answer | user | auto | button
    author: str
    summary: dict[str, Any]
    created_at: UTCDateTime
    undone_at: UTCDateTime | None
    ideas: list[IdeaOut] = Field(default_factory=list)  # the ideas it touched, as they are now (with an answer only)


class IdeaModelBlocked(BaseModel):
    """The idea model set can't be used: the project may use no subscription of its provider."""

    provider: str
    provider_label: str
    model: str


class IdeasOut(BaseModel):
    topics: list[IdeaTopicOut]
    ideas: list[IdeaOut]
    sorting: bool = False  # the model is sorting ideas right now
    model_blocked: IdeaModelBlocked | None = None  # ideas stay unsorted until that is changed


class IdeaHandOver(BaseModel):
    """Ideas for the manager to make tickets of; no ids: all open ones."""

    idea_ids: list[int] | None = None
    message: str = Field(default="", max_length=10000)


class IdeaHandOverOut(BaseModel):
    agent_id: int  # the manager: its chat has the message
    ideas: list[IdeaOut]


class IdeaTicketIn(BaseModel):
    """One idea straight into a ticket; what is not sent comes from the idea."""

    status: Literal["backlog", "todo"] = "backlog"
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = None
    priority: Priority = "medium"
    labels: list[str] = Field(default_factory=list)


class IdeaTicketOut(BaseModel):
    ticket: TaskOut
    idea: IdeaOut


# --- doc sites (#118, services/docs.py) -----------------------------------------------------------------

DocSlug = Annotated[str, Field(max_length=80, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]


Color = Annotated[str, Field(max_length=9, pattern=r"^(#[0-9a-fA-F]{3}|#[0-9a-fA-F]{6}|#[0-9a-fA-F]{8})?$")]


class DocThemeColors(BaseModel):
    """One mode (light or dark) of a site's theme; "" keeps the site's own colour."""

    accent: Color = ""  # links, the marked page, the logo mark
    page: Color = ""  # the background
    surface: Color = ""  # cards, code, menus
    text: Color = ""  # (lighter shades for secondary text and lines follow from it)


class DocThemeLink(BaseModel):
    label: str = Field(min_length=1, max_length=40)
    url: str = Field(min_length=1, max_length=500)  # http(s), mailto: or an address on this host (/...)


class DocTheme(BaseModel):
    """A doc site's own look (#121, services/docs_theme.py). Every field at its default: the site as every site looks."""

    logo_light: int | None = None  # a file of the site (an image)
    logo_dark: int | None = None  # in dark mode; none: logo_light
    favicon: int | None = None
    show_name: bool = True  # the site's name beside the logo
    light: DocThemeColors = Field(default_factory=DocThemeColors)
    dark: DocThemeColors = Field(default_factory=DocThemeColors)
    font_family: str = Field(default="", max_length=200)  # a CSS font-family list; "": the site's own (Inter)
    font_url: str = Field(default="", max_length=500)  # https: a web font's stylesheet (e.g. Google Fonts)
    radius: int | None = Field(default=None, ge=0, le=28)  # px of a card's corner, the rest in proportion; None: 14
    links: list[DocThemeLink] = Field(default_factory=list, max_length=6)  # in the header (back to the website)
    css: str = Field(default="", max_length=20000)  # applied on the public site only, after everything else


class DocThemePreviewOut(BaseModel):
    css: str


DocPageSlug = Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]


class DocCustomText(BaseModel):
    title: str = Field(default="", max_length=200)
    body: str = Field(default="", max_length=200000)


class DocCustomPageCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    slug: DocPageSlug | None = None  # None: from the title
    body: str = Field(default="", max_length=200000)
    texts: dict[str, DocCustomText] = Field(default_factory=dict)  # the site's further languages


class DocCustomPageUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    slug: DocPageSlug | None = None
    body: str | None = Field(default=None, max_length=200000)
    texts: dict[str, DocCustomText] | None = None  # replaces all of them
    position: int | None = Field(default=None, ge=0)


class DocCustomPageOut(BaseModel):
    id: int
    site_id: int
    position: int
    title: str
    slug: str
    body: str
    texts: dict[str, DocCustomText]
    path: str  # under the site: p/<slug>
    edited_by: str
    updated_at: UTCDateTime


class DocSiteCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    slug: DocSlug | None = None  # None: from the name
    description: str = Field(default="", max_length=300)
    spec: str = Field(default="", max_length=20000)
    published: bool = False
    public: bool = False  # published and public: everyone; published and private: people with a role in the project
    language: str = Field(default="en", max_length=20)
    languages: list[str] = Field(default_factory=list, max_length=30)
    agent_provider: str | None = Field(default=None, max_length=50)  # its doc agent; None: the installation's defaults
    agent_model: str | None = Field(default=None, max_length=100)
    agent_effort: str | None = Field(default=None, max_length=20)
    versioned: bool = False  # versions (#126); off: always the current state


Translator = Literal["", "llm", "deepl", "google"]


class DocSiteUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    slug: DocSlug | None = None
    description: str | None = Field(default=None, max_length=300)
    spec: str | None = Field(default=None, max_length=20000)
    versioned: bool | None = None  # versions (#126): off again, they stay but are not served
    restructure_check: bool | None = None  # its doc agent proposes larger restructurings now and then (#156)
    check_budget: int | None = Field(default=None, ge=0, le=200_000)  # tokens of pages its doc agent checks a day (#190); 0: none
    published: bool | None = None
    public: bool | None = None
    languages: list[str] | None = Field(default=None, max_length=30)  # further languages, translated
    translator: Translator | None = None
    translate_provider: str | None = Field(default=None, max_length=50)  # llm: "" = the project's default provider
    translate_model: str | None = Field(default=None, max_length=100)  # llm: "" = the provider's small model
    agent_provider: str | None = Field(default=None, max_length=50)  # its doc agent
    agent_model: str | None = Field(default=None, max_length=100)
    agent_effort: str | None = Field(default=None, max_length=20)  # "": the installation's default
    # Its assistant for visitors (#119): provider "" = Claude (the only one so far), model "" = its small one.
    assistant_enabled: bool | None = None
    assistant_provider: str | None = Field(default=None, max_length=50)
    assistant_model: str | None = Field(default=None, max_length=100)
    assistant_effort: str | None = Field(default=None, max_length=20)
    assistant_code: bool | None = None  # may read the code and the board's public texts: see assistant_warning
    assistant_daily_messages: int | None = Field(default=None, ge=1, le=100000)
    assistant_daily_cost: float | None = Field(default=None, ge=0, le=100000)  # USD per day; 0: no cap
    assistant_max_tokens: int | None = Field(default=None, ge=128, le=8192)
    assistant_keep_days: int | None = Field(default=None, ge=1, le=3650)  # its stored questions (#225)
    assistant_check: Literal["", "model", "jev"] | None = None  # its check of questions (#226): off, own model, Jev AI
    assistant_check_model: str | None = Field(default=None, max_length=100)  # "": the provider's small one
    assistant_check_threshold: float | None = Field(default=None, gt=0, le=1)  # confidence from which a question is refused
    assistant_check_fail_open: bool | None = None  # the check failed: answer anyway (else refused)
    theme: DocTheme | None = None  # its look (#121); DocTheme() as it is: none


class DocQuestionOut(BaseModel):
    """A visitor's question to a doc site's assistant (#225); ``answer`` only when one is asked for."""

    id: int
    at: UTCDateTime
    status: str  # answered | declined (the docs did not answer) | blocked (its check, #226) | error | limit | cancelled
    category: str = ""  # blocked: why; "check_failed": the check failed
    check_error: str = ""
    question: str
    answer: str = ""
    lang: str = ""
    release: str = ""
    page: str = ""
    conversation: str = ""  # a keyed hash: the questions of one conversation share it
    seconds: float = 0.0
    tokens: int = 0
    cost_usd: float = 0.0
    model: str = ""


class DocQuestionsOut(BaseModel):
    items: list[DocQuestionOut]
    total: int


class DocAssistantDayOut(BaseModel):
    date: str  # YYYY-MM-DD, UTC
    questions: int = 0
    conversations: int = 0
    visitors: int = 0
    declined: int = 0
    blocked: int = 0  # refused by its check (#226)
    failed: int = 0  # errors and limits
    cost_usd: float = 0.0


class DocAssistantTopicOut(BaseModel):
    """Questions about the same thing, grouped by meaning or words without a model call."""

    question: str  # the one asked most in this group
    count: int
    declined: int = 0
    failed: int = 0
    last_at: UTCDateTime
    examples: list[str] = Field(default_factory=list)  # other wordings


class DocAssistantStatsOut(BaseModel):
    days: list[DocAssistantDayOut]
    questions: int
    conversations: int
    visitors: int
    cost_usd: float
    statuses: dict[str, int]
    categories: dict[str, int] = Field(default_factory=dict)  # of the blocked questions, and "check_failed" (#226)
    median_seconds: float | None = None
    daily_messages: int  # the site's caps per day
    daily_cost: float
    keep_days: int
    topics: list[DocAssistantTopicOut] = Field(default_factory=list)


class DocTranslationModelOut(BaseModel):
    """What the site's "llm" translations run on right now (#178), as the doc watcher decides it."""

    provider: str
    model: str
    provider_from: str  # "site" | "agent": its own setting or its doc agent's provider
    model_from: str  # "site" | "small": its own setting or the provider's small model
    problem: str = ""  # why it can't run (no subscription the project may use, no sign-in); "": it can


class DocKeysIn(BaseModel):
    """Write-only; "" removes a key, None keeps it."""

    deepl: str | None = Field(default=None, max_length=200)
    google: str | None = Field(default=None, max_length=200)
    jev: str | None = Field(default=None, max_length=500)  # the assistant's question check through DefAPI (#226)


class DocTranslationItem(BaseModel):
    lang: str
    title: str
    state: Literal["current", "outdated", "missing", "failed"]
    translated_by: str = ""
    translated_at: UTCDateTime | None = None
    error: str = ""


class DocTranslationOut(DocTranslationItem):
    body: str


class DocTranslationIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(max_length=200000)


class DocDomainIn(BaseModel):
    domain: str = Field(max_length=253)  # "" removes it


class DocDomainOut(BaseModel):
    """What the user sets up for the site's own domain (the UI words it): a CNAME, or a public hostname of a
    Cloudflare tunnel, from ``domain`` to ``target``; PlainBoard then reads ``verify_url`` and expects ``token``."""

    domain: str
    target: str  # the host this PlainBoard is reached at (where the request came to)
    verify_url: str
    token: str
    verified_at: UTCDateTime | None = None
    cloudflare_token_set: bool = False


class DocAgentOut(BaseModel):
    """The hidden agent of a doc site (#118): configured in the site's settings."""

    id: int
    slug: str
    name: str
    provider: str
    model: str
    effort: str | None = None
    enabled: bool = True


class DocReleaseOut(BaseModel):
    """A version of a doc site (#126, services/docs_releases.py)."""

    id: int
    site_id: int
    name: str  # e.g. 1.0; the working one "next" until renamed
    slug: str  # its address: /docs/<site>/<slug>/
    working: bool  # the version written now (one per site)
    seq: int  # the order of cutting (the working one: the next cut's)
    notes: str = ""
    released_on: UTCDateTime | None = None
    deprecated: bool = False
    hidden: bool = False  # not served (the working one: not public)
    is_default: bool = False  # chosen as the visitors' default
    default: bool = False  # what visitors get at /docs/<site>/ now (chosen, else the latest released one)
    url: str
    created_at: UTCDateTime
    updated_at: UTCDateTime


class DocReleaseCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    slug: str | None = Field(default=None, max_length=40, pattern=r"^[a-z0-9][a-z0-9._-]*$")  # default: from the name
    notes: str = Field(default="", max_length=20000)
    released_on: datetime | None = None  # default: now


class DocReleaseUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    slug: str | None = Field(default=None, max_length=40, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    notes: str | None = Field(default=None, max_length=20000)
    released_on: datetime | None = None
    deprecated: bool | None = None
    hidden: bool | None = None
    default: bool | None = None  # true: the visitors' default; false: back to the latest released one


class DocSiteOut(ORM):
    id: int
    project_id: int
    name: str
    slug: str
    description: str
    spec: str
    published: bool
    public: bool = False
    language: str = "en"
    languages: list[str] = []
    translator: str = ""
    translate_provider: str = ""
    translate_model: str = ""
    deepl_key_set: bool = False
    google_key_set: bool = False
    domain: str | None = None
    domain_verified_at: UTCDateTime | None = None
    cloudflare_token_set: bool = False
    assistant_enabled: bool = False
    assistant_provider: str = ""
    assistant_model: str = ""
    assistant_effort: str = ""
    assistant_code: bool = False
    assistant_daily_messages: int = 300
    assistant_daily_cost: float = 0.0
    assistant_max_tokens: int = 1024
    assistant_keep_days: int = 90  # its visitors' questions are kept this long (#225)
    assistant_check: str = ""  # #226: "" off, "model", "jev"
    assistant_check_model: str = ""
    assistant_check_threshold: float = 0.7
    assistant_check_fail_open: bool = False
    assistant_check_key_set: bool = False  # its Jev AI key (DefAPI), write-only
    assistant_check_warning: str = ""  # with Jev, every question goes to a third party: shown beside the choice
    assistant_warning: str = ""  # what reading the code and the board risks: shown beside assistant_code
    theme: DocTheme = Field(default_factory=DocTheme)
    agent: DocAgentOut | None = None  # its doc agent, the only agent that writes it
    versioned: bool = False  # uses versions (#126): off, it always shows the current state and visitors see no versions
    restructure_check: bool = True  # its doc agent proposes larger restructurings now and then (#156)
    check_budget: int = 4000  # tokens of pages its doc agent checks a day, the riskiest first (#190); 0: none
    releases: list[DocReleaseOut] = []  # its versions (#126): the working one first, then the released ones, newest first
    url: str  # its address under this PlainBoard: /docs/<slug>/
    pages: int = 0
    stale_pages: int = 0  # flagged as possibly outdated
    created_at: UTCDateTime
    updated_at: UTCDateTime


class DocPageItem(ORM):
    """A page in the site's tree (without its text)."""

    id: int  # the page in every version of its site (#126)
    site_id: int
    release_id: int | None = None  # the version it was read or changed in; None: the working version
    parent_id: int | None
    position: int
    title: str
    slug: str
    path: str  # under the site: parent-slug/slug (the home page is the first page at the top, also at "")
    depth: int = 0
    children: int = 0  # pages directly below it
    paths: list[str]
    edited_by: str
    edited_at: UTCDateTime
    drift: int
    flagged_at: UTCDateTime | None = None
    flag_reason: str = ""
    updated_at: UTCDateTime
    area_id: int | None = None  # its area and group in the navigation (#159): pages at the top only
    group_id: int | None = None
    human_only: bool = False  # written by people only: the doc agent never changes it (#166)


class DocCrumb(BaseModel):
    id: int
    title: str
    path: str


class DocPageOut(DocPageItem):
    body: str
    versions: int = 0
    ancestors: list[DocCrumb] = []  # from the top down: what to open in the tree
    translations: list[DocTranslationItem] = []


class DocPagesOut(BaseModel):
    items: list[DocPageItem]
    total: int  # children of that parent
    offset: int


class DocPageCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=200000)
    parent_id: int | None = None
    position: int | None = Field(default=None, ge=0)  # None: last
    slug: DocSlug | None = None
    paths: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(default_factory=list, max_length=50)
    reason: str = Field(default="", max_length=300)
    area_id: int | None = None  # its area and group in the navigation (#159): pages at the top only
    group_id: int | None = None


class DocPageUpdate(BaseModel):
    """Only what is given changes. ``parent_id`` with ``move``: another place in the tree (None: the top)."""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    body: str | None = Field(default=None, max_length=200000)
    move: bool = False
    parent_id: int | None = None
    position: int | None = Field(default=None, ge=0)
    slug: DocSlug | None = None
    paths: list[Annotated[str, Field(min_length=1, max_length=300)]] | None = Field(default=None, max_length=50)
    reason: str = Field(default="", max_length=300)
    area_id: int | None = None  # given: its area and group change (None: none); pages at the top only
    group_id: int | None = None
    human_only: bool | None = None  # written by people only (#166): in every version of the page


class DocAreaIn(BaseModel):
    """An area of a doc site's navigation (#159). Changing it: only what is given changes."""

    title: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=200)
    icon: str | None = Field(default=None, max_length=40)
    texts: dict[str, dict[str, str]] | None = None  # lang -> {title, description}
    position: int | None = Field(default=None, ge=0)


class DocGroupIn(BaseModel):
    """A group of a doc site's navigation (#159). Changing it: only what is given changes (area_id None: no area)."""

    title: str | None = Field(default=None, min_length=1, max_length=100)
    area_id: int | None = None
    texts: dict[str, dict[str, str]] | None = None  # lang -> {title}
    position: int | None = Field(default=None, ge=0)


class DocAreaOut(BaseModel):
    id: int  # its key: the same in every version
    title: str
    description: str
    icon: str
    position: int
    texts: dict[str, dict[str, str]] = {}


class DocGroupOut(BaseModel):
    id: int
    area_id: int | None
    title: str
    position: int
    texts: dict[str, dict[str, str]] = {}


class DocOutlineOut(BaseModel):
    areas: list[DocAreaOut]
    groups: list[DocGroupOut]


class DocVersionOut(ORM):
    id: int
    page_id: int
    title: str
    body: str | None = None  # in the list: None
    author: str
    agent_id: int | None
    reason: str
    created_at: UTCDateTime


class DocCloudflareIn(BaseModel):
    token: str | None = Field(default=None, max_length=200)  # stored encrypted for this site; None: the one stored
    target: str | None = Field(default=None, max_length=253)  # None: the host this request came to
    proxied: bool = True


class DocDnsOut(BaseModel):
    zone: str
    record: str
    target: str
    created: bool  # False: an existing record was changed


class DocVerifyOut(BaseModel):
    verified: bool
    detail: str = ""  # not verified: what the domain answered and what that means
    hint: str = ""  # what to do about it
    verified_at: UTCDateTime | None = None


class DocApiKeyLimits(BaseModel):
    """A key's own limits (#194); none: the default one (``defaults``)."""

    rate_limit: int | None = Field(default=None, ge=1, le=10000)  # requests a minute
    meaning_limit: int | None = Field(default=None, ge=0, le=600)  # searches by meaning a minute (0: by words only)
    daily_searches: int | None = Field(default=None, ge=0, le=1000000)  # searches a day


class DocApiKeyCreate(DocApiKeyLimits):
    name: str = Field(min_length=1, max_length=200)  # where it is used
    expires_at: datetime | None = None  # none: until revoked


class DocApiKeyUpdate(DocApiKeyLimits):
    """Only what is given changes; a limit given as null is the default one again."""

    name: str | None = Field(default=None, min_length=1, max_length=200)


class DocApiKeyOut(BaseModel):
    """A doc site's read-only API key (#131): never the key itself, only its last characters."""

    model_config = ConfigDict(from_attributes=True)
    id: int
    site_id: int
    name: str
    hint: str
    created_by: str
    created_at: UTCDateTime
    expires_at: UTCDateTime | None = None
    last_used_at: UTCDateTime | None = None
    rate_limit: int | None = None
    meaning_limit: int | None = None
    daily_searches: int | None = None
    defaults: dict[str, int] = {}  # the limits of a key without its own
    requests_today: int = 0  # UTC day
    searches_today: int = 0


class DocApiKeyCreated(DocApiKeyOut):
    key: str  # shown this once


# --- actions (#213): saved scripts people start with one click


class ActionOption(BaseModel):
    """Set before a run; reaches the script as the environment variable ``key``."""

    key: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$", description="Env var name, e.g. VERSION")
    label: str = Field(default="", max_length=100)
    type: Literal["text", "choice", "switch"] = "text"
    choices: list[str] = Field(default_factory=list, max_length=50, description="choice: the values")
    default: str = Field(default="", max_length=1000, description="switch: true or false")


class ActionOut(ORM):
    id: int
    project_id: int
    agent_id: int | None
    name: str
    description: str
    command: str
    repository: str
    options: list[dict[str, Any]]
    changes: list[dict[str, Any]]
    next_ids: list[int] = Field(default_factory=list)
    created_at: UTCDateTime
    updated_at: UTCDateTime


class ActionRunOut(ORM):
    id: int
    action_id: int
    after_run_id: int | None
    status: str
    exit_code: int | None
    values: dict[str, Any]
    started_by: str
    output: str
    created_at: UTCDateTime
    finished_at: UTCDateTime | None


class ActionRunIn(BaseModel):
    values: dict[str, str | bool] = Field(default_factory=dict)


class ActionsOut(BaseModel):
    actions: list[ActionOut]
    runs: list[ActionRunOut]


class ActionOutput(BaseModel):
    text: str
    running: bool


# --- dashboards (#217): a spec the AI writes, filled by sources without a model

DASHBOARD_BLOCK_TYPES = ("kpi", "line", "area", "bar", "pie", "heatmap", "table", "list", "status", "progress", "markdown", "action", "link", "tickets", "log", "tabs", "section", "group", "row")
DASHBOARD_CHARTS = ("line", "area", "bar", "pie", "heatmap")  # their sources keep a history (and a kpi with options.spark)
DASHBOARD_QUERIES = ("tickets", "ticket_counts", "durations", "landings", "costs", "agents", "action_runs")
DashboardBlockType = Literal["kpi", "line", "area", "bar", "pie", "heatmap", "table", "list", "status", "progress", "markdown", "action", "link", "tickets", "log", "tabs", "section", "group", "row"]
SPEC_ID = r"^[A-Za-z0-9_-]{1,40}$"


class DashboardFilterOption(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(max_length=200)
    label: str = Field(default="", max_length=200)


class DashboardFilter(BaseModel):
    """A filter for the whole page; its value reaches scripts as the environment variable FILTER_<KEY>."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    type: Literal["select", "multiselect", "range", "search", "switch"]
    label: str = Field(default="", max_length=100)
    options: list[DashboardFilterOption] = Field(default_factory=list, max_length=200)
    default: str | bool | list[str] | None = None


class DashboardTab(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=100)
    blocks: list[DashboardBlock] = Field(default_factory=list)


class DashboardBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=SPEC_ID)
    type: DashboardBlockType
    title: str = Field(default="", max_length=200)
    w: int = Field(default=12, ge=1, le=12)
    h: int | None = Field(default=None, ge=1, le=24)
    source: str | None = Field(default=None, pattern=SPEC_ID)
    path: str = Field(default="", max_length=300)
    options: dict[str, Any] = Field(default_factory=dict)
    tabs: list[DashboardTab] | None = None  # type tabs
    blocks: list[DashboardBlock] | None = None  # section, group, row


class DashboardSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["script", "http", "plainboard", "static"]
    interval: int = Field(default=300, ge=60, le=86400, description="Seconds between fetches")
    command: str = Field(default="", max_length=20000, description="script: bash, prints JSON on stdout")
    timeout: int = Field(default=30, ge=1, le=30)
    url: str = Field(default="", max_length=2000)
    headers: dict[str, str] = Field(default_factory=dict, description='http: value or "secret:NAME"')
    jsonpath: str = Field(default="", max_length=300)
    query: Literal["tickets", "ticket_counts", "durations", "landings", "costs", "agents", "action_runs"] | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    data: Any = None  # static

    @model_validator(mode="after")
    def _complete(self) -> DashboardSource:
        if self.kind == "script" and not self.command.strip():
            raise ValueError("a script source needs its command")
        if self.kind == "http" and not self.url.startswith(("http://", "https://")):
            raise ValueError("an http source needs an http(s) url")
        if self.kind == "plainboard" and self.query is None:
            raise ValueError(f"a plainboard source needs its query: {', '.join(DASHBOARD_QUERIES)}")
        return self


MAX_DASHBOARD_BLOCKS = 50
MAX_DASHBOARD_SOURCES = 30


class DashboardSpec(BaseModel):
    """What a dashboard shows: checked as this model's JSON schema before it is saved."""

    model_config = ConfigDict(extra="forbid")
    filters: list[DashboardFilter] = Field(default_factory=list, max_length=20)
    tabs: list[DashboardTab] = Field(default_factory=list, max_length=20)
    sources: dict[str, DashboardSource] = Field(default_factory=dict)
    history: bool = False  # keep chart sources fresh and their history also while nobody looks

    def blocks(self) -> list[DashboardBlock]:
        found: list[DashboardBlock] = []

        def walk(blocks: list[DashboardBlock], depth: int) -> None:
            if depth > 4:
                raise ValueError("blocks are nested deeper than 4 levels")
            for block in blocks:
                found.append(block)
                for tab in block.tabs or []:
                    walk(tab.blocks, depth + 1)
                walk(block.blocks or [], depth + 1)

        for tab in self.tabs:
            walk(tab.blocks, 1)
        return found

    @model_validator(mode="after")
    def _consistent(self) -> DashboardSpec:
        blocks = self.blocks()
        if len(blocks) > MAX_DASHBOARD_BLOCKS:
            raise ValueError(f"at most {MAX_DASHBOARD_BLOCKS} blocks")
        if len(self.sources) > MAX_DASHBOARD_SOURCES:
            raise ValueError(f"at most {MAX_DASHBOARD_SOURCES} sources")
        for sid in self.sources:
            if not re.fullmatch(SPEC_ID, sid):
                raise ValueError(f"source id {sid!r}: letters, digits, _ and - only")
        ids: set[str] = set()
        for block in blocks:
            if block.id in ids:
                raise ValueError(f"block id {block.id} is there twice")
            ids.add(block.id)
            if block.source and block.source not in self.sources:
                raise ValueError(f"block {block.id}: no source {block.source}")
            if block.type == "tabs" and not block.tabs:
                raise ValueError(f"block {block.id}: a tabs block needs its tabs")
            if block.type == "action" and not isinstance(block.options.get("action_id"), int):
                raise ValueError(f"block {block.id}: an action block needs options.action_id")
            if block.type == "link" and not str(block.options.get("url", "")).startswith(("http://", "https://", "/")):
                raise ValueError(f"block {block.id}: a link needs options.url (http, https or a path)")
        keys = [f.key for f in self.filters]
        if len(keys) != len(set(keys)):
            raise ValueError("a filter key is there twice")
        return self


DashboardTab.model_rebuild()
DashboardBlock.model_rebuild()


class DashboardDraft(BaseModel):
    spec: dict[str, Any]
    summary: str = ""
    by: str = ""
    at: str = ""


class DashboardSummary(ORM):
    id: int
    project_id: int
    name: str
    version: int
    created_by: str
    updated_at: UTCDateTime
    has_draft: bool = False


class DashboardOut(DashboardSummary):
    spec: dict[str, Any]
    draft: DashboardDraft | None = None
    share_token: str | None = None


class DashboardCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    spec: dict[str, Any] | None = None


class DashboardUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    spec: dict[str, Any] | None = None


class DashboardVersionOut(ORM):
    version: int
    at: UTCDateTime
    by: str
    summary: str


class DashboardVersionSpec(BaseModel):
    version: int
    spec: dict[str, Any]


class DashboardSourceValue(BaseModel):
    data: Any = None
    at: UTCDateTime | None = None
    error: str | None = None
    error_at: UTCDateTime | None = None
    running: bool = False
    interval: int | None = None


class DashboardValues(BaseModel):
    sources: dict[str, DashboardSourceValue]


class DashboardRefresh(BaseModel):
    filters: dict[str, Any] = Field(default_factory=dict)
    source: str | None = None


class DashboardPointOut(BaseModel):
    at: UTCDateTime
    value: float


class DashboardHistory(BaseModel):
    points: list[DashboardPointOut]


class DashboardShare(BaseModel):
    share_token: str


class PublicDashboard(BaseModel):
    name: str
    spec: dict[str, Any]
    values: DashboardValues


# --- support agents (#253, services/support.py) ---------------------------------------------


class SupportPermissions(BaseModel):
    """What a support agent may look at; all off by default. Only people of the project set them."""

    code: bool = False  # the code, read only
    tickets: bool = False
    search: bool = False  # the project's search (history by meaning)
    notes: bool = False  # project notes and doc pages
    ask_manager: bool = False


class SupportAgentConfig(BaseModel):
    """What the manager may set too (tools/support.py)."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    model: str | None = Field(default=None, max_length=100)  # "": the provider's small model
    effort: str | None = Field(default=None, max_length=20)  # "": the provider's default
    instructions: str | None = Field(default=None, max_length=20000)
    notes: list[Annotated[str, Field(max_length=1000)]] | None = Field(default=None, max_length=50)
    enabled: bool | None = None
    only_relevant: bool | None = None  # answers only fitting questions, ends others as no_reply
    context_tokens: int | None = Field(default=None, ge=5000, le=1_000_000)  # a conversation's session beyond this starts fresh
    idle_minutes: int | None = Field(default=None, ge=1, le=1440)  # ... as after this long without a turn
    batch_seconds: int | None = Field(default=None, ge=0, le=300)  # messages this close together make one turn


class SupportAgentUpdate(SupportAgentConfig):
    """Everything, for people of the project."""

    provider: str | None = Field(default=None, max_length=50)
    permissions: SupportPermissions | None = None
    rate_per_minute: int | None = Field(default=None, ge=1, le=600)
    rate_per_day: int | None = Field(default=None, ge=1, le=100000)
    messages_per_day: int | None = Field(default=None, ge=1, le=1_000_000)
    keep_days: int | None = Field(default=None, ge=1, le=3650)
    webhook_url: str | None = Field(default=None, max_length=500)


class SupportAgentCreate(SupportAgentUpdate):
    name: str = Field(min_length=1, max_length=100)


class SupportAgentOut(ORM):
    id: int
    project_id: int
    name: str
    provider: str
    model: str | None = None
    effort: str | None = None
    instructions: str
    notes: list[str]
    enabled: bool
    only_relevant: bool = False
    permissions: SupportPermissions
    rate_per_minute: int
    rate_per_day: int
    messages_per_day: int = 20000
    context_tokens: int = 40000
    idle_minutes: int = 10
    batch_seconds: int = 5
    keep_days: int = 30
    webhook_url: str
    webhook_secret: str
    key_hint: str | None = None
    key_created_at: UTCDateTime | None = None
    last_used_at: UTCDateTime | None = None
    created_at: UTCDateTime
    updated_at: UTCDateTime
    key: str | None = None  # only right after it was made

    @model_validator(mode="before")
    @classmethod
    def _shown(cls, data: Any) -> Any:
        if isinstance(data, BaseModel) or not hasattr(data, "key_hash"):
            return data
        values = {name: getattr(data, name) for name in cls.model_fields if hasattr(data, name)}
        values["model"] = data.model or None
        values["key_hint"] = data.key_hint if data.key_hash else None
        values["permissions"] = data.permissions or {}
        return values


class SupportKeyOut(BaseModel):
    key: str


class SupportRequestIn(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    conversation: str = Field(default="", max_length=200)  # the platform's conversation: follow-ups go on in the same session
    wait: int = Field(default=0, ge=0, le=60)  # seconds to wait for the answer


class SupportMessageIn(BaseModel):
    """A message of the conversation as the platform has it (#256)."""

    id: str = Field(default="", max_length=100)  # the platform's id: the answer names it in reply_to; a known one is skipped
    author: str = Field(default="", max_length=100)
    at: UTCDateTime | None = None  # when it was written; default now
    text: str = Field(min_length=1, max_length=4000)


class SupportMessagesIn(BaseModel):
    """Messages of one conversation (#256). With ``answer`` they are considered for an answer: messages close together
    and those that come while a turn runs make one turn after it. Without, they are only read along (no turn)."""

    conversation: str = Field(min_length=1, max_length=200)
    messages: list[SupportMessageIn] = Field(min_length=1, max_length=100)
    answer: bool = True
    wait: int = Field(default=0, ge=0, le=60)


class SupportRequestOut(BaseModel):
    id: str
    status: str  # queued | working | asking_manager | answered | no_reply | failed | cancelled
    activity: str = ""
    question: str
    answer: str = ""
    error: str = ""
    conversation: str = ""
    reply_to: str = ""  # the message (its id) the answer refers to: the bot replies to it
    created_at: UTCDateTime
    finished_at: UTCDateTime | None = None


class SupportRequestRow(SupportRequestOut):
    """For people of the project: what it cost and on which model."""

    model: str = ""
    cost_usd: float = 0.0


class SupportMessagesOut(BaseModel):
    stored: int  # new messages (known ids are skipped)
    request: SupportRequestOut | None = None  # the turn that will consider them; none: only read along, or limited
    limited: str = ""  # why no turn was started (its limits); the messages are kept for the next one
    retry_after: int = 0
