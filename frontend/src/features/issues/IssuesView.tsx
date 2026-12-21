import { useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import {
  ChevronLeft,
  CircleCheck,
  CircleDashed,
  CircleDot,
  CircleX,
  ExternalLink,
  GitMerge,
  GitPullRequest,
  MessageSquare,
  Paperclip,
  Search,
  Send,
  Settings2,
  Ticket,
  Trash2,
  Unlink,
} from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useIssueCount, useIssueSources } from "../../api/queries";
import type { Attachment, Issue, IssueDetail, IssueFilter, IssuePage, IssuePull, Task } from "../../api/types";
import { AttachmentLink } from "../../components/AttachmentLink";
import { Markdown } from "../../components/Markdown";
import { Badge, Button, ChatPanelToggle, EmptyState, ErrorText, Input, Segmented, Select, Spinner, Textarea } from "../../components/ui";
import { useDraft } from "../../lib/drafts";
import { formatBytes, formatDateTime, timeAgo } from "../../lib/format";
import { useShell } from "../layout/shell-context";

const PAGE = 50;
const FILTERS: IssueFilter[] = ["attention", "new", "open", "linked", "closed", "all"];

/** The issues of every connected source (#252): GitHub repositories and own systems that send them by API.
 *  Nothing becomes a ticket by itself; here the user (or the manager) makes one, and the two stay linked.
 *  Pull requests of the GitHub sources that detect them (#258) have their own tab: only the user takes one over. */
export function IssuesView({ focus }: { focus?: { id: number; n: number } }) {
  const { t } = useTranslation();
  const { project, isOwner, openProjectSettings } = useShell();
  const sources = useIssueSources(project.id);
  const menu = useIssueCount(project.id).data;
  const pendingPulls = menu?.pull_attention ?? 0;
  const pendingIssues = (menu?.attention ?? 0) - pendingPulls;
  const [kind, setKind] = useState<Issue["kind"]>("issue");
  const [filter, setFilter] = useState<IssueFilter>(focus ? "all" : "open");
  const [sourceId, setSourceId] = useState("");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(PAGE);
  const [selected, setSelected] = useState<number | null>(focus?.id ?? null);
  const [detail, setDetail] = useState(!!focus); // phones show the list or one issue

  useEffect(() => {
    if (!focus) return;
    setSelected(focus.id);
    setDetail(true);
  }, [focus]);

  const params = new URLSearchParams({ filter, limit: String(limit), kind });
  if (sourceId) params.set("source_id", sourceId);
  if (query.trim()) params.set("q", query.trim());
  const page = useQuery({
    queryKey: [...qk.issues(project.id), "list", params.toString()],
    queryFn: () => api.get<IssuePage>(`/projects/${project.id}/issues?${params}`),
    placeholderData: (previous) => previous,
  });
  const items = page.data?.items ?? [];
  const counts = page.data?.counts;
  const pulls = kind === "pull";
  const hasPulls = pulls || !!sources.data?.some((s) => s.pulls);

  // Showing one marks it as seen, so under "New" none is opened by itself: it would drop out of the list at once.
  useEffect(() => {
    if (!page.data || detail) return;
    if (selected === null || !page.data.items.some((i) => i.id === selected)) setSelected(filter === "new" ? null : (page.data.items[0]?.id ?? null));
  }, [page.data, selected, detail, filter]);

  const open = (id: number) => {
    setSelected(id);
    setDetail(true);
  };

  const settingsButton = isOwner && (
    <Button icon={<Settings2 className="size-4" />} onClick={() => openProjectSettings("issues")}>
      {t("issues.sources")}
    </Button>
  );

  if (sources.data && sources.data.length === 0) {
    return (
      <div className="relative flex h-full flex-col">
        <div className="absolute top-2.5 right-4 z-10 flex items-center">
          <ChatPanelToggle where="view" />
        </div>
        <EmptyState icon={<CircleDot className="size-10" />} title={t("issues.title")}>
          <p className="mb-4">{t(isOwner ? "issues.noSources" : "issues.noSourcesMember")}</p>
          {settingsButton}
        </EmptyState>
      </div>
    );
  }

  return (
    <div className="flex h-full">
      <aside data-part="issue-list" className={clsx("flex w-full shrink-0 flex-col border-line md:w-96 md:border-r", detail && "max-md:hidden")}>
        <div className="space-y-2 border-b border-line p-2.5">
          {hasPulls && (
            <Segmented<Issue["kind"]>
              aria-label={t("issues.kind")}
              value={kind}
              onChange={(k) => {
                setKind(k);
                setSelected(null);
                setDetail(false);
                setLimit(PAGE);
              }}
              options={[
                { value: "issue", label: t("issues.kindIssues") + (pendingIssues ? ` · ${pendingIssues}` : "") },
                { value: "pull", label: t("issues.kindPulls") + (pendingPulls ? ` · ${pendingPulls}` : "") },
              ]}
            />
          )}
          <div className="relative">
            <Search className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-fg-3" aria-hidden />
            <Input className="pl-8" placeholder={t(pulls ? "issues.searchPulls" : "issues.search")} aria-label={t(pulls ? "issues.searchPulls" : "issues.search")} value={query} onChange={(e) => setQuery(e.target.value)} />
          </div>
          <div className="scroll-thin -mx-2.5 overflow-x-auto px-2.5">
            <Segmented<IssueFilter>
              aria-label={t("issues.state")}
              value={filter}
              onChange={(f) => {
                setFilter(f);
                setLimit(PAGE);
              }}
              options={FILTERS.map((f) => ({
                value: f,
                label: (
                  <>
                    {t(`issues.filter.${f}`)}
                    {f !== "all" && counts && counts[f] > 0 && <span className="ml-1 tabular-nums opacity-70">{counts[f]}</span>}
                  </>
                ),
              }))}
            />
          </div>
          {(sources.data?.length ?? 0) > 1 && (
            <Select aria-label={t("issues.source")} value={sourceId} onChange={(e) => setSourceId(e.target.value)} className="w-full">
              <option value="">{t("issues.allSources")}</option>
              {sources.data!.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
            </Select>
          )}
        </div>
        <ul className="scroll-thin flex-1 overflow-y-auto">
          {items.map((issue) => (
            <li key={issue.id}>
              <button
                type="button"
                onClick={() => open(issue.id)}
                className={clsx("w-full border-b border-line px-2.5 py-2 text-left", selected === issue.id ? "bg-sunk" : "hover:bg-sunk")}
              >
                <div className="flex items-center gap-1.5">
                  {issue.pull && <PullIcon pull={issue.pull} state={issue.state} />}
                  {issue.number && <span className="shrink-0 text-fg-3 tabular-nums">#{issue.number}</span>}
                  <span className={clsx("min-w-0 flex-1 truncate", issue.new && "font-semibold", issue.state === "closed" && "text-fg-3")}>{issue.title}</span>
                  {issue.task_number !== null && (
                    <span className="flex shrink-0 items-center gap-0.5 text-fg-2 tabular-nums" title={t("issues.linkedTo", { number: issue.task_number })}>
                      <Ticket className="size-3.5" />#{issue.task_number}
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-1 text-fg-3">
                  {issue.attention_since && <span className="shrink-0 font-semibold text-fg">{t("issues.filter.attention")}</span>}
                  <StateText issue={issue} />
                  {issue.pull?.checks && <Checks checks={issue.pull.checks} />}
                  <span className="min-w-0 truncate">
                    · {issue.source_name} · {issue.author}
                  </span>
                  {issue.comment_count > 0 && (
                    <span className="flex shrink-0 items-center gap-0.5 tabular-nums" aria-label={t("issues.comments", { count: issue.comment_count })}>
                      <MessageSquare className="size-3" />
                      {issue.comment_count}
                    </span>
                  )}
                  <span className="ml-auto shrink-0 pl-1">{timeAgo(filter === "attention" ? issue.attention_since : issue.updated_at)}</span>
                </div>
              </button>
            </li>
          ))}
          {page.data && items.length === 0 && (
            <li className="px-2 py-6 text-center text-fg-3">{sourceId || query.trim() ? t(pulls ? "issues.noMatchPulls" : "issues.noMatch") : t(`issues.${pulls ? "emptyPulls" : "empty"}.${filter}`)}</li>
          )}
          {page.data && page.data.total > items.length && (
            <li className="p-2 text-center">
              <Button onClick={() => setLimit((n) => n + PAGE)}>{t("issues.more", { count: page.data.total - items.length })}</Button>
            </li>
          )}
          {!page.data && !page.error && (
            <li className="flex justify-center py-6">
              <Spinner className="size-5" />
            </li>
          )}
        </ul>
        <ErrorText error={page.error ?? sources.error} />
      </aside>
      <section className={clsx("relative min-w-0 flex-1 flex-col", detail ? "flex" : "max-md:hidden md:flex")}>
        <div className="absolute top-2.5 right-4 z-10 flex items-center">
          <ChatPanelToggle where="view" />
        </div>
        <button type="button" onClick={() => setDetail(false)} className="flex items-center gap-1 px-4 pt-3 text-fg-3 md:hidden">
          <ChevronLeft className="size-4" /> {t("issues.back")}
        </button>
        <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
          {selected !== null ? (
            <IssuePane
              key={selected}
              id={selected}
              onRemoved={() => {
                setSelected(null);
                setDetail(false);
              }}
            />
          ) : page.data ? (
            <EmptyState icon={pulls ? <GitPullRequest className="size-10" /> : <CircleDot className="size-10" />} title={t(pulls ? "issues.kindPulls" : "issues.title")}>
              <p className="mb-4">{t(pulls ? "issues.pullHint" : "issues.hint")}</p>
              {settingsButton}
            </EmptyState>
          ) : null}
        </div>
      </section>
    </div>
  );
}

/** The state in words, as the list filter calls it; a pull request's merged, draft or taken over as such. */
function StateText({ issue }: { issue: Issue }) {
  const { t } = useTranslation();
  const key = issue.state === "closed" ? "closed" : issue.task_id !== null ? "linked" : issue.new ? "new" : "open";
  const pull = issue.pull;
  const text =
    pull?.merged ? t("issues.pullState.merged")
    : pull && key === "linked" ? t("issues.pullState.takenOver")
    : pull?.draft && key === "open" ? t("issues.pullState.draft")
    : t(`issues.filter.${key}`);
  return <span className={clsx("shrink-0", issue.new && "font-semibold text-fg-2")}>{text}</span>;
}

function PullIcon({ pull, state }: { pull: IssuePull; state: Issue["state"] }) {
  const Icon = pull.merged ? GitMerge : GitPullRequest;
  return <Icon aria-hidden className={clsx("size-3.5 shrink-0", state === "open" && !pull.draft ? "text-ok" : "text-fg-3")} />;
}

/** A pull request's checks: passed, failing or running. */
function Checks({ checks }: { checks: Exclude<IssuePull["checks"], ""> }) {
  const { t } = useTranslation();
  const Icon = checks === "success" ? CircleCheck : checks === "failure" ? CircleX : CircleDashed;
  return (
    <span className={clsx("flex shrink-0 items-center gap-0.5", checks === "success" ? "text-ok" : checks === "failure" ? "text-you-fg" : "text-fg-3")} title={`${t("issues.checks")}: ${t(`issues.checksState.${checks}`)}`}>
      <Icon className="size-3.5" aria-hidden />
      <span className="sr-only">{t(`issues.checksState.${checks}`)}</span>
    </span>
  );
}

function IssuePane({ id, onRemoved }: { id: number; onRemoved: () => void }) {
  const { t } = useTranslation();
  const { project, canWrite, openTask } = useShell();
  const qc = useQueryClient();
  const issue = useQuery({ queryKey: [...qk.issues(project.id), "one", id], queryFn: () => api.get<IssueDetail>(`/projects/${project.id}/issues/${id}`) });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [reply, setReply, clearReply] = useDraft(`issue-reply:${id}`);
  // Opening an issue marks it as seen: the list and the menu's counter lose its "new".
  const wasNew = issue.data?.new;
  useEffect(() => {
    if (wasNew) {
      void qc.invalidateQueries({ queryKey: [...qk.issues(project.id), "list"] });
      void qc.invalidateQueries({ queryKey: [...qk.issues(project.id), "count"] });
    }
  }, [wasNew, qc, project.id]);

  const act = async (run: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await run();
      await qc.invalidateQueries({ queryKey: qk.issues(project.id) });
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const toTicket = (takeOver: boolean) =>
    act(async () => {
      const task = takeOver
        ? await api.post<Task>(`/projects/${project.id}/issues/${id}/take-over`)
        : await api.post<Task>(`/projects/${project.id}/issues/${id}/ticket`, {});
      void qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
      openTask(task.id);
    });
  const unlink = () => {
    if (!confirm(t("issues.unlinkConfirm"))) return;
    void act(async () => {
      await api.del(`/projects/${project.id}/issues/${id}/ticket`);
      void qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
    });
  };
  const remove = () => {
    if (!confirm(t(issue.data?.kind === "pull" ? "issues.removePullConfirm" : "issues.removeConfirm"))) return;
    void act(async () => {
      await api.del(`/projects/${project.id}/issues/${id}`);
      void qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
      onRemoved();
    });
  };
  const send = () =>
    act(async () => {
      await api.post(`/projects/${project.id}/issues/${id}/reply`, { body: reply.trim() });
      clearReply();
    });

  const i = issue.data;
  if (!i) {
    return issue.error ? (
      <div className="p-4">
        <ErrorText error={issue.error} />
      </div>
    ) : (
      <div className="flex justify-center py-10">
        <Spinner className="size-5" />
      </div>
    );
  }
  return (
    <article data-part="issue" className="mx-auto max-w-3xl space-y-4 px-4 py-4 md:px-6">
      <header className="space-y-2 pr-10">
        <h2 className="font-extrabold break-words">
          {i.number && <span className="mr-1.5 font-normal text-fg-3">#{i.number}</span>}
          {i.title}
        </h2>
        <div className="flex flex-wrap items-center gap-1.5 text-fg-3">
          <Badge>
            <StateText issue={i} />
          </Badge>
          {i.labels.map((l) => (
            <Badge key={l}>{l}</Badge>
          ))}
        </div>
        {i.state === "open" && i.task_id === null && (
          <div className="flex flex-wrap items-center gap-2 text-fg-3">
            <span>{i.attention_since ? t("issues.waiting", { age: timeAgo(i.attention_since) }) : t("issues.acknowledged")}</span>
            {canWrite && (
              <Button disabled={busy} onClick={() => act(async () => {
                await api.put(`/projects/${project.id}/issues/${id}/attention`, { pending: !i.attention_since });
              })}>
                {t(i.attention_since ? "issues.acknowledge" : "issues.restore")}
              </Button>
            )}
          </div>
        )}
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-fg-3">
          <dt>{t("issues.source")}</dt>
          <dd className="min-w-0 truncate">{i.source_name}</dd>
          <dt>{t("issues.openedBy")}</dt>
          <dd className="min-w-0 truncate">
            {i.author} · {formatDateTime(i.created_at)}
          </dd>
          {i.pull?.head && (
            <>
              <dt>{t("issues.branch")}</dt>
              <dd className="min-w-0 truncate font-mono">{t("issues.branchInto", { head: i.pull.head, base: i.pull.base })}</dd>
            </>
          )}
          {i.pull?.checks && (
            <>
              <dt>{t("issues.checks")}</dt>
              <dd className="flex min-w-0 items-center gap-1">
                <Checks checks={i.pull.checks} />
                {t(`issues.checksState.${i.pull.checks}`)}
              </dd>
            </>
          )}
          {i.github_status && (
            <>
              <dt>{t("issues.githubStatus")}</dt>
              <dd className="min-w-0 break-words">
                {i.github_status.status}
                {!i.github_status.sent && !i.github_status.error && ` · ${t("issues.githubStatusWaiting")}`}
                {i.github_status.error && <span className="block text-you-fg">{i.github_status.error}</span>}
              </dd>
            </>
          )}
          {i.assignee && (
            <>
              <dt>{t("issues.assignee")}</dt>
              <dd className="min-w-0 truncate">{i.assignee}</dd>
            </>
          )}
        </dl>
      </header>
      <div className="flex flex-wrap items-center gap-2">
        {i.task_id !== null ? (
          <>
            <Button icon={<Ticket className="size-4" />} onClick={() => openTask(i.task_id!)}>
              {t("issues.openTicket", { number: i.task_number })}
            </Button>
            {i.task_status && <span className="text-fg-3">{t(`taskStatus.${i.task_status}`)}</span>}
            {canWrite && (
              <Button variant="ghost" icon={<Unlink className="size-4" />} disabled={busy} onClick={unlink}>
                {t("issues.unlink")}
              </Button>
            )}
          </>
        ) : (
          canWrite && (
            i.kind === "pull" ? (
              <Button variant="primary" icon={<GitPullRequest className="size-4" />} loading={busy} onClick={() => toTicket(true)} title={t("issues.takeOverHint")}>
                {t("issues.takeOver")}
              </Button>
            ) : (
              <Button variant="primary" icon={<Ticket className="size-4" />} loading={busy} onClick={() => toTicket(false)} title={t("issues.toTicketHint")}>
                {t("issues.toTicket")}
              </Button>
            )
          )
        )}
        {i.url && (
          <a href={i.url} target="_blank" rel="noreferrer" className="inline-flex h-8 items-center gap-1.5 px-2 text-fg-2 hover:text-fg hover:underline touch:h-11">
            <ExternalLink className="size-4" />
            {t(i.source_kind === "github" ? "issues.openOnGithub" : i.source_kind === "gitea" ? "issues.openOnGitea" : "issues.openAtSource")}
          </a>
        )}
        {canWrite && (
          <Button variant="ghost" icon={<Trash2 className="size-4" />} disabled={busy} onClick={remove} className="ml-auto">
            {t("issues.remove")}
          </Button>
        )}
      </div>
      <ErrorText error={error} />
      {i.body.trim() ? <Markdown>{i.body}</Markdown> : <p className="text-fg-3">{t("issues.noText")}</p>}
      <Files files={i.attachments} />
      <section>
        <h3 className="caps border-b-2 border-fg pb-1">{t("issues.comments", { count: i.comments.length })}</h3>
        {i.comments.length === 0 && <p className="border-b border-line py-2.5 text-fg-3">{t("issues.noComments")}</p>}
        {i.comments.map((c) => (
          <div key={c.id} data-part="issue-comment" className={clsx("space-y-1 border-b border-line px-2 py-2.5", c.outgoing && "bg-sunk")}>
            <div className="flex items-baseline gap-2">
              <span className="min-w-0 truncate font-semibold">{c.author}</span>
              {c.outgoing && <span className="shrink-0 text-fg-3">{c.sent === false ? t("issues.notSent") : t("issues.fromPlainBoard")}</span>}
              <span className="flex-1" />
              {c.url ? (
                <a href={c.url} target="_blank" rel="noreferrer" className="shrink-0 text-fg-3 hover:underline" title={formatDateTime(c.created_at)}>
                  {timeAgo(c.created_at)}
                </a>
              ) : (
                <time className="shrink-0 text-fg-3" dateTime={c.created_at} title={formatDateTime(c.created_at)}>
                  {timeAgo(c.created_at)}
                </time>
              )}
            </div>
            {c.body.trim() && <Markdown>{c.body}</Markdown>}
            <Files files={c.attachments} />
          </div>
        ))}
        {canWrite && (
          <div className="space-y-2 pt-3">
            <Textarea rows={3} aria-label={t("issues.reply")} placeholder={t("issues.replyPlaceholder")} value={reply} onChange={(e) => setReply(e.target.value)} />
            <div className="flex flex-wrap items-center justify-end gap-2">
              <span className="mr-auto text-fg-3">{t("issues.replyHint", { source: i.source_name })}</span>
              <Button icon={<Send className="size-4" />} disabled={!reply.trim() || busy} onClick={send}>
                {t("issues.send")}
              </Button>
            </div>
          </div>
        )}
      </section>
    </article>
  );
}

function Files({ files }: { files: Attachment[] }) {
  const { t } = useTranslation();
  if (files.length === 0) return null;
  return (
    <ul aria-label={t("issues.attachments")} className="divide-y divide-line rounded-sm ring-1 ring-line">
      {files.map((f) => (
        <li key={f.id} className="flex items-center gap-2 px-3 py-2">
          <Paperclip className="size-3.5 shrink-0 text-fg-3" />
          <AttachmentLink file={f} className="min-w-0 flex-1 truncate hover:underline">
            {f.filename}
          </AttachmentLink>
          <span className="shrink-0 text-fg-3 tabular-nums">{formatBytes(f.size)}</span>
        </li>
      ))}
    </ul>
  );
}
