import clsx from "clsx";
import {
  AlertTriangle,
  AppWindow,
  ArrowUpCircle,
  BarChart3,
  BookOpen,
  CalendarClock,
  CircleDot,
  FolderKanban,
  GitMerge,
  Headset,
  Inbox,
  LayoutDashboard,
  Lightbulb,
  MessageSquare,
  NotebookPen,
  Palette,
  Search,
  Settings,
  SlidersHorizontal,
  Users,
  Zap,
} from "lucide-react";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from "react";
import { useTranslation } from "react-i18next";
import { agentControls } from "../../lib/agentControls";
import { useProjectEvents } from "../../api/events";
import {
  useAccounts,
  useAgents,
  useDashboards,
  useIssueCount,
  useMe,
  useMeta,
  useProjects,
  useSignalCounts,
} from "../../api/queries";
import type { Agent, Project } from "../../api/types";
import { Button, EmptyState, IconButton, Spinner } from "../../components/ui";
import { useIsDesktop, useMediaQuery, useStored } from "../../lib/hooks";
import { updateHow } from "../../lib/version";
import { Logo } from "../auth/Login";
import { Board } from "../board/Board";
import type { BrowserRequest } from "../browser/BrowserView";
import { PreviewsSide, useActivePreviews } from "../browser/Previews";
import { ForYou } from "../board/ForYou";
import {
  MentionNotifications,
  takePendingMention,
} from "../../components/Mentions";
import { TaskModal } from "../board/TaskModal";
import { ChatPanel } from "../chat/ChatPanel";
import { ChatView } from "../chat/ChatView";
import { FlowSide } from "../flow/Integrations";
import { LookDialog } from "./LookDialog";
import { ProjectSwitcher } from "../projects/ProjectSwitcher";
import { ProjectPauseBanner } from "../projects/ProjectPause";
import { PauseBanner } from "../settings/PauseEditor";
import { RunningNow } from "./RunningNow";
import { CommandPalette, NavButton, PaletteButton, ProjectMenu, type NavEntry } from "./Palette";
import { ShellContext, type ShellApi } from "./shell-context";
import { seedChat } from "../../lib/drafts";

// Rarely used views and dialogs load on first use (own chunks), keeping the first load small.
const BrowserView = lazy(() => import("../browser/BrowserView").then((m) => ({ default: m.BrowserView })));
const NotesView = lazy(() => import("../notes/NotesView").then((m) => ({ default: m.NotesView })));
const SignalsView = lazy(() => import("../signals/SignalsView").then((m) => ({ default: m.SignalsView })));
const ProjectWizard = lazy(() => import("../onboarding/ProjectWizard").then((m) => ({ default: m.ProjectWizard })));
const ProjectSettings = lazy(() => import("../projects/ProjectSettings").then((m) => ({ default: m.ProjectSettings })));
const ActionsView = lazy(() => import("../actions/ActionsView").then((m) => ({ default: m.ActionsView })));
const SchedulesView = lazy(() => import("../schedules/SchedulesView").then((m) => ({ default: m.SchedulesView })));
const SettingsDialog = lazy(() => import("../settings/SettingsDialog").then((m) => ({ default: m.SettingsDialog })));
const FlowView = lazy(() => import("../flow/FlowView").then((m) => ({ default: m.FlowView })));
const DashboardsView = lazy(() => import("../dashboards/DashboardsView").then((m) => ({ default: m.DashboardsView })));
const StatsView = lazy(() => import("../stats/StatsView").then((m) => ({ default: m.StatsView })));
const IdeasView = lazy(() => import("../ideas/IdeasView").then((m) => ({ default: m.IdeasView })));
const DocsView = lazy(() => import("../docs/DocsView").then((m) => ({ default: m.DocsView })));
const SupportView = lazy(() => import("../support/SupportView").then((m) => ({ default: m.SupportView })));
const IssuesView = lazy(() => import("../issues/IssuesView").then((m) => ({ default: m.IssuesView })));
const TeamView = lazy(() => import("../team/TeamView").then((m) => ({ default: m.TeamView })));

export type View =
  | "board"
  | "ideas"
  | "issues"
  | "chat"
  | "team"
  | "support"
  | "notes"
  | "signals"
  | "docs"
  | "schedules"
  | "actions"
  | "browser"
  | "stats"
  | "dashboards"
  | "flow"
  | "project";

const VIEWS: { id: View; icon: (cls: string) => ReactNode }[] = [
  { id: "board", icon: (c) => <FolderKanban className={c} /> },
  { id: "chat", icon: (c) => <MessageSquare className={c} /> },
  { id: "ideas", icon: (c) => <Lightbulb className={c} /> },
  { id: "issues", icon: (c) => <CircleDot className={c} /> },
  { id: "flow", icon: (c) => <GitMerge className={c} /> },
  { id: "dashboards", icon: (c) => <LayoutDashboard className={c} /> },
  { id: "team", icon: (c) => <Users className={c} /> },
  // Agents that answer questions from outside (#253): their own place, apart from the team.
  { id: "support", icon: (c) => <Headset className={c} /> },
  { id: "notes", icon: (c) => <NotebookPen className={c} /> },
  { id: "signals", icon: (c) => <Inbox className={c} /> },
  { id: "docs", icon: (c) => <BookOpen className={c} /> },
  { id: "schedules", icon: (c) => <CalendarClock className={c} /> },
  { id: "actions", icon: (c) => <Zap className={c} /> },
  { id: "browser", icon: (c) => <AppWindow className={c} /> },
  { id: "stats", icon: (c) => <BarChart3 className={c} /> },
  // The project's own settings, with its tools (MCP servers): for its owners; a member sees its own part.
  { id: "project", icon: (c) => <SlidersHorizontal className={c} /> },
];
/** The main navigation: daily work, in the sidebar and as the phone's tabs. */
const MAIN: View[] = ["board", "chat", "ideas", "issues", "flow", "dashboards", "team"];
/** On phones the tabs have room for four views and the search: the team moves to the "…" menu. */
const PHONE_MAIN: View[] = ["board", "chat", "ideas", "flow"];
/** The rest, support included: in the "…" menu at the project name and in the palette (Ctrl+K). */
const RARE: View[] = ["support", "notes", "signals", "docs", "schedules", "actions", "browser", "stats", "project"];

export function Shell() {
  const { t } = useTranslation();
  const projects = useProjects();
  const [projectId, setProjectId] = useStored<number | null>(
    "plainboard.project",
    null,
  );
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsSection, setSettingsSection] = useState<string>();
  const [settingsSeen, setSettingsSeen] = useState(false);
  if (settingsOpen && !settingsSeen) setSettingsSeen(true);
  /** The PlainBoard settings, at the section that was open last or at a named one. */
  const openSettings = (section?: string) => {
    setSettingsSection(section);
    setSettingsOpen(true);
  };
  const [newProject, setNewProject] = useState(false);
  const me = useMe();
  const mayCreate = !!me && (me.is_admin || me.may_create_projects);

  const project =
    projects.data?.find((p) => p.id === projectId) ?? projects.data?.[0];
  useEffect(() => {
    if (project && project.id !== projectId) setProjectId(project.id);
  }, [project, projectId, setProjectId]);
  // Nothing to look at yet: whoever may create a project is taken to creating the first one.
  const [offered, setOffered] = useState(false);
  useEffect(() => {
    if (!offered && mayCreate && projects.data?.length === 0) {
      setOffered(true);
      setNewProject(true);
    }
  }, [offered, mayCreate, projects.data]);

  if (projects.isLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <Spinner className="size-6" />
      </div>
    );
  }

  return (
    <>
      {project ? (
        <ProjectWorkspace
          key={project.id}
          projects={projects.data ?? []}
          project={project}
          onSelectProject={setProjectId}
          onNewProject={mayCreate ? () => setNewProject(true) : undefined}
          onProjectDeleted={() => setProjectId(null)}
          onSettings={() => openSettings()}
          onPause={() => openSettings("pause")}
          openSettings={openSettings}
        />
      ) : (
        <div className="flex h-full flex-col pt-[env(safe-area-inset-top)]">
          <header className="flex h-12 shrink-0 items-center gap-2 px-4">
            <Brand />
            <div className="flex-1" />
            <LookButton />
            <IconButton
              label={t("nav.settings")}
              onClick={() => openSettings()}
            >
              <Settings className="size-4" />
            </IconButton>
          </header>
          <PauseBanner onDetails={() => openSettings("pause")} />
          <EmptyState
            icon={<FolderKanban className="size-10" />}
            title={t("projects.none")}
          >
            <p className="mb-4">
              {t(mayCreate ? "projects.noneHint" : "projects.noneSharedHint")}
            </p>
            {mayCreate && (
              <Button variant="primary" onClick={() => setNewProject(true)}>
                {t("projects.create")}
              </Button>
            )}
          </EmptyState>
        </div>
      )}
      {settingsSeen && (
        <Suspense fallback={null}>
          <SettingsDialog
            open={settingsOpen}
            onClose={() => setSettingsOpen(false)}
            section={settingsSection}
          />
        </Suspense>
      )}
      {newProject && (
        <Suspense fallback={null}>
          <ProjectWizard
            onClose={() => setNewProject(false)}
            onCreated={(p) => setProjectId(p.id)}
          />
        </Suspense>
      )}
    </>
  );
}

function Brand({ wide = true }: { wide?: boolean }) {
  return (
    <div className="flex items-center gap-2 font-extrabold">
      <Logo />
      {wide && <span>PlainBoard</span>}
    </div>
  );
}

/** Opens the choice of design and of light or dark. */
function LookButton({ className }: { className?: string }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <>
      <IconButton
        label={t("nav.theme")}
        className={className}
        onClick={() => setOpen(true)}
      >
        <Palette className="size-4" />
      </IconButton>
      <LookDialog open={open} onClose={() => setOpen(false)} />
    </>
  );
}

/** A problem only the user can fix: with its text in the sidebar, as an icon elsewhere. */
function StatusHints({
  onOpenSettings,
  wide,
}: {
  onOpenSettings: () => void;
  wide: boolean;
}) {
  const { t } = useTranslation();
  const meta = useMeta();
  const accounts = useAccounts();
  const admin = !!useMe()?.is_admin;
  if (!meta.data || meta.data.runnerless) return null;
  const runnerDown = !meta.data.runner_ok;
  const noCredentials =
    !runnerDown && accounts.data && !accounts.data.some((a) => a.enabled);
  if (!runnerDown && !noCredentials) return null;
  const text = t(runnerDown ? "status.runnerDown" : "status.noCredentials");
  const body = (
    <>
      <AlertTriangle className="size-4 shrink-0" />
      {wide && <span className="min-w-0">{text}</span>}
    </>
  );
  const cls = clsx(
    "flex shrink-0 items-center gap-2 rounded-sm text-left text-you-fg",
    wide
      ? "mx-2 mb-2 bg-you-bg px-2 py-1.5"
      : "mx-auto mb-1 size-8 justify-center",
  );
  return noCredentials && admin ? (
    <button
      type="button"
      onClick={onOpenSettings}
      className={clsx(cls, "hover:underline")}
      title={text}
    >
      {body}
    </button>
  ) : (
    <div role="status" className={cls} title={text}>
      {body}
    </div>
  );
}

/** A newer PlainBoard exists. Nothing waits for the user here, so it is quiet: a line at the foot of the sidebar. */
function UpdateNotice({ wide }: { wide: boolean }) {
  const { t } = useTranslation();
  const version = useMeta().data?.version;
  if (!version?.behind) return null;
  const how = updateHow(t, version);
  const cls = clsx(
    "flex shrink-0 items-center gap-2.5 rounded-sm text-fg-2 hover:bg-sunk hover:text-fg",
    wide ? "mx-2 h-8 px-2" : "mx-auto size-8 justify-center",
  );
  const body = (
    <>
      <ArrowUpCircle className="size-4 shrink-0" />
      {wide && <span className="label-line">{t("update.available")}</span>}
    </>
  );
  return version.url ? (
    <a
      href={version.url}
      target="_blank"
      rel="noreferrer"
      className={cls}
      title={how}
      aria-label={how}
    >
      {body}
    </a>
  ) : (
    <div role="status" className={cls} title={how} aria-label={how}>
      {body}
    </div>
  );
}

const MIN_PANEL = 340;
const NO_AGENTS: Agent[] = [];

function ProjectWorkspace({
  projects,
  project,
  onSelectProject,
  onNewProject,
  onProjectDeleted,
  onSettings,
  onPause,
  openSettings,
}: {
  projects: Project[];
  project: Project;
  onSelectProject: (id: number) => void;
  onNewProject?: () => void;
  onProjectDeleted: () => void;
  onSettings: () => void;
  /** Opens the settings where everything is paused and resumed. */
  onPause: () => void;
  openSettings: (section?: string) => void;
}) {
  const [tier, setTier] = useState(0);
  const { t } = useTranslation();
  const isDesktop = useIsDesktop();
  const xl = useMediaQuery("(min-width: 1280px)");
  const roomy = useMediaQuery("(min-width: 1440px)");
  const [storedView, setView] = useStored<View>("plainboard.view", "board");
  const owner = project.role === "owner";
  const settings = owner || project.role === "member"; // a member's part: giving the project an own subscription
  const agents = useAgents(project.id);
  const runnerless = useMeta().data?.runnerless;
  // A doc site's own agent is configured separately from the project team.
  const visibleAgents = useMemo(() => agents.data?.filter((a) => !a.doc_site_id) ?? NO_AGENTS, [agents.data]);
  const { chatAvailable: agentChatAvailable, showRunningNow } = agentControls(runnerless, visibleAgents);
  const views = VIEWS.filter((v) => ((v.id !== "project" && v.id !== "support") || settings) && (v.id !== "chat" || agentChatAvailable));
  const view = views.some((v) => v.id === storedView) ? storedView : "board";
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [lookOpen, setLookOpen] = useState(false);
  const [noteRequest, setNoteRequest] = useState<{ id?: number; n: number }>({ n: 0 });
  const [ideaRequest, setIdeaRequest] = useState<{ id: number; n: number }>();
  const [issueRequest, setIssueRequest] = useState<{ id: number; n: number }>();
  const [docRequest, setDocRequest] = useState<{ pageId: number; n: number }>();
  const [panelOpen, setPanelOpen] = useStored<boolean>(
    "plainboard.chatOpen",
    true,
  );
  const [chatAgentId, setChatAgentId] = useStored<number | null>(
    `plainboard.chatAgent.${project.id}`,
    null,
  );
  const [panelWidth, setPanelWidth] = useStored<number>(
    "plainboard.panelWidth",
    380,
  );
  const [openTaskId, setOpenTaskId] = useState<number | null>(null);
  const [browserRequest, setBrowserRequest] = useState<BrowserRequest>({
    url: "",
    n: 0,
  });
  useProjectEvents(project.id);

  const manager = agents.data?.find((a) => a.is_manager);
  const chatAgent = agents.data?.find((a) => a.id === chatAgentId) ?? manager;
  const activeChatId = chatAgent?.id ?? null;
  const panelAvailable = agentChatAvailable && isDesktop && view !== "chat" && activeChatId !== null;

  const agentById = useCallback(
    (id: number | null | undefined) => agents.data?.find((a) => a.id === id),
    [agents.data],
  );
  const previews = useActivePreviews(project.id, agents.data ?? NO_AGENTS);
  // Signals waiting in the inbox: a small number at its menu entry, nothing while it is empty.
  const signalCounts = useSignalCounts(project.id);
  const signalCount = Object.values(signalCounts.data ?? {}).reduce((sum, n) => sum + (n ?? 0), 0);
  // Opening an issue leaves it in the shared triage queue.
  const issueCount = useIssueCount(project.id).data;
  const pendingIssues = issueCount?.attention ?? 0;
  const api: ShellApi = useMemo(
    () => ({
      project,
      canWrite: project.role !== "viewer",
      isOwner: project.role === "owner",
      agents: visibleAgents,
      agentById,
      previews,
      openChat: (id, text) => {
        if (!agentChatAvailable) return;
        if (text) seedChat(id, text);
        setChatAgentId(id);
        if (isDesktop && view !== "chat") setPanelOpen(true);
        else setView("chat");
      },
      chat: agentChatAvailable,
      panel: {
        available: panelAvailable,
        open: panelOpen,
        toggle: () => setPanelOpen(!panelOpen),
      },
      openTask: setOpenTaskId,
      openIdea: (id) => {
        setIdeaRequest((last) => ({ id, n: (last?.n ?? 0) + 1 }));
        setView("ideas");
      },
      openIssue: (id) => {
        setIssueRequest((last) => ({ id, n: (last?.n ?? 0) + 1 }));
        setView("issues");
      },
      openSettings,
      openProjectSettings: (section) => {
        if (section) localStorage.setItem("plainboard.projectSection", JSON.stringify(section));
        setView("project");
      },
      openBrowser: (address) => {
        setBrowserRequest((last) => ({ url: address, n: last.n + 1 }));
        setView("browser");
      },
    }),
    [
      project,
      visibleAgents,
      agentById,
      previews,
      openSettings,
      setChatAgentId,
      isDesktop,
      view,
      agentChatAvailable,
      panelAvailable,
      panelOpen,
      setPanelOpen,
      setView,
    ],
  );
  // A mention of this project chosen in another one: open where it was written.
  useEffect(() => {
    const m = takePendingMention(project.id);
    if (!m) return;
    if (m.kind !== "chat" && m.task_id !== null) api.openTask(m.task_id);
    else if (m.agent_id !== null) api.openChat(m.agent_id);
    else if (m.task_id !== null) api.openTask(m.task_id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  /** A view that has something running behind it: the browser while previews run. Its label stays short; the
   * sidebar lists the previews, the rail marks its icon and the phone the "…". */
  const marked = (id: View) => id === "browser" && previews.length > 0;
  const entry = (id: View): NavEntry => ({
    id,
    label: t(`nav.${id}`),
    icon: VIEWS.find((v) => v.id === id)!.icon,
    marked: marked(id),
    count: id === "signals" ? signalCount : id === "issues" ? pendingIssues : undefined,
  });
  const reachable = views.map((v) => v.id);
  // Dashboards join the main navigation once the project has one, issues once it has any; until then they wait in the "…" menu.
  const dashboards = useDashboards(project.id);
  const main = MAIN.filter(
    (id) =>
      reachable.includes(id) &&
      (id !== "dashboards" || (dashboards.data?.length ?? 0) > 0) &&
      (id !== "issues" || (issueCount?.total ?? 0) > 0),
  );
  // The inbox has its icon at the foot of the desktop sidebar, next to the settings; on phones it stays in the "…".
  const rare = [...MAIN.filter((id) => !(isDesktop ? main : PHONE_MAIN).includes(id)), ...RARE].filter(
    (id) => reachable.includes(id) && !(isDesktop && id === "signals"),
  );
  // The browser joins the main navigation while a preview runs, the open rare view while it is open.
  const mainIds = [...main, ...rare.filter((id) => (id === "browser" && marked(id)) || id === view)];
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((o) => !o);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  const areas = [
    ...reachable.map((id) => ({ ...entry(id), run: () => setView(id) })),
    { id: "settings", label: t("nav.settings"), icon: (c: string) => <Settings className={c} />, run: onSettings },
    { id: "theme", label: t("nav.theme"), icon: (c: string) => <Palette className={c} />, run: () => setLookOpen(true) },
  ];
  const projectMenu = (align: "left" | "right") => (
    <ProjectMenu
      align={align}
      entries={rare.map(entry)}
      marked={!isDesktop && rare.some(marked)}
      onSelect={(id) => setView(id as View)}
      onSettings={isDesktop ? undefined : onSettings}
      onLook={isDesktop ? undefined : () => setLookOpen(true)}
    />
  );

  const startResize = (e: ReactPointerEvent) => {
    e.preventDefault();
    const onMove = (ev: PointerEvent) =>
      setPanelWidth(
        Math.min(
          Math.max(MIN_PANEL, window.innerWidth - ev.clientX),
          Math.round(window.innerWidth * 0.75),
        ),
      );
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      document.body.style.cursor = "";
    };
    document.body.style.cursor = "col-resize";
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  };

  const showPanel = panelAvailable && panelOpen;
  const width = Math.min(
    Math.max(MIN_PANEL, panelWidth),
    Math.round(window.innerWidth * 0.75),
  );
  // The labelled sidebar needs room next to board and chat; otherwise it is an icon rail.
  const wide = xl && (!showPanel || roomy);
  const switcher = (variant: "side" | "rail" | "bar") => (
    <ProjectSwitcher
      variant={variant}
      projects={projects}
      current={project}
      onSelect={onSelectProject}
      onNew={onNewProject}
      onEdit={settings ? () => setView("project") : undefined}
    />
  );

  return (
    <ShellContext.Provider value={api}>
      <MentionNotifications
        projectId={project.id}
        onSelectProject={onSelectProject}
        openTask={api.openTask}
        openChat={api.openChat}
      />
      <div className="flex h-full">
        {isDesktop && (
          <aside
            data-part="side"
            className={clsx(
              "flex shrink-0 flex-col border-r border-line",
              wide ? "w-46" : "w-[50px]",
            )}
          >
            <div
              className={clsx(
                "flex h-12 shrink-0 items-center",
                wide ? "px-3.5" : "justify-center",
              )}
            >
              <Brand wide={wide} />
            </div>
            <div className={clsx("flex shrink-0 gap-1 px-2 pb-2.5", wide ? "items-center" : "flex-col items-center")}>
              <div className={clsx(wide && "min-w-0 flex-1")}>{switcher(wide ? "side" : "rail")}</div>
              {projectMenu("left")}
            </div>
            <div className="shrink-0 px-2 pb-2.5">
              <PaletteButton wide={wide} onClick={() => setPaletteOpen(true)} />
            </div>
            <div className="shrink-0 px-2 pb-2.5 empty:hidden">
              <ForYou variant={wide ? "side" : "rail"} />
            </div>
            <StatusHints onOpenSettings={onSettings} wide={wide} />
            <nav
              aria-label={t("nav.views")}
              className="flex shrink-0 flex-col gap-px px-2"
            >
              {mainIds.map((id) => (
                <NavButton key={id} entry={entry(id)} active={view === id} wide={wide} onClick={() => setView(id)} />
              ))}
            </nav>
            {wide ? (
              <div data-part="side-stack" className="mt-5 flex min-h-0 flex-1 flex-col gap-5 overflow-hidden">
                <PreviewsSide />
                {/* Landing and Running now sit at the bottom, apart from the nav above. */}
                <div data-stack-end className="mt-auto flex shrink-0 flex-col gap-5">
                  <FlowSide variant="table" compact={tier >= 1} bare={tier >= 2} gone={tier >= 4} onOpen={() => setView("flow")} />
                  {showRunningNow && <RunningNow variant="table" onTight={setTier} />}
                </div>
              </div>
            ) : (
              <div className="flex-1" />
            )}
            <UpdateNotice wide={wide} />
            <div
              className={clsx(
                "flex shrink-0 gap-0.5 p-2",
                wide ? "items-center justify-end" : "flex-col items-center",
              )}
            >
              <LookButton />
              <IconButton
                label={signalCount ? `${t("nav.signals")} (${signalCount})` : t("nav.signals")}
                aria-current={view === "signals" ? "page" : undefined}
                className={clsx("relative", view === "signals" && "bg-sunk text-fg")}
                onClick={() => setView("signals")}
              >
                <Inbox className="size-4" />
                {signalCount > 0 && (
                  <span className="pointer-events-none absolute -top-0.5 -right-0.5 min-w-3.5 rounded-full bg-fg-2 px-1 text-center text-[10px] leading-3.5 font-semibold text-bg tabular-nums">
                    {signalCount > 99 ? "99+" : signalCount}
                  </span>
                )}
              </IconButton>
              <IconButton label={t("nav.settings")} onClick={onSettings}>
                <Settings className="size-4" />
              </IconButton>
            </div>
          </aside>
        )}

        <div className="flex min-w-0 flex-1 flex-col">
          {!isDesktop && (
            <header
              data-part="topbar"
              className="shrink-0 px-2 pt-[env(safe-area-inset-top)]"
            >
              <div className="flex h-13 items-center gap-2">
                {switcher("bar")}
                {projectMenu("left")}
                <div className="flex-1" />
                <StatusHints onOpenSettings={onSettings} wide={false} />
                <UpdateNotice wide={false} />
                <ForYou />
              </div>
            </header>
          )}
          <PauseBanner onDetails={onPause} />
          <ProjectPauseBanner
            project={project}
            isOwner={project.role === "owner"}
          />
          {!isDesktop && view === "board" && showRunningNow && <RunningNow variant="strip" />}
          {!isDesktop && view === "board" && <FlowSide variant="strip" onOpen={() => setView("flow")} />}
          {project.role === "viewer" && (
            <p
              role="status"
              className="shrink-0 border-b border-line px-4 py-1.5 text-fg-2"
            >
              {t("members.readOnly")}
            </p>
          )}

          <div className="flex min-h-0 flex-1">
            <main data-part="main" className="min-w-0 flex-1 overflow-hidden">
              {view === "board" && <Board />}
              {view === "chat" && activeChatId !== null && (
                <ChatView
                  agentId={activeChatId}
                  onSelectAgent={setChatAgentId}
                />
              )}
              <Suspense
                fallback={
                  <div className="flex h-full items-center justify-center">
                    <Spinner className="size-6" />
                  </div>
                }
              >
                {view === "team" && <TeamView />}
                {view === "support" && <SupportView />}
                {view === "ideas" && <IdeasView focus={ideaRequest} />}
                {view === "issues" && <IssuesView focus={issueRequest} />}
                {view === "notes" && <NotesView key={noteRequest.n} initial={noteRequest.id} />}
                {view === "signals" && <SignalsView />}
                {view === "docs" && <DocsView focus={docRequest} />}
                {view === "schedules" && <SchedulesView />}
                {view === "actions" && <ActionsView />}
                {view === "browser" && <BrowserView request={browserRequest} />}
                {view === "stats" && <StatsView />}
                {view === "dashboards" && <DashboardsView />}
                {view === "flow" && <FlowView />}
                {view === "project" && (
                  <ProjectSettings
                    onOpenTeam={() => setView("team")}
                    onDeleted={onProjectDeleted}
                  />
                )}
              </Suspense>
            </main>
            {showPanel && (
              <>
                <div
                  role="separator"
                  aria-orientation="vertical"
                  onPointerDown={startResize}
                  className="group relative w-px shrink-0 cursor-col-resize bg-line"
                >
                  <span className="absolute inset-y-0 -left-1.5 z-10 w-3 group-hover:bg-fg/15" />
                </div>
                <aside
                  data-part="panel"
                  style={{ width }}
                  className="flex shrink-0 flex-col"
                >
                  <ChatPanel
                    agentId={activeChatId!}
                    onSelectAgent={setChatAgentId}
                    onClose={() => setPanelOpen(false)}
                    onExpand={() => setView("chat")}
                  />
                </aside>
              </>
            )}
          </div>

          {!isDesktop && (
            <PhoneTabs
              entries={PHONE_MAIN.filter((id) => reachable.includes(id)).map(entry)}
              view={view}
              setView={setView}
              search={paletteOpen}
              onSearch={() => setPaletteOpen(true)}
            />
          )}
        </div>
      </div>
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        areas={areas}
        projects={projects}
        current={project}
        onSelectProject={onSelectProject}
        onOpenTask={api.openTask}
        onOpenNote={(id) => {
          setNoteRequest((last) => ({ id, n: last.n + 1 }));
          setView("notes");
        }}
        onOpenIdea={api.openIdea}
        onOpenDocPage={(pageId) => {
          setDocRequest((last) => ({ pageId, n: (last?.n ?? 0) + 1 }));
          setView("docs");
        }}
      />
      <LookDialog open={lookOpen} onClose={() => setLookOpen(false)} />
      {openTaskId !== null && (
        <TaskModal taskId={openTaskId} onClose={() => setOpenTaskId(null)} />
      )}
    </ShellContext.Provider>
  );
}

/** Bottom navigation on phones: the main views and the search; the rest is in the "…" at the project name. */
function PhoneTabs({
  entries,
  view,
  setView,
  search,
  onSearch,
}: {
  entries: NavEntry[];
  view: View;
  setView: (v: View) => void;
  search: boolean;
  onSearch: () => void;
}) {
  const { t } = useTranslation();
  const tab = (active: boolean) =>
    clsx(
      "relative flex min-h-[58px] min-w-0 flex-1 flex-col items-center justify-center gap-0.5",
      active
        ? "font-semibold text-fg before:absolute before:inset-x-[22%] before:-top-px before:h-0.5 before:bg-fg"
        : "text-fg-3",
    );
  return (
    <nav
      data-part="tabs"
      aria-label={t("nav.views")}
      className="relative z-40 flex shrink-0 border-t border-line-2 bg-bg pb-[env(safe-area-inset-bottom)]"
    >
      {entries.map((v) => (
        <button
          key={v.id}
          type="button"
          onClick={() => setView(v.id as View)}
          aria-label={v.label}
          aria-current={view === v.id && !search ? "page" : undefined}
          className={tab(view === v.id && !search)}
        >
          {v.icon("size-5")}
          <span className="max-w-full truncate">{v.label}</span>
        </button>
      ))}
      <button type="button" onClick={onSearch} aria-haspopup="dialog" className={tab(search)}>
        <Search className="size-5" />
        <span className="max-w-full truncate">{t("palette.short")}</span>
      </button>
    </nav>
  );
}
