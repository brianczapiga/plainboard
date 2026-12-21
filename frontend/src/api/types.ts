// Mirrors app/plainboard/schemas.py

export type TaskStatus = "backlog" | "todo" | "in_progress" | "review" | "done";
export type Priority = "low" | "medium" | "high" | "urgent";
export type Toolset = "full" | "board";

export interface Project {
  id: number;
  name: string;
  slug: string;
  description: string;
  /** What agents write to people in, e.g. "German". Empty: the language each person writes in. */
  language: string;
  /** Languages of the customer texts (codes like "en"); the first is the default. */
  customer_languages: string[];
  workspace_path: string | null;
  has_github_token: boolean;
  auto_wake_manager: boolean;
  /** When nothing in To do can start, the team goes on with the Backlog. */
  continue_with_backlog: boolean;
  fast_checks: boolean;
  semantic_search: boolean;
  /** Paused for good by a person, since then; null: not paused. */
  paused_at: string | null;
  paused_by: string;
  /** Paused by PlainBoard itself: every subscription it may use is nearly used up; null: not. */
  limit_paused_at: string | null;
  /** When it is expected to go on by itself; null: unknown. */
  limit_resumes_at: string | null;
  /** Pause by itself before every subscription is used up; off: never. */
  limit_pause: boolean;
  parallel_agents: number | null;
  /** Most agents the project may have, the manager and doc agents not counted; null: no limit. */
  agent_limit?: number | null;
  /** The subscription the project's agents run on; null: the one with the most room. */
  account_id: number | null;
  /** The only subscriptions it may use, set by an admin; empty: any. */
  account_ids: number[];
  runner_id?: number | null;
  /** The signed-in user's role in the project. */
  role: ProjectRole | null;
  auto_archive_days: number;
  review_days: number;
  /** null: follows the PlainBoard default (settings attachment_retention_days / _min_mb); 0: never. */
  attachment_retention_days: number | null;
  attachment_retention_min_mb: number | null;
  /** Signals nobody handled are deleted this many days after they came last; 0: never. */
  signal_retention_days: number;
  /** What answers quick questions (Ctrl+Enter in the chat); "" : the default, Claude Haiku with effort high. */
  ask_provider: string;
  ask_model: string;
  ask_effort: string;
  /** What sorts the project's ideas into topics; "" : the same as its questions. */
  idea_provider: string;
  idea_model: string;
  idea_effort: string;
  /** What cleans up the project's disk space; "" : the manager's provider, its small model. */
  cleanup_provider: string;
  cleanup_model: string;
  cleanup_effort: string;
  label_colors: Record<string, string>;
  created_at: string;
}

export interface Secret {
  id: number;
  project_id: number | null;
  name: string;
  description: string;
  updated_at: string;
}

/** A key for a project's read-only public API. `key` is only set right after creating it. */
/** A key that is shown once, when it is created (`key`), and by its last characters afterwards. */
/** An MCP client let in through OAuth (GET /api/tokens/connections). */
export interface McpConnection {
  id: string;
  client: string;
  destination: string;
  read_only: boolean;
  created_at: string;
  last_used_at: string | null;
  expires_at: string;
}

export interface PersonalToken {
  id: number;
  label: string;
  hint: string;
  read_only: boolean;
  expires_at: string | null;
  created_at: string;
  last_used_at: string | null;
  token: string | null;
}

export interface ApiKey {
  id: number;
  label: string;
  hint: string;
  created_at: string;
  last_used_at: string | null;
  key: string | null;
  expires_at?: string | null;
}

/** A signal in a project's inbox: a script or service reports to the manager (#227). */
export interface Signal {
  id: number;
  source: string;
  category: string;
  title: string;
  severity: "info" | "warn" | "error";
  dedupe_key: string | null;
  count: number;
  status: "new" | "read";
  created_at: string;
  last_at: string;
  files: number;
}

export interface SignalDetail extends Signal {
  body: string;
  attachments: Attachment[];
}

export interface SignalPage {
  items: Signal[];
  total: number;
  /** The whole inbox per severity. */
  counts: Partial<Record<Signal["severity"], number>>;
  categories: string[];
  sources: string[];
}

export interface PublicApiKey extends ApiKey {
  project_id: number;
}

/** How git reaches a repository: the general GitHub token (or none), its own token, or its own SSH key. */
export type RepoAuth = "default" | "token" | "ssh";

/** What renaming a project or repository changed (POST /projects/{id}/rename, PATCH /repositories/{id}). */
export interface RenameResult {
  changes: { what: "name" | "folder" | "repository" | "url"; old: string; new: string }[];
  /** Folders renamed in place on the runner. */
  moved: number;
  /** Where the old path or address is still named (notes, actions, ...). */
  mentions: string[];
}

export interface Repository {
  id: number;
  project_id: number;
  name: string;
  url: string;
  default_branch: string | null;
  description: string;
  check_command: string;
  quick_check_command: string;
  land_first: boolean;
  /** The branch the base branch is promoted to on request (#129); empty: no promotion step. */
  release_branch: string;
  check_target_seconds?: number;
  checks_verdict?: string;
  /** Branches that are fully merged are removed, once a day. */
  tidy_branches: boolean;
  agent_ids: number[];
  auth: RepoAuth;
  token_user: string;
  has_token: boolean;
  ssh_public_key: string;
  /** The base branch, while its checks fail. */
  red_base?: string | null;
  /** The answer to a change that renamed it: what changed, folders moved, where the old name is still used. */
  renamed?: RenameResult | null;
  created_at: string;
}

/** Everything is paused (all projects), and what still moves on the way to rest. */
export interface PauseStatus {
  paused: boolean;
  by: string;
  since: string | null;
  /** Paused, and nothing moves any more: PlainBoard can be restarted. */
  standing: boolean;
  moving: { what: "turn" | "job" | "check"; project: string; agent: string; detail: string }[];
  /** Servers agents left running: they end if the runner restarts. */
  servers: number;
}

/** A web server an agent has started and left running. */
export interface Preview {
  port: number;
  /** Of the page it starts with; may be empty. */
  title: string;
  /** Listens on 127.0.0.1 only: it opens in the browser window, not at /preview/<port>/. */
  local: boolean;
  /** It has /preview-base/<port>/ as its base path: that is where it opens. */
  base: boolean;
  job_id: number;
  agent_id: number;
  command: string;
  started_at: string;
  /** Who opens it without the login. */
  access: "private" | "password" | "public";
  shared_until: string | null;
}

export interface Agent {
  id: number;
  project_id: number;
  name: string;
  slug: string;
  role: string;
  is_manager: boolean;
  /** The hidden doc agent of this doc site (#118): not in the team, the board or the agent choices. */
  doc_site_id?: number | null;
  description: string;
  instructions: string;
  provider: string;
  model: string;
  effort: string | null;
  toolset: Toolset;
  context_limit_tokens: number;
  keep_recent_messages: number;
  summary_model: string;
  summary_effort: string | null;
  max_turns: number | null;
  enabled: boolean;
  color: string;
  mcp_server_ids: number[];
  all_repos: boolean;
  repository_ids: number[];
  account_id: number | null;
  status: "idle" | "queued" | "running" | "background";
  waits_for?: "summary" | "paused" | "runner" | "update" | null; // queued: why its turn has not started yet
  running_jobs: number;
  job_commands: string[];
  open_todos: number;
  own_notes: number;
  context_tokens: number;
  base_context_tokens: number;
  total_cost_usd: number;
  total_input_tokens: number;
  total_output_tokens: number;
}

export interface Task {
  id: number;
  project_id: number;
  number: number;
  title: string;
  description: string;
  customer_title: string;
  customer_description: string;
  /** Customer texts of the other customer languages; customer_title/description are the default language's. */
  customer_texts: Record<string, { title: string; description: string }>;
  status: TaskStatus;
  position: number;
  priority: Priority;
  labels: string[];
  user_action: string;
  archived_at: string | null;
  created_by_agent_id: number | null;
  created_at: string;
  updated_at: string;
  comment_count: number;
  attachment_count: number;
  active_agent_ids: number[];
  manager_active: boolean;
  open_decisions: number;
  /** Work is finished and only waits to land: its branch waits for a train, is checked, or is repaired. */
  landing: "waiting" | "checking" | "repairing" | "held" | null;
  /** Real work on the ticket (all turns of everyone, without waiting for jobs or queueing): this plus,
   * for each turn working now, the time since its anchor in working_since. */
  work_seconds: number;
  working_since: string[];
  /** The running job its open assignments wait for while no turn works. */
  waiting_job: string | null;
  /** The issue it was made from (#252). */
  issue?: TaskIssue | null;
}

export interface Comment {
  id: number;
  task_id: number;
  author_kind: "user" | "agent" | "system";
  author_agent_id: number | null;
  author_name?: string | null;
  body: string;
  created_at: string;
}

/** A team member's own note: always in that member's prompt. */
export interface OwnNote {
  id: number;
  project_id: number;
  agent_id: number;
  text: string;
  created_by_agent_id: number | null;
  created_at: string;
  updated_at: string;
}

export type TodoState = "open" | "done" | "archived";

export interface Todo {
  id: number;
  project_id: number;
  agent_id: number;
  title: string;
  description: string;
  done_at: string | null;
  created_by_agent_id: number | null;
  created_at: string;
  updated_at: string;
}

export interface TodoPage {
  items: Todo[];
  total: number;
}

export interface Attachment {
  id: number;
  task_id: number | null;
  idea_id?: number | null;
  doc_site_id?: number | null;
  filename: string;
  content_type: string;
  size: number;
  uploaded_by_agent_id: number | null;
  created_at: string;
  purged_at?: string | null;
  purged_after_days?: number | null;
}

export interface RetentionPreview {
  now: { count: number; bytes: number };
  soon: { count: number; bytes: number };
  soon_days: number;
  /** The PlainBoard default's preview: how many projects follow it. */
  projects?: number | null;
}

export interface Assignment {
  id: number;
  project_id: number;
  task_id: number | null;
  agent_id: number;
  created_by_agent_id: number | null;
  title: string;
  instructions: string;
  effort: string | null;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  result: string | null;
  run_id: number | null;
  created_at: string;
  finished_at: string | null;
  scratchpad?: string | null;
}

export interface DecisionOption {
  label: string;
  description: string;
  attachment_ids: number[];
}

export interface Decision {
  id: number;
  task_id: number;
  requested_by_agent_id: number | null;
  question: string;
  details: string;
  options: DecisionOption[];
  attachment_ids: number[];
  status: "open" | "answered" | "withdrawn";
  answer_option: number | null;
  answer_text: string;
  answered_by: "user" | "agent" | null;
  answered_at: string | null;
  created_at: string;
}

export interface TaskDetail extends Task {
  commit_refs?: { repository: string; sha: string; url: string | null }[];
  /** Where the ticket stands, kept by PlainBoard from the reports; "" while it has only a few. */
  state: string;
  state_updated_at: string | null;
  comments: Comment[];
  attachments: Attachment[];
  assignments: Assignment[];
  decisions: Decision[];
}

export interface Message {
  id: number;
  conversation_id: number;
  role: "user" | "assistant" | "system";
  kind: "text" | "tool" | "summary" | "event" | "error" | "files";
  content: string;
  meta: Record<string, any>;
  run_id: number | null;
  created_at: string;
}

export interface Conversation {
  id: number;
  agent_id: number;
  provider_session_id: string | null;
  context_tokens: number;
  session_base_tokens: number;
  context_limit_tokens: number;
  compressions: number;
  has_summary: boolean;
  total_input_tokens: number;
  total_output_tokens: number;
  total_cost_usd: number;
  messages: Message[];
  has_more: boolean;
}

/** One message of a chat run: several wait for the same turn when people write before it starts. */
export interface ChatPart {
  id: number;
  author: string | null;
  text: string;
  attachment_ids: number[];
  at: string;
  /** The sender's own id of it (its outbox's key). */
  key?: string | null;
}

export interface Run {
  id: number;
  project_id: number;
  agent_id: number;
  trigger: "chat" | "ticket" | "assignment" | "ask" | "message" | "schedule" | "wake";
  status: "queued" | "running" | "succeeded" | "failed" | "cancelled";
  stop_requested_at: string | null;
  /** A waiting chat message: when its busy agent read it (before the turn that answers it). */
  read_at: string | null;
  input_text: string;
  /** A chat message: the person who wrote it. */
  author_name: string | null;
  /** A chat run: the messages waiting for it, each shown on its own. Null on older runs. */
  parts: ChatPart[] | null;
  attachment_ids: number[];
  effort: string | null;
  task_id: number | null;
  assignment_id: number | null;
  schedule_id: number | null;
  source_agent_id: number | null;
  parent_run_id: number | null;
  result_text: string | null;
  error: string | null;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  cost_usd: number;
  num_turns: number;
  context_tokens: number;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface Note {
  id: number;
  project_id: number;
  title: string;
  content: string;
  pinned: boolean;
  created_by_agent_id: number | null;
  created_at: string;
  updated_at: string;
}

/** Set before an action runs; reaches its script as the environment variable `key` (#213). */
export interface ActionOption {
  key: string;
  label: string;
  type: "text" | "choice" | "switch";
  choices: string[];
  default: string;
}

export interface ActionChange {
  at: string;
  by: string;
  what: "created" | "command" | "changed";
  /** "command": what it ran until then. */
  before?: string;
  fields?: string[];
}

export interface Action {
  id: number;
  project_id: number;
  agent_id: number | null;
  name: string;
  description: string;
  command: string;
  repository: string;
  options: ActionOption[];
  changes: ActionChange[];
  next_ids: number[];
  created_at: string;
  updated_at: string;
}

export type ActionRunStatus = "running" | "succeeded" | "failed" | "stopped" | "lost";

export interface ActionRun {
  id: number;
  action_id: number;
  after_run_id: number | null;
  status: ActionRunStatus;
  exit_code: number | null;
  values: Record<string, string>;
  started_by: string;
  output: string;
  created_at: string;
  finished_at: string | null;
}

export interface ActionOutputData {
  text: string;
  running: boolean;
}

/** Dashboards (#217): a JSON specification the AI writes; sources fill it without a model. */
export type DashStatus = "ok" | "warn" | "down" | "unknown";
export interface DashFilter {
  key: string;
  type: "select" | "multiselect" | "range" | "search" | "switch";
  label?: string;
  options?: { value: string; label?: string }[];
  default?: unknown;
}
export interface DashTab {
  title: string;
  blocks: DashBlock[];
}
export interface DashBlock {
  id: string;
  type: string;
  title?: string;
  w?: number;
  h?: number;
  source?: string;
  path?: string;
  options?: Record<string, any>;
  tabs?: DashTab[];
  blocks?: DashBlock[];
}
export interface DashSource {
  kind: "script" | "http" | "plainboard" | "static";
  interval?: number;
  command?: string;
  url?: string;
  query?: string;
}
export interface DashSpec {
  filters?: DashFilter[];
  tabs?: DashTab[];
  sources?: Record<string, DashSource>;
}
export interface DashboardSummary {
  id: number;
  name: string;
  version: number;
  updated_at: string;
  created_by: string;
  has_draft: boolean;
}
export interface Dashboard extends DashboardSummary {
  project_id: number;
  spec: DashSpec;
  draft: { spec: DashSpec; summary: string; by: string; at: string } | null;
  share_token: string | null;
}
export interface DashValue {
  data: unknown;
  at: string | null;
  error: string | null;
  error_at: string | null;
  running: boolean;
  interval: number | null;
}
export interface DashValues {
  sources: Record<string, DashValue>;
}
export interface DashVersion {
  version: number;
  at: string;
  by: string;
  summary: string;
}
export interface PublicDashboard {
  name: string;
  spec: DashSpec;
  values: DashValues;
}

export interface ActionsData {
  actions: Action[];
  runs: ActionRun[];
}

export interface Schedule {
  id: number;
  project_id: number;
  agent_id: number;
  name: string;
  prompt: string;
  kind: "once" | "cron";
  run_at: string | null;
  cron: string | null;
  timezone: string;
  enabled: boolean;
  /** A run is left out when nothing happened in the project since the last one. */
  skip_quiet: boolean;
  next_run_at: string | null;
  last_run_at: string | null;
  last_run_id: number | null;
  created_at: string;
}

export interface Skill {
  id: number;
  name: string;
  description: string;
  enabled: boolean;
  all_agents: boolean;
  agent_ids: number[];
  source: "upload" | "git";
  source_url: string;
  source_ref: string;
  source_path: string;
  content_hash: string;
  size: number;
  file_count: number;
  updated_at: string;
}

export interface McpServer {
  id: number;
  project_id: number | null;
  name: string;
  transport: "stdio" | "http" | "sse";
  command: string | null;
  args: string[];
  url: string | null;
  env: Record<string, string>;
  headers: Record<string, string>;
  enabled: boolean;
  all_agents: boolean;
  agent_ids: number[];
}

export interface ModelInfo {
  id: string;
  label: string;
  tier: string;
}

export interface ProviderInfo {
  name: string;
  label: string;
  models: ModelInfo[];
  efforts: string[];
  /** Set for a provider that is an address (a local model server, a model host): its usual address, whether it wants a key, what it is. */
  endpoint?: { url: string; key: boolean; hint: string } | null;
}

export interface Meta {
  /** The providers agents can run on. One that is an endpoint is here once it has an account. */
  providers: ProviderInfo[];
  /** All providers that are an endpoint, set up or not. */
  endpoints: ProviderInfo[];
  runner_ok: boolean;
  runnerless: boolean;
  mcp_oauth_resource?: string;
  statuses: TaskStatus[];
  pinned_note_budget_chars: number;
  /** Semantic search can exist here: PostgreSQL with pgvector. */
  semantic_search: boolean;
  /** The running version ("X.Y.Z" or "edge-<commit>" in `name`) and how many newer ones exist (commits; for a release: releases, the newest in `latest`); null: the build does not know, or the check is off. */
  version: { commit: string; name: string; release: boolean; behind: number | null; latest: string; url: string } | null;
  database: "sqlite" | "postgresql";
  /** The runner image tag that matches this PlainBoard: latest (a release) or edge (:edge, built from source). */
  runner_tag: string;
}

/** GET /database (admins). `move`: whether the bundled PostgreSQL can take the move; null: there is none. */
export interface DatabaseStatus {
  database: "sqlite" | "postgresql";
  auto: boolean;
  move: "ready" | "not_empty" | "unreachable" | "requested" | null;
  failed: string | null;
}

export interface SettingsResponse {
  values: Record<string, any>;
  secrets: string[];
  env_fallbacks: Record<string, boolean>;
}

export interface CheckResult {
  ok: boolean;
  detail: string;
}

export interface ProviderAccount {
  signed_in: boolean;
  detail: string;
  login_url: string | null;
  login_code: string | null;
  login_error: string | null;
  needs_code: boolean;
}

export interface LimitWindow {
  name: string;
  utilization: number;
  resets_at: number | null;
  status: string | null;
  /** The model (family) the window limits, e.g. "Fable"; null: all of the plan's usage. */
  model?: string | null;
}

export interface LimitForecast {
  name: string;
  status: "ok" | "tight" | "over";
  daily: number;
  budget: number;
  projected: number;
  runs_out_at: number | null;
  basis_days: number;
}

export interface AccountLimits {
  account_id: number;
  provider: string;
  label: string;
  available: boolean;
  windows: LimitWindow[];
  forecasts: LimitForecast[];
  updated_at: number | null;
  /** The plan as the provider names it and its size (a multiple of its smallest plan), where it can tell. */
  plan: string | null;
  plan_size: number | null;
}

export interface Limits {
  accounts: AccountLimits[];
}

/** A subscription or API key of a provider. */
export interface Account {
  id: number;
  provider: string;
  label: string;
  auth_mode: string;
  enabled: boolean;
  secret_set: boolean;
  secret_from_env: boolean;
  /** Of a provider that is an endpoint: its address (empty: the usual one) and the models it offers. Of a Codex
   * subscription: the models it may use, as its last read of the limits found them. */
  endpoint_url: string;
  models: string[];
  /** How many tokens its models take at once; 0: not said. */
  context_tokens: number;
  /** The size of its plan as the user gave it; null: as the provider says. */
  plan_size: number | null;
  /** null: the installation's; else a person's own, shared with nobody, some people or everyone. */
  owner_id: number | null;
  owner_name: string;
  share: "private" | "people" | "everyone";
  shared_with: number[];
  /** The viewer may change, test, share and delete it (its owner, an admin). */
  can_manage: boolean;
  /** The projects its owner gave it to themselves (to its managers only). */
  project_ids: number[] | null;
}

/** A person's own subscription in a project's list of what members gave it. Never a secret. */
export interface ProjectAccount {
  id: number;
  provider: string;
  label: string;
  enabled: boolean;
  owner_id: number | null;
  owner_name: string;
  /** The viewer's own: they give it to the project or take it back. */
  mine: boolean;
  given: boolean;
  /** The project's owner switched it off for the project. */
  blocked: boolean;
  /** The project's runs may use it now (also one not given: shared with its owner). */
  used: boolean;
}

export interface StatsDay {
  date: string;
  tickets_created: number;
  tickets_done: number;
  runs: number;
  failed_runs: number;
  tokens: number;
  cost_usd: number;
  branches_landed: number;
  /** Median from handing a branch over to it being on the base branch; null: none landed that day. */
  landing_seconds: number | null;
  check_runs: number;
  check_runs_failed: number;
  assignments_done: number;
  /** Of the finished assignments: repairs for landing (a failed check run, a conflict). */
  repairs: number;
  /** Times PlainBoard itself started with another version that day. */
  updates: number;
}

/** Something PlainBoard's own checks found that slows the team down. */
export interface FlowFinding {
  key: string;
  title: string;
  detail: string;
  action: string;
}

/** What a period brought and cost; given for the period shown and the one right before it. */
export interface StatsPeriod {
  tickets_done: number;
  branches_landed: number;
  landing_seconds: number | null;
  check_runs: number;
  check_runs_failed: number;
  assignments_done: number;
  repairs: number;
  cost_usd: number;
}

export interface StatsAgent {
  agent_id: number;
  runs: number;
  failed_runs: number;
  assignments_done: number;
  busy_seconds: number;
  tokens: number;
  cost_usd: number;
}

export interface Stats {
  days: StatsDay[];
  agents: StatsAgent[];
  open_tickets: number;
  median_cycle_seconds: number | null;
  current: StatsPeriod;
  previous: StatsPeriod;
  versions: { at: string; commit: string }[];
}

export type ProjectRole = "viewer" | "member" | "owner";

export interface User {
  id: number;
  username: string;
  name: string;
  is_admin: boolean;
  may_create_projects: boolean;
  /** What the projects this person owns may use; null: no limit. */
  max_projects: number | null;
  account_ids: number[] | null;
  /** 0: the built-in runner. */
  runner_ids: number[] | null;
  max_parallel: number | null;
  /** The global secrets, the installation's GitHub token and SSH key, the global MCP servers. */
  may_use_shared: boolean;
  enabled: boolean;
  /** 0: no profile picture. */
  avatar_version: number;
  /** Browser notifications for mentions; they are recorded either way. */
  show_mentions: boolean;
  created_at: string;
  /** An identity of the configured OIDC provider is linked. */
  oidc_linked?: boolean;
  /** Admin through the identity provider's groups, not set here. */
  admin_from_oidc?: boolean;
}

/** What everyone signed in may know about a user. */
export interface Person {
  id: number;
  username: string;
  name: string;
  avatar_version: number;
}

/** Someone named the signed-in user with @username. */
export interface Mention {
  id: number;
  project_id: number;
  project_name: string;
  kind: "chat" | "comment" | "decision";
  task_id: number | null;
  task_number: number | null;
  task_title: string;
  /** The chat it is in. */
  agent_id: number | null;
  author: string;
  excerpt: string;
  read_at: string | null;
  created_at: string;
}

export interface Mentions {
  unread: number;
  items: Mention[];
}

export interface Member {
  user_id: number;
  username: string;
  name: string;
  role: ProjectRole;
  /** The person whose limits hold for the project (not the role "owner"). */
  project_owner: boolean;
}

/** What changes for a project if this person owned it (GET /projects/{id}/owner/{user_id}). */
export interface OwnerChange {
  user_id: number;
  name: string;
  /** The project's runner; "": the built-in one. */
  runner: string;
  runner_allowed: boolean;
  lost_accounts: string[];
  /** "the project" and agents whose chosen subscription is then chosen automatically. */
  unpinned: string[];
  loses_shared: boolean;
  max_parallel_before: number | null;
  max_parallel_after: number | null;
}

/** Disk and memory of the installation (GET /usage, admins). Sizes in bytes. */
export interface UsageVolume {
  kinds: string[];
  total: number;
  used: number;
  free: number;
  low: boolean;
}

export interface AgentUsage {
  id: number;
  name: string;
  disk: number | null;
  memory: number;
  processes: number;
  cpu: number;
  cpu_avg: number[];
  cpu_history: number[];
}

export interface ProjectUsage {
  id: number;
  name: string;
  agents: AgentUsage[];
  uploads: number;
  dashboards: number;
  /** Visitors' questions to its doc sites' assistants (#225), in the database. */
  doc_questions: number;
  other_disk: number;
  other_memory: number;
  other_cpu: number;
  other_cpu_avg: number[];
  other_cpu_history: number[];
}

/** What one runner's machine uses, with the projects that run on it. */
export interface MachineUsage {
  runner_ok: boolean;
  measured_at: string | null;
  measuring: boolean;
  volumes: UsageVolume[];
  projects: ProjectUsage[];
  shared: { name: string; bytes: number }[];
  other_disk: number;
  memory_total: number;
  memory_used: number;
  memory_other: number;
  /** CPU in cores: now, averaged over the last 1, 6 and 24 hours (cpu_avg), and per slot of cpu_step seconds from cpu_start (…_history). */
  cpu_cores: number;
  cpu_step: number;
  cpu_start: string | null;
  cpu_load: number[];
  cpu_load_history: number[];
  cpu_other: number;
  cpu_other_avg: number[];
  cpu_other_history: number[];
}

/** An external runner: connected, its numbers are current; away, the last known ones (known_at; null: none). */
export interface RunnerUsage extends MachineUsage {
  id: number;
  name: string;
  connected: boolean;
  last_seen_at: string | null;
  known_at: string | null;
}

/** The built-in runner's machine and the app's, and the external runners'. */
export interface Usage extends MachineUsage {
  data: number | null;
  runners: RunnerUsage[];
  storage: UsageStorage | null;
  cleanups: UsageCleanup[];
  servers_stopped: UsageCleanup | null;
}

/** Tokens and cost of a project in the period: in total, and per day (tokens: input + output) as TokenUsage.days. */
export interface TokenProject {
  id: number;
  name: string;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  cost_usd: number;
  runs: number;
  tokens: number[];
  costs: number[];
}

/** The projects the user sees, most expensive first (only those with runs in the period). */
export interface TokenUsage {
  days: string[];
  projects: TokenProject[];
}

/** A notice to managers that the disk is above its target, or will be soon. */
export interface StorageNotice {
  at: string;
  reason: "over" | "soon" | "emergency";
  percent: number;
  rate: number | null;
  hours_target: number | null;
  hours_full: number | null;
  projects: string[];
}

/** The agents' volume against its target: trend, forecast and the last notices. */
export interface UsageStorage {
  notify_percent: number;
  emergency_percent: number;
  percent: number | null;
  rate: number | null;
  hours_target: number | null;
  hours_95: number | null;
  hours_full: number | null;
  notices: StorageNotice[];
}

/** What a cleanup removed (by the manager, in an emergency by itself, shared caches trimmed above the target, the regular cleanup daily or after an assignment), or which servers it stopped (level "memory"). */
export interface UsageCleanup {
  at: string;
  level: "manager" | "emergency" | "trim" | "routine" | "after" | "memory";
  freed: number;
  free_before: number;
  total: number;
  items: { path: string; what: "build" | "cache" | "folder" | "workdir" | "logs" | "home" | "tmp" | "server"; bytes: number }[];
  kept: string[];
  told: boolean;
  by: string;
  project: string;
}

export interface RunnerInfo {
  id: number;
  name: string;
  connected: boolean;
  version: string;
  version_ok: boolean;
  updating: boolean;
  restart_by?: string | null;
  last_seen_at: string | null;
  created_at: string;
  projects: string[];
  disk_total: number;
  disk_used: number;
  memory_total: number;
  memory_used: number;
}

export interface RunnerCreated {
  runner: RunnerInfo;
  token: string;
  command: string;
  compose: string;
}

/** Work in the project's workspaces on its current runner that is on no remote: it stays behind on a move. */
export interface ProjectUnpushed {
  runner: string;
  checked: boolean;
  detail: string;
  items: { agents: string[]; repo: string; problems: string[] }[];
}

export interface ProjectRunner {
  runner_id: number | null;
  runners: { id: number | null; name: string; connected: boolean }[];
  busy: string;
}

export interface SearchModelState {
  name: string;
  label: string;
  state: "absent" | "downloading" | "loading" | "ready" | "failed";
  /** While downloading: the share done. */
  progress: number | null;
  error: string;
}

export interface SearchModelOption {
  name: string;
  label: string;
  tier: "small" | "balanced" | "large";
  description: string;
  dim: number;
  max_tokens: number;
  licence: string;
  download_mb: number;
  ram_mb: number;
  mmteb: number | null;
  mmteb_retrieval: number | null;
  recommended: boolean;
  /** A full index of what is indexed now, with this model, on this server. */
  estimate_seconds: number | null;
}

export interface SearchStatus {
  available: boolean;
  enabled: boolean;
  /** What search uses. */
  model: SearchModelState;
  /** The model the index is being made anew for; search switches to it when it is complete. */
  next: SearchModelState | null;
  documents: number;
  embedded: number;
  next_embedded: number;
  by_kind: Record<string, SearchKind>;
  /** Chunks embedded per second here, lately. */
  rate: number | null;
  /** Until every chunk has its vector (of the next model, while switching). */
  eta_seconds: number | null;
  /** The indexer's last failures. */
  errors: { at: string; message: string }[];
  models: SearchModelOption[];
}

export interface SearchKind {
  /** Items indexed. */
  items: number;
  /** Items in the source; null: not known (commits). */
  total: number | null;
  chunks: number;
  /** Chunks with a vector of the current model. */
  embedded: number;
}

// --- flow: what works where, is checked and lands (GET /projects/{id}/flow, services/flow.py) ---

export interface FlowRepo {
  id: number;
  name: string;
  base: string;
  /** Branches land before their checks (a development branch). */
  land_first: boolean;
  /** The median of the last check runs that landed; null until there is one. */
  typical_check_seconds: number | null;
  check_target_seconds: number;
  /** The base branch fails its checks. */
  red: boolean;
  /** The release branch it is promoted to on request; empty: none. */
  release: string;
}
export interface FlowJob {
  id: number;
  command: string;
  started_at: string;
}
export interface FlowWork {
  agent_id: number;
  status: "running" | "queued" | "background";
  run_id: number | null;
  trigger: string | null;
  since: string | null;
  task_id: number | null;
  task_number: number | null;
  /** The work order, if the turn is one. */
  title: string;
  /** PlainBoard ordered it: a branch or train failed its checks. */
  repair: boolean;
  branch: string | null;
  jobs: FlowJob[];
}
export interface FlowBranch {
  id: number;
  repository_id: number;
  branch: string;
  title: string;
  agent_id: number | null;
  task_id: number | null;
  task_number: number | null;
  status: "waiting" | "checking" | "repairing" | "merged" | "stuck" | "closed";
  train_id: number | null;
  failures: number;
  since: string;
  merged_at: string | null;
  conflict_files: string[];
  /** It does not land until its author hands it over again ("message") or the manager releases it ("manager"). */
  held: "message" | "manager" | null;
  held_reason: string;
}
export interface FlowTrain {
  id: number;
  repository_id: number;
  status: "checking" | "blocked" | "landed" | "failed" | "aborted";
  /** Its branches landed first; the checks look at the base branch afterwards. */
  direct: boolean;
  /** Branches on it; 0: a look at the base branch. */
  size: number;
  started_at: string;
  finished_at: string | null;
  check_seconds: number;
  failed_checks: string[];
  repaired_group: boolean;
  escalated: boolean;
  branches: string[];
}
export interface FlowLive {
  now: string;
  repositories: FlowRepo[];
  work: FlowWork[];
  branches: FlowBranch[];
  trains: FlowTrain[];
  /** Per repository with a release branch: the promotion on its way, else the last one. */
  promotions: Promotion[];
}
/** A fixed commit of the base branch brought to the release branch (#129). */
export interface Promotion {
  id: number;
  repository_id: number;
  base: string;
  release: string;
  sha: string;
  tag: string;
  status: "checking" | "promoted" | "pull_request" | "failed";
  how: string;
  /** The pull request, when the release branch refused the push. */
  url: string;
  detail: string;
  commits: number;
  tickets: number;
  by: string;
  started_at: string;
  finished_at: string | null;
}
export interface PromotionTicket {
  task_id: number | null;
  task_number: number | null;
  title: string;
  branch: string;
}
export interface PromotionPreview {
  repository_id: number;
  base: string;
  release: string;
  sha: string;
  release_sha: string | null;
  /** Else a merge commit: the release branch has commits of its own. */
  fast_forward: boolean;
  total: number;
  commits: { sha: string; author: string; date: string; message: string }[];
  tickets: PromotionTicket[];
  /** This exact commit passed its checks already: no check run. */
  checked: boolean;
  running: Promotion | null;
}
export interface FlowRepair {
  agent_id: number | null;
  assignment_id: number | null;
  at: string;
}
export interface FlowHistoryItem {
  id: string;
  kind: "train" | "sweep" | "stuck";
  at: string;
  repository_id: number | null;
  train: FlowTrain | null;
  repairs: FlowRepair[];
  detail: string;
}
export interface FlowHistory {
  items: FlowHistoryItem[];
  next_before: string | null;
}
export interface FlowStep {
  key: "handed" | "failed" | "repair" | "checking" | "landed" | "stuck" | "released";
  state: "done" | "now" | "todo";
  at: string | null;
  detail: string;
}
export interface FlowTicketBranch {
  branch: FlowBranch;
  repository: string;
  train: FlowTrain | null;
  steps: FlowStep[];
}

/** A hit of the project's search by meaning (the command palette). */
export interface SearchHit {
  kind: "ticket" | "report" | "decision" | "comment" | "note" | "commit" | "idea" | "doc" | "file";
  ref: string;
  title: string;
  snippet: string;
  at: string;
  changed_at: string;
  ticket_number: number | null;
  task_id: number | null;
  note_id: number | null;
  idea_id: number | null;
  doc_page_id?: number | null;
  /** A file of a ticket or idea (#157): opens with it. */
  attachment_id?: number | null;
  filename?: string | null;
  repo: string | null;
  sha: string | null;
  url: string | null;
}

export interface ProjectSearch {
  /** ok: by meaning and words; preparing: by words until the model is ready; off / unavailable: no hits. */
  state: "ok" | "preparing" | "off" | "unavailable";
  hits: SearchHit[];
}

/** The project's ideas (#91): a planning space, nothing in it starts work. */
export interface IdeaOption {
  label: string;
  description: string;
  /** Set on the options of a conflict question: decided without the AI, nothing is recommended. */
  resolve?: string;
}

export interface Idea {
  id: number;
  project_id: number;
  title: string;
  text: string;
  author: string;
  /** reading: typed, the AI reads it in the background (#161). */
  status: "open" | "reading" | "taken" | "dismissed" | "merged";
  topic_id: number | null;
  /** Placed by a person: the AI leaves its topic alone. */
  topic_manual: boolean;
  task_id: number | null;
  task_number: number | null;
  merged_into_id: number | null;
  hint: string;
  sort_state: "pending" | "sorted" | "failed";
  x: number | null;
  y: number | null;
  votes: number;
  /** Open ideas kept apart from it on purpose although close. */
  similar: number[];
  duplicate_of: number | null;
  /** Open ideas it contradicts, until the person decides. */
  conflicts: number[];
  question: string;
  /** The first is recommended; a free answer is possible too. */
  question_options: IdeaOption[];
  attachments: Attachment[];
  question_status: "" | "open" | "answered" | "withdrawn";
  question_answer: string;
  question_at: string | null;
  closed_at: string | null;
  closed_reason: string;
  /** Handed to the manager to make tickets of, not yet taken or left out (#163). */
  handed_over_at: string | null;
  /** Public via the API while open (#220); customer_texts: the other customer languages. */
  customer_title: string;
  customer_description: string;
  customer_texts: Record<string, { title: string; description: string }>;
  created_at: string;
  updated_at: string;
}

export interface IdeaTopic {
  id: number;
  project_id: number;
  name: string;
  /** 0–9: the design's --chart-1 … --chart-10. */
  color: number;
  hint: string;
  manual: boolean;
  x: number | null;
  y: number | null;
}

export interface IdeaChange {
  id: number;
  project_id: number;
  kind: "new" | "several" | "amend" | "merge" | "split" | "resolve" | "question" | "edit" | "reorder";
  source: "input" | "answer" | "user" | "auto" | "button";
  author: string;
  summary: Record<string, any>;
  created_at: string;
  undone_at: string | null;
  /** The ideas it touched, as they are now (only in the answer to an action). */
  ideas: Idea[];
}

export interface IdeaVersion {
  id: number;
  idea_id: number;
  title: string;
  text: string;
  source: "user" | "ai" | "undo";
  created_at: string;
}

export interface IdeasData {
  topics: IdeaTopic[];
  ideas: Idea[];
  /** The AI is sorting ideas right now. */
  sorting: boolean;
  /** The idea model set can't be used: the project may use no subscription of its provider. */
  model_blocked: { provider: string; provider_label: string; model: string } | null;
}

// --- doc sites (#118) ---------------------------------------------------------------------------

export type DocTranslator = "" | "llm" | "deepl" | "google";

/** What the site's "llm" translations run on right now (#178): provider_from "site" | "agent", model_from "site" | "small". */
export interface DocTranslationModel {
  provider: string;
  model: string;
  provider_from: "site" | "agent";
  model_from: "site" | "small";
  problem: string;
}

export interface DocAgent {
  id: number;
  slug: string;
  name: string;
  provider: string;
  model: string;
  effort: string | null;
  enabled: boolean;
}

export interface DocSite {
  id: number;
  project_id: number;
  name: string;
  slug: string;
  description: string;
  /** The doc rules: what goes in, what not, how it is written. The doc agent's standing instructions. */
  spec: string;
  published: boolean;
  /** Published and public: everyone; published and private: people with a role in the project. */
  public: boolean;
  language: string;
  /** Further languages, translated. */
  languages: string[];
  translator: DocTranslator;
  translate_provider: string;
  translate_model: string;
  deepl_key_set: boolean;
  google_key_set: boolean;
  domain: string | null;
  domain_verified_at: string | null;
  cloudflare_token_set: boolean;
  /** Its AI assistant for visitors (#119). Provider "" = Claude, model "" = its small one, effort "" = default. */
  assistant_enabled: boolean;
  assistant_provider: string;
  assistant_model: string;
  assistant_effort: string;
  /** It may read the project's code and the tickets' public texts: a risk, see assistant_warning. */
  assistant_code: boolean;
  assistant_daily_messages: number;
  /** USD per day; 0: no cap. */
  assistant_daily_cost: number;
  assistant_max_tokens: number;
  /** Days its visitors' questions are kept (#225). */
  assistant_keep_days: number;
  assistant_warning: string;
  /** Its check of visitors' questions before an answer (#226): "" off, "model" (own small model) or "jev" (Jev AI via DefAPI). */
  assistant_check: "" | "model" | "jev";
  assistant_check_model: string;
  assistant_check_threshold: number;
  assistant_check_fail_open: boolean;
  assistant_check_key_set: boolean;
  assistant_check_warning: string;
  agent: DocAgent | null;
  /** Its address under this PlainBoard: /docs/<slug>/ */
  url: string;
  pages: number;
  stale_pages: number;
  /** Its own look (#121): every field at its default is the look every site has. */
  theme: DocTheme;
  /** It uses versions (#126); off: it always shows the current state, visitors see no versions. */
  versioned: boolean;
  /** Its doc agent proposes larger restructurings now and then, the user decides (#156). */
  restructure_check: boolean;
  /** Tokens of page text its doc agent re-checks a day, the riskiest pages first (#190); 0: none. */
  check_budget: number;
  /** Its versions: the working one first, then the released ones, the newest first. */
  releases: DocRelease[];
  created_at: string;
  updated_at: string;
}

/** A version of a doc site (#126). The working one is written now ("next" until renamed). */
export interface DocRelease {
  id: number;
  site_id: number;
  name: string;
  /** Its address: /docs/<site>/<slug>/ */
  slug: string;
  working: boolean;
  seq: number;
  notes: string;
  released_on: string | null;
  deprecated: boolean;
  /** Not served (the working one: not public). */
  hidden: boolean;
  /** Chosen as the visitors' default. */
  is_default: boolean;
  /** What visitors get at /docs/<site>/ now (chosen, else the latest released one). */
  default: boolean;
  url: string;
  created_at: string;
  updated_at: string;
}

export interface DocThemeColors {
  accent: string;
  page: string;
  surface: string;
  text: string;
}

export interface DocTheme {
  logo_light: number | null;
  logo_dark: number | null;
  favicon: number | null;
  show_name: boolean;
  light: DocThemeColors;
  dark: DocThemeColors;
  font_family: string;
  font_url: string;
  radius: number | null;
  links: { label: string; url: string }[];
  css: string;
}

/** A page of a doc site outside its docs tree (imprint, privacy …), linked in its footer. */
/** A doc site's read-only API key (#131): the key itself only once, when made. */
export interface DocApiKey {
  id: number;
  site_id: number;
  name: string;
  /** its last characters */
  hint: string;
  created_by: string;
  created_at: string;
  expires_at: string | null;
  last_used_at: string | null;
  /** its own limits (#194); null: the default in `defaults` */
  rate_limit: number | null;
  meaning_limit: number | null;
  daily_searches: number | null;
  defaults: Record<DocApiLimit, number>;
  /** today (UTC) */
  requests_today: number;
  searches_today: number;
  key?: string;
}

export type DocApiLimit = "rate_limit" | "meaning_limit" | "daily_searches";

export interface DocCustomPage {
  id: number;
  site_id: number;
  position: number;
  title: string;
  slug: string;
  body: string;
  /** Title and text in the site's further languages. */
  texts: Record<string, { title: string; body: string }>;
  /** p/<slug> under the site */
  path: string;
  edited_by: string;
  updated_at: string;
}

export interface DocPageItem {
  id: number;
  site_id: number;
  /** The version it was read in; null: the working one. */
  release_id?: number | null;
  parent_id: number | null;
  position: number;
  title: string;
  slug: string;
  path: string;
  depth: number;
  children: number;
  /** Code paths the page describes: a landed change there may make it outdated. */
  paths: string[];
  edited_by: string;
  edited_at: string;
  drift: number;
  flagged_at: string | null;
  flag_reason: string;
  updated_at: string;
  /** Pages at the top: their area and group in the navigation (#159). */
  area_id?: number | null;
  group_id?: number | null;
  /** Written by people only: the doc agent reads and links it but never changes it (#166). */
  human_only?: boolean;
}

/** An area of a doc site's navigation (#159): its id is the same in every version. */
export interface DocArea {
  id: number;
  title: string;
  description: string;
  /** A lucide icon name ("": the default). */
  icon: string;
  position: number;
  /** Its title and description in the site's further languages. */
  texts: Record<string, { title?: string; description?: string }>;
}

/** A heading over pages at the top, in an area or (none) in every one. */
export interface DocGroup {
  id: number;
  area_id: number | null;
  title: string;
  position: number;
  texts: Record<string, { title?: string }>;
}

export interface DocOutline {
  areas: DocArea[];
  groups: DocGroup[];
}

export type DocTranslationState = "current" | "outdated" | "missing" | "failed";

export interface DocTranslationItem {
  lang: string;
  title: string;
  state: DocTranslationState;
  translated_by: string;
  translated_at: string | null;
  error: string;
}

export interface DocTranslation extends DocTranslationItem {
  body: string;
}

export interface DocPage extends DocPageItem {
  body: string;
  versions: number;
  ancestors: { id: number; title: string; path: string }[];
  translations: DocTranslationItem[];
}

export interface DocPages {
  items: DocPageItem[];
  total: number;
  offset: number;
}

export interface DocVersion {
  id: number;
  page_id: number;
  title: string;
  body: string | null;
  author: string;
  agent_id: number | null;
  reason: string;
  created_at: string;
}

export interface DocDomain {
  domain: string;
  target: string;
  verify_url: string;
  token: string;
  verified_at: string | null;
  cloudflare_token_set: boolean;
}

/** A visitor's question to a doc site's assistant (#225). */
export type DocQuestionStatus = "answered" | "declined" | "blocked" | "error" | "limit" | "cancelled";

export interface DocQuestion {
  id: number;
  at: string;
  status: DocQuestionStatus;
  question: string;
  /** Only when one question is fetched. */
  answer: string;
  lang: string;
  release: string;
  page: string;
  conversation: string;
  seconds: number;
  tokens: number;
  cost_usd: number;
  model: string;
  /** Blocked: why; "check_failed": its check failed (#226). */
  category: string;
  check_error: string;
}

export interface DocAssistantDay {
  date: string;
  questions: number;
  conversations: number;
  visitors: number;
  declined: number;
  blocked: number;
  failed: number;
  cost_usd: number;
}

export interface DocAssistantTopic {
  question: string;
  count: number;
  declined: number;
  failed: number;
  last_at: string;
  examples: string[];
}

export interface DocAssistantStats {
  days: DocAssistantDay[];
  questions: number;
  conversations: number;
  visitors: number;
  cost_usd: number;
  statuses: Record<DocQuestionStatus, number>;
  categories: Record<string, number>;
  median_seconds: number | null;
  daily_messages: number;
  daily_cost: number;
  keep_days: number;
  topics: DocAssistantTopic[];
}

/** Where issues come from (#252): a GitHub repository or an own system that sends them with a key. */
export interface IssueSource {
  id: number;
  kind: "github" | "gitea" | "api";
  name: string;
  /** owner/name of a GitHub or Gitea source; "" for an API source. */
  repo: string;
  /** A Gitea source's installation (one an admin trusts, #283); "" otherwise. */
  base_url: string;
  repository_id: number | null;
  enabled: boolean;
  last_sync_at: string | null;
  /** Why the last fetch failed; "" while it works. */
  last_error: string;
  issue_count: number;
  open_count: number;
  new_count: number;
  /** The last characters of the bot key or webhook secret. */
  hint: string;
  /** Where GitHub sends its webhook; "" for an API source. */
  webhook_url: string;
  /** A GitHub source's own token is set (it is never sent back). */
  token_set: boolean;
  /** The GitHub account of that token, read when it was saved. */
  token_login: string;
  /** A GitHub source that reads its pull requests too (#258). */
  pulls: boolean;
  /** The bot key (API) or webhook secret (GitHub): only in the answer that created it or made a new one. */
  secret?: string;
}

/** The list filter: new = nobody has looked at it yet; linked = has a ticket. */
export type IssueFilter = "attention" | "all" | "new" | "open" | "linked" | "closed";

/** A pull request's state (#258). */
export interface IssuePull {
  head: string;
  base: string;
  draft: boolean;
  merged: boolean;
  /** Its checks: "" while it has none. */
  checks: "" | "success" | "failure" | "pending";
}

export interface Issue {
  attention_since: string | null;
  id: number;
  source_id: number;
  source_name: string;
  source_kind: IssueSource["kind"];
  /** The issue's number or id at its source. */
  number: string | null;
  title: string;
  state: "open" | "closed";
  new: boolean;
  author: string;
  url: string;
  labels: string[];
  assignee: string;
  comment_count: number;
  task_id: number | null;
  task_number: number | null;
  task_status: TaskStatus | null;
  created_at: string;
  updated_at: string;
  /** "pull": a GitHub pull request, with its state in `pull`. */
  kind: "issue" | "pull";
  pull: IssuePull | null;
}

export interface IssuePage {
  items: Issue[];
  total: number;
  counts: Record<Exclude<IssueFilter, "all">, number>;
}

export interface IssueComment {
  id: number;
  author: string;
  body: string;
  created_at: string;
  url: string;
  /** Sent by PlainBoard (a reply); `sent` false while it waits to be delivered. */
  outgoing: boolean;
  sent: boolean | null;
  attachments: Attachment[];
}

export interface IssueDetail extends Issue {
  body: string;
  comments: IssueComment[];
  attachments: Attachment[];
  /** GitHub's issue status PlainBoard last set from the linked ticket; `error`: GitHub refused it. */
  github_status: { status: string; sent: boolean; error: string } | null;
}

export type IssueEvent = "accepted" | "in_progress" | "done";

export interface IssueSettings {
  auto_reply: boolean;
  templates: Record<IssueEvent, string>;
  set_assignee: boolean;
  manager_notifications: "off" | "inbox" | "wake";
  manager_manages: boolean;
  /** Messages on pull requests: one is sent only while it has a text. */
  pull_templates: Record<IssueEvent, string>;
}

/** The issue a ticket was made from. */
export interface TaskIssue {
  id: number;
  title: string;
  number: string | null;
  url: string;
  source_name: string;
  source_kind: IssueSource["kind"];
}

/** What a support agent (#253) may look at or do, each off until given. */
export interface SupportPermissions {
  code: boolean;
  tickets: boolean;
  search: boolean;
  notes: boolean;
  ask_manager: boolean;
}

/** An agent that answers questions from outside (e.g. a Discord bot) over its own key. Not a team member. */
export interface SupportAgent {
  id: number;
  project_id: number;
  name: string;
  provider: string;
  model: string | null;
  effort: string | null;
  instructions: string;
  notes: string[];
  enabled: boolean;
  /** Answers only fitting questions; leaves others unanswered (status no_reply). */
  only_relevant: boolean;
  permissions: SupportPermissions;
  /** Turns (answers) a minute and a day; messages read along count only against messages_per_day. */
  rate_per_minute: number;
  rate_per_day: number;
  messages_per_day: number;
  /** A conversation's session past this context, or after idle_minutes without a turn, starts fresh with a recap. */
  context_tokens: number;
  idle_minutes: number;
  /** Messages of a conversation this close together make one turn. */
  batch_seconds: number;
  /** Its messages and requests are deleted after this. */
  keep_days: number;
  webhook_url: string;
  webhook_secret: string;
  /** The key's last 4 characters; null: no key. */
  key_hint: string | null;
  key_created_at: string | null;
  last_used_at: string | null;
  created_at: string;
  updated_at: string;
}

export type SupportRequestStatus = "queued" | "working" | "asking_manager" | "answered" | "no_reply" | "failed" | "cancelled";

/** One question to a support agent and its answer. */
export interface SupportRequest {
  id: string;
  status: SupportRequestStatus;
  activity: string;
  question: string;
  answer: string;
  error: string;
  conversation: string;
  /** The message (its id on the platform) the answer refers to. */
  reply_to: string;
  created_at: string;
  finished_at: string | null;
  model?: string;
  cost_usd?: number;
}
