import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CircleDot, KeyRound, Plug, Plus, RefreshCw, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useIssueSources, useRepositories } from "../../api/queries";
import type { IssueEvent, IssueSettings, IssueSource } from "../../api/types";
import { CodeBlock, CopyButton } from "../../components/Markdown";
import { SaveRow, SavedAtOnce } from "../../components/SettingsLayout";
import { Button, ErrorText, Field, IconButton, Input, Segmented, Select, Textarea, Toggle } from "../../components/ui";
import { timeAgo } from "../../lib/format";

const EVENTS: IssueEvent[] = ["accepted", "in_progress", "done"];
const githubRepo = (url: string) => url.match(/github\.com[/:]([^/]+\/[^/]+?)(?:\.git)?\/?$/)?.[1] ?? null;
/** Read by PlainBoard (GitHub, Gitea #283), not sent by an own system. */
const polled = (s: IssueSource) => s.kind !== "api";
const where = (s: IssueSource) => (s.kind === "gitea" ? `${s.base_url.replace(/^https?:\/\//, "")}/${s.repo}` : s.repo);

function Code({ text }: { text: string }) {
  return (
    <div className="prose-chat">
      <CodeBlock alwaysCopy text={text}>
        <code>{text}</code>
      </CodeBlock>
    </div>
  );
}

/** Where the project's issues come from: GitHub and Gitea repositories and own systems with a key (#252, #283). */
export function IssueSourcesEditor({ projectId }: { projectId: number }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const sources = useIssueSources(projectId);
  const repos = useRepositories(projectId);
  const githubRepos = (repos.data ?? []).flatMap((r) => {
    const full = githubRepo(r.url);
    return full ? [{ id: r.id, full }] : [];
  });
  // The Gitea installations an admin trusts (#283): only their repositories can be connected.
  const instances = useQuery({ queryKey: [...qk.issues(projectId), "gitea-instances"], queryFn: () => api.get<string[]>(`/projects/${projectId}/issue-sources/gitea-instances`) });
  const giteaBases = instances.data ?? [];
  const [kind, setKind] = useState<IssueSource["kind"]>("github");
  const [giteaBase, setGiteaBase] = useState("");
  // A project repository by id, or "" for one typed in as owner/name.
  const [repoId, setRepoId] = useState("");
  const [repo, setRepo] = useState("");
  const [name, setName] = useState("");
  const [token, setToken] = useState("");
  const [secret, setSecret] = useState<{ id: number; value: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    if (repoId === "" && !repo && githubRepos.length > 0) setRepoId(String(githubRepos[0].id));
  }, [repoId, repo, githubRepos]);

  const base = `/projects/${projectId}/issue-sources`;
  const change = async (run: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await run();
      await qc.invalidateQueries({ queryKey: qk.issues(projectId) });
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const chosen = kind === "github" ? githubRepos.find((r) => String(r.id) === repoId) : undefined;
  const base_url = giteaBase || giteaBases[0] || "";
  const ownerName = /^[\w.-]+\/[\w.-]+$/.test(repo.trim());
  const canAdd = kind === "api" ? !!name.trim() : kind === "gitea" ? !!base_url && ownerName : !!chosen || ownerName;
  const add = () =>
    change(async () => {
      const body =
        kind === "api"
          ? { kind, name: name.trim() }
          : {
              kind,
              name: name.trim() || chosen?.full || repo.trim(),
              ...(chosen ? { repository_id: chosen.id } : { repo: repo.trim() }),
              ...(kind === "gitea" ? { base_url } : {}),
              ...(token.trim() ? { token: token.trim() } : {}),
            };
      const made = await api.post<IssueSource>(base, body);
      if (made.secret) setSecret({ id: made.id, value: made.secret });
      setName("");
      setRepo("");
      setToken("");
    });
  const newSecret = (s: IssueSource) => {
    if (s.hint && !confirm(t("issueSources.newSecretConfirm", { name: s.name }))) return;
    void change(async () => setSecret({ id: s.id, value: (await api.post<{ secret: string }>(`${base}/${s.id}/secret`)).secret }));
  };
  const remove = (s: IssueSource) => {
    if (!confirm(t("issueSources.removeConfirm", { name: s.name, count: s.issue_count }))) return;
    void change(async () => {
      await api.del(`${base}/${s.id}`);
      if (secret?.id === s.id) setSecret(null);
    });
  };
  const origin = window.location.origin;
  const apiSources = (sources.data ?? []).filter((s) => s.kind === "api");

  return (
    <div className="space-y-6">
      {(sources.data?.length ?? 0) > 0 && (
        <div className="space-y-2">
          <ul className="divide-y divide-line rounded-sm ring-1 ring-line">
            {sources.data!.map((s) => (
              <li key={s.id} data-part="issue-source" className="space-y-2 px-3 py-2.5">
                <div className="flex items-center gap-2">
                  {polled(s) ? <CircleDot className="size-4 shrink-0 text-fg-3" /> : <Plug className="size-4 shrink-0 text-fg-3" />}
                  <div className="min-w-0 flex-1">
                    <div className="truncate font-medium">{s.name}</div>
                    <div className="truncate text-fg-3">
                      {[
                        polled(s) ? where(s) : t("issueSources.kindApi"),
                        t("issueSources.counts", { count: s.issue_count, open: s.open_count }),
                        s.last_sync_at ? t("issueSources.synced", { when: timeAgo(s.last_sync_at) }) : t("issueSources.neverSynced"),
                      ].join(" · ")}
                    </div>
                  </div>
                  {polled(s) && (
                    <IconButton label={t("issueSources.sync")} disabled={busy || !s.enabled} onClick={() => change(() => api.post(`${base}/${s.id}/sync`))}>
                      <RefreshCw className="size-3.5" />
                    </IconButton>
                  )}
                  <IconButton label={t(s.kind === "api" ? "issueSources.newKey" : "issueSources.newSecret")} disabled={busy} onClick={() => newSecret(s)}>
                    <KeyRound className="size-3.5" />
                  </IconButton>
                  <IconButton label={t("issueSources.remove")} disabled={busy} onClick={() => remove(s)}>
                    <Trash2 className="size-3.5" />
                  </IconButton>
                </div>
                {s.last_error && <p className="text-you-fg">{s.last_error}</p>}
                <Toggle checked={s.enabled} onChange={(v) => api.patch(`${base}/${s.id}`, { enabled: v }).then(() => qc.invalidateQueries({ queryKey: qk.issues(projectId) }))} label={t("issueSources.enabled")} />
                {polled(s) && (
                  <div className="space-y-1" data-part="issue-source-pulls">
                    <Toggle checked={s.pulls} onChange={(v) => api.patch(`${base}/${s.id}`, { pulls: v }).then(() => qc.invalidateQueries({ queryKey: qk.issues(projectId) }))} label={t("issueSources.pulls")} />
                    <p className="text-fg-3">{t("issueSources.pullsHint")}</p>
                  </div>
                )}
                {secret?.id === s.id && (
                  <div className="space-y-1 rounded-sm bg-you-bg p-3">
                    <p className="text-you-fg">{t(s.kind === "api" ? "issueSources.copyKey" : s.kind === "gitea" ? "issueSources.copySecretGitea" : "issueSources.copySecret")}</p>
                    <div className="flex items-center gap-1">
                      <Input readOnly value={secret.value} onFocus={(e) => e.target.select()} className="font-mono" />
                      <CopyButton text={secret.value} className="size-8 touch:size-11" />
                    </div>
                  </div>
                )}
                {polled(s) && <SourceToken source={s} path={`${base}/${s.id}`} onSaved={() => qc.invalidateQueries({ queryKey: qk.issues(projectId) })} />}
                {polled(s) && s.webhook_url && (
                  <>
                    <WebhookAddress label={t("issueSources.webhook")} hint={t(s.kind === "gitea" ? "issueSources.webhookHintGitea" : "issueSources.webhookHint")} url={s.webhook_url} />
                    <WebhookAddress label={t("issueSources.pipelines")} hint={t("issueSources.pipelinesHint")} url={s.webhook_url + "?pipelines=true"} />
                  </>
                )}
              </li>
            ))}
          </ul>
          <SavedAtOnce />
        </div>
      )}
      {sources.data?.length === 0 && <p className="text-fg-3">{t("issueSources.none")}</p>}

      <div className="space-y-3">
        <h3 className="caps border-b-2 border-fg pb-1">{t("issueSources.add")}</h3>
        <Segmented<IssueSource["kind"]>
          aria-label={t("issueSources.kind")}
          value={kind}
          onChange={setKind}
          options={[
            { value: "github", label: t("issueSources.kindGithub") },
            ...(giteaBases.length > 0 ? [{ value: "gitea" as const, label: t("issueSources.kindGitea") }] : []),
            { value: "api", label: t("issueSources.kindApi") },
          ]}
        />
        <p className="text-fg-3">{t(kind === "github" ? "issueSources.githubHint" : kind === "gitea" ? "issueSources.giteaHint" : "issueSources.apiHint")}</p>
        {kind === "gitea" && (
          <>
            <Field label={t("issueSources.giteaInstance")} hint={t("issueSources.giteaInstanceHint")}>
              <Select value={base_url} onChange={(e) => setGiteaBase(e.target.value)} className="w-full sm:w-80">
                {giteaBases.map((b) => (
                  <option key={b} value={b}>
                    {b}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label={t("issueSources.repoGitea")} hint={t("issueSources.repoHintGitea")}>
              <Input className="sm:w-80" placeholder="owner/name" value={repo} onChange={(e) => setRepo(e.target.value)} />
            </Field>
          </>
        )}
        {kind === "github" && (
          <>
            {githubRepos.length > 0 && (
              <Field label={t("issueSources.repository")} hint={t("issueSources.repositoryHint")}>
                <Select value={repoId} onChange={(e) => setRepoId(e.target.value)} className="w-full sm:w-80">
                  {githubRepos.map((r) => (
                    <option key={r.id} value={r.id}>
                      {r.full}
                    </option>
                  ))}
                  <option value="">{t("issueSources.otherRepo")}</option>
                </Select>
              </Field>
            )}
            {!chosen && (
              <Field label={t("issueSources.repo")} hint={t("issueSources.repoHint")}>
                <Input className="sm:w-80" placeholder="owner/name" value={repo} onChange={(e) => setRepo(e.target.value)} />
              </Field>
            )}
          </>
        )}
        {kind !== "api" && (
          <Field label={t(kind === "gitea" ? "issueSources.tokenGitea" : "issueSources.token")} hint={t(kind === "gitea" ? "issueSources.tokenHintGitea" : "issueSources.tokenHint")}>
            <Input className="sm:w-80" type="password" autoComplete="off" placeholder={t("issueSources.tokenEnter")} value={token} onChange={(e) => setToken(e.target.value)} />
          </Field>
        )}
        <Field label={t("issueSources.name")} hint={t(kind !== "api" ? "issueSources.nameHintGithub" : "issueSources.nameHintApi")}>
          <Input className="sm:w-80" placeholder={kind !== "api" ? chosen?.full || repo || "owner/name" : t("issueSources.namePlaceholder")} value={name} onChange={(e) => setName(e.target.value)} />
        </Field>
        <Button variant="primary" icon={<Plus className="size-4" />} loading={busy} disabled={!canAdd} onClick={add}>
          {t("issueSources.addAction")}
        </Button>
        <ErrorText error={error} />
      </div>

      <div className="space-y-3">
        <h3 className="caps border-b-2 border-fg pb-1">{t("issueSources.botGuide")}</h3>
        <p className="text-fg-2">{t("issueSources.botIntro")}</p>
        <ol className="list-decimal space-y-3 pl-5">
          <li className="space-y-1">
            <p>{t("issueSources.botStep1")}</p>
            {apiSources.length === 0 && <p className="text-fg-3">{t("issueSources.botNoSource")}</p>}
          </li>
          <li className="space-y-1">
            <p>{t("issueSources.botStep2")}</p>
            <Code text={botCreate(origin)} />
          </li>
          <li className="space-y-1">
            <p>{t("issueSources.botStep3")}</p>
            <Code text={botComment(origin)} />
          </li>
          <li className="space-y-1">
            <p>{t("issueSources.botStep4")}</p>
            <Code text={botEvents(origin)} />
            <p className="text-fg-3">{t("issueSources.botStep4Hint")}</p>
          </li>
        </ol>
      </div>
    </div>
  );
}

/** A GitHub or Gitea source's own token (#257, #283): only whether it is set and its account are shown; owners replace or remove it. */
function WebhookAddress({ label, hint, url }: { label: string; hint: string; url: string }) {
  return (
    <Field group label={label} hint={hint}>
      <div className="flex items-center gap-1">
        <Input readOnly value={url} onFocus={(e) => e.target.select()} className="font-mono" />
        <CopyButton text={url} className="size-8 touch:size-11" />
      </div>
    </Field>
  );
}

function SourceToken({ source, path, onSaved }: { source: IssueSource; path: string; onSaved: () => Promise<unknown> }) {
  const { t } = useTranslation();
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const store = async (token: string) => {
    setBusy(true);
    setError(null);
    try {
      await api.patch(path, { token });
      setValue("");
      await onSaved();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const set = source.token_set;
  const gitea = source.kind === "gitea";
  return (
    <Field group label={t(gitea ? "issueSources.tokenGitea" : "issueSources.token")} hint={t(gitea ? "issueSources.tokenHintGitea" : "issueSources.tokenHint")}>
      <p className="flex items-center gap-2" data-part="issue-source-token">
        <KeyRound className="size-4 text-fg-3" />
        {set ? (
          <span className="text-ok">{source.token_login ? t(gitea ? "issueSources.tokenSetGitea" : "issueSources.tokenSet", { login: source.token_login }) : t("issueSources.tokenSetNoLogin")}</span>
        ) : (
          <span className="text-fg-3">{t(gitea ? "issueSources.tokenNotSetGitea" : "issueSources.tokenNotSet")}</span>
        )}
      </p>
      <div className="flex flex-wrap gap-2">
        <Input
          type="password"
          autoComplete="off"
          aria-label={t(gitea ? "issueSources.tokenGitea" : "issueSources.token")}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          placeholder={t(set ? "issueSources.tokenReplace" : "issueSources.tokenEnter")}
          className="min-w-48 flex-1"
        />
        <Button variant="primary" disabled={!value.trim()} loading={busy} onClick={() => store(value.trim())}>
          {t("common.save")}
        </Button>
        {set && (
          <Button variant="danger" onClick={() => store("")} disabled={busy}>
            {t("issueSources.tokenRemove")}
          </Button>
        )}
      </div>
      <ErrorText error={error} />
    </Field>
  );
}

/** Optional, off by default: answers sent to the issue by template, PlainBoard as its assignee, the manager handling issues. */
export function IssueAutomation({ projectId }: { projectId: number }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const key = [...qk.issues(projectId), "settings"];
  const path = `/projects/${projectId}/issue-settings`;
  const stored = useQuery({ queryKey: key, queryFn: () => api.get<IssueSettings>(path) });
  const [form, setForm] = useState<IssueSettings | null>(null);
  /** Which events get an answer: one switched off is stored as an empty template (no answer); its text stays here until saved.
   *  The same for pull requests (#258), whose messages are all off at first and start from a default text. */
  const [sends, setSends] = useState<Record<IssueEvent, boolean> | null>(null);
  const [pullSends, setPullSends] = useState<Record<IssueEvent, boolean> | null>(null);
  useEffect(() => {
    if (stored.data && !form) {
      setForm(stored.data);
      setSends(Object.fromEntries(EVENTS.map((e) => [e, !!stored.data.templates[e]?.trim()])) as Record<IssueEvent, boolean>);
      setPullSends(Object.fromEntries(EVENTS.map((e) => [e, !!stored.data.pull_templates[e]?.trim()])) as Record<IssueEvent, boolean>);
    }
  }, [stored.data, form]);
  if (!form || !sends || !pullSends) return <ErrorText error={stored.error} />;
  const set = (patch: Partial<IssueSettings>) => setForm({ ...form, ...patch });
  const only = (texts: Record<IssueEvent, string>, on: Record<IssueEvent, boolean>) =>
    ({ ...texts, ...Object.fromEntries(EVENTS.map((e) => [e, on[e] ? (texts[e] ?? "") : ""])) }) as Record<IssueEvent, string>;
  const effective = { ...form, templates: only(form.templates, sends), pull_templates: only(form.pull_templates, pullSends) };
  const dirty = JSON.stringify(effective) !== JSON.stringify(stored.data);
  const keep = (saved: Record<IssueEvent, string>, typed: Record<IssueEvent, string>) =>
    ({ ...saved, ...Object.fromEntries(EVENTS.map((e) => [e, saved[e] || typed[e] || ""])) }) as Record<IssueEvent, string>;
  const save = async () => {
    const saved = await api.put<IssueSettings>(path, effective);
    qc.setQueryData(key, saved);
    // A switched-off event keeps its text in the field until the view is left, to switch it on again.
    setForm({ ...saved, templates: keep(saved.templates, form.templates), pull_templates: keep(saved.pull_templates, form.pull_templates) });
  };
  const switchPull = (e: IssueEvent, on: boolean) => {
    setPullSends({ ...pullSends, [e]: on });
    if (on && !form.pull_templates[e]?.trim()) set({ pull_templates: { ...form.pull_templates, [e]: t(`issueAutomation.pullDefault.${e}`) } });
  };
  const toggle = (field: "auto_reply" | "set_assignee" | "manager_manages") => (
    <div className="space-y-1">
      <Toggle checked={form[field]} onChange={(v) => set({ [field]: v })} label={t(`issueAutomation.${field}`)} />
      <p className="text-fg-3">{t(`issueAutomation.${field}Hint`)}</p>
    </div>
  );
  return (
    <div className="space-y-4">
      <label className="block space-y-1">
        <span className="block">{t("issueAutomation.notifications")}</span>
        <Select value={form.manager_notifications} onChange={(e) => set({ manager_notifications: e.target.value as IssueSettings["manager_notifications"] })}>
          {(["off", "inbox", "wake"] as const).map((mode) => (
            <option key={mode} value={mode}>{t(`issueAutomation.notify.${mode}`)}</option>
          ))}
        </Select>
        <span className="block text-fg-3">{t("issueAutomation.notificationsHint")}</span>
      </label>
      {toggle("auto_reply")}
      <div className="space-y-3">
        <p className="text-fg-3">{t("issueAutomation.templatesHint")}</p>
        {EVENTS.map((e) => (
          <div key={e} data-part="issue-event" className="space-y-1.5">
            <Toggle checked={sends[e]} onChange={(v) => setSends({ ...sends, [e]: v })} label={t(`issueAutomation.event.${e}`)} />
            <p className="text-fg-3">{t(sends[e] ? `issueAutomation.eventHint.${e}` : "issueAutomation.eventOff")}</p>
            {sends[e] && (
              <Textarea
                rows={2}
                aria-label={t(`issueAutomation.event.${e}`)}
                value={form.templates[e] ?? ""}
                placeholder={t("issueAutomation.eventEmpty")}
                onChange={(ev) => set({ templates: { ...form.templates, [e]: ev.target.value } })}
              />
            )}
          </div>
        ))}
      </div>
      {toggle("set_assignee")}
      {toggle("manager_manages")}
      <div className="space-y-3" data-part="pull-templates">
        <h3 className="caps border-b-2 border-fg pb-1">{t("issueAutomation.pullTemplates")}</h3>
        <p className="text-fg-3">{t("issueAutomation.pullTemplatesHint")}</p>
        {EVENTS.map((e) => (
          <div key={e} className="space-y-1.5">
            <Toggle checked={pullSends[e]} onChange={(v) => switchPull(e, v)} label={t(`issueAutomation.pullEvent.${e}`)} />
            <p className="text-fg-3">{t(pullSends[e] ? `issueAutomation.pullEventHint.${e}` : "issueAutomation.eventOff")}</p>
            {pullSends[e] && (
              <Textarea
                rows={2}
                aria-label={t(`issueAutomation.pullEvent.${e}`)}
                value={form.pull_templates[e] ?? ""}
                placeholder={t("issueAutomation.eventEmpty")}
                onChange={(ev) => set({ pull_templates: { ...form.pull_templates, [e]: ev.target.value } })}
              />
            )}
          </div>
        ))}
      </div>
      <SaveRow dirty={dirty} onSave={save} />
    </div>
  );
}

const botCreate = (origin: string) =>
  [
    `curl -sS --max-time 10 ${origin}/api/v1/issues \\`,
    '  -H "Authorization: Bearer $PLAINBOARD_ISSUE_KEY" \\',
    "  -H 'Content-Type: application/json' \\",
    `  -d '{"external_id": "discord-123", "title": "Login fails", "body": "Steps: …", "author": "anna", "url": "https://discord.com/channels/…", "labels": ["bug"]}'`,
  ].join("\n");

const botComment = (origin: string) =>
  [
    `curl -sS --max-time 10 ${origin}/api/v1/issues/discord-123/comments \\`,
    '  -H "Authorization: Bearer $PLAINBOARD_ISSUE_KEY" \\',
    '  -F author=anna -F "body=Still happens on 2.1" -F file=@screenshot.png',
  ].join("\n");

const botEvents = (origin: string) =>
  [
    `curl -sS --max-time 10 "${origin}/api/v1/issue-events?after=$CURSOR" \\`,
    '  -H "Authorization: Bearer $PLAINBOARD_ISSUE_KEY"',
    '# → {"events": [{"kind": "comment", "issue_external_id": "discord-123", "body": "…"}], "cursor": "…"}',
  ].join("\n");
