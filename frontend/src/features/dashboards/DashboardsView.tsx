import { useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ChevronDown, History, LayoutDashboard, Link2, MoreHorizontal, Pencil, Plus, Send, Sparkles, Trash2, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useActions, useDashboard, useDashboards, useDashValues, useDashVersions } from "../../api/queries";
import type { Action, Dashboard, DashBlock, DashFilter, DashSpec, DashValue } from "../../api/types";
import { CodeBlock, CopyButton } from "../../components/Markdown";
import { Button, EmptyState, ErrorText, Field, IconButton, Input, MenuButton, Modal, PageHead, Segmented, Select, Spinner, Textarea, Toggle } from "../../components/ui";
import { exactTime, timeAgo } from "../../lib/format";
import { useDebounced, useStored } from "../../lib/hooks";
import { RunActionDialog } from "../actions/ActionRun";
import { useShell } from "../layout/shell-context";
import { BlockGrid, DashContext, TabStrip, Updated, type DashCtx } from "./blocks";

/** Dashboards (#217): what the AI wrote as a JSON specification, filled by sources without a model. */
export function DashboardsView() {
  const { t } = useTranslation();
  const { project, isOwner, canWrite, agents, openChat, chat } = useShell();
  const list = useDashboards(project.id);
  const [stored, setStored] = useStored<number | null>(`plainboard.dashboard.${project.id}`, null);
  const [creating, setCreating] = useState(false);
  const dashboards = list.data ?? [];
  const id = dashboards.some((d) => d.id === stored) ? stored : (dashboards[0]?.id ?? null);
  const manager = agents.find((a) => a.is_manager);

  if (list.isLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <Spinner />
      </div>
    );
  }
  return (
    <div className="flex h-full flex-col">
      {id === null ? (
        <>
          <PageHead title={t("nav.dashboards")}>
            {isOwner && (
              <Button icon={<Plus className="size-3.5" />} onClick={() => setCreating(true)}>
                {t("dash.new")}
              </Button>
            )}
          </PageHead>
          <EmptyState icon={<LayoutDashboard className="size-10" />} title={t("dash.empty")}>
            <p className="max-w-md">{t("dash.emptyHint")}</p>
            {manager && canWrite && chat && (
              <Button className="mt-2" icon={<Sparkles className="size-3.5" />} onClick={() => openChat(manager.id, t("dash.emptyAsk"))}>
                {t("dash.askManager")}
              </Button>
            )}
          </EmptyState>
        </>
      ) : (
        <DashboardPage key={id} id={id} onSelect={setStored} onNew={() => setCreating(true)} />
      )}
      {creating && (
        <NameDialog
          title={t("dash.new")}
          onClose={() => setCreating(false)}
          onSave={async (name) => {
            const made = await api.post<Dashboard>(`/projects/${project.id}/dashboards`, { name });
            await list.refetch();
            setStored(made.id);
          }}
        />
      )}
    </div>
  );
}

/** All blocks of a specification, by id, also those inside tabs, sections and groups. */
function flatBlocks(spec: DashSpec | undefined): Map<string, DashBlock> {
  const out = new Map<string, DashBlock>();
  const walk = (blocks: DashBlock[] = []) =>
    blocks.forEach((b) => {
      out.set(b.id, b);
      walk(b.blocks);
      b.tabs?.forEach((tab) => walk(tab.blocks));
    });
  spec?.tabs?.forEach((tab) => walk(tab.blocks));
  return out;
}

/** What a draft adds or changes, block by block, and how many blocks it removes. */
function draftChanges(current: DashSpec, draft: DashSpec) {
  const before = flatBlocks(current);
  const after = flatBlocks(draft);
  const own = (b: DashBlock) => JSON.stringify({ ...b, blocks: undefined, tabs: b.tabs?.map((tab) => tab.title) });
  const changed = new Set([...after].filter(([key, b]) => !before.has(key) || own(before.get(key)!) !== own(b)).map(([key]) => key));
  const removed = [...before.keys()].filter((key) => !after.has(key)).length;
  return { changed, removed };
}

function defaults(filters: DashFilter[] = []): Record<string, unknown> {
  return Object.fromEntries(filters.map((f) => [f.key, f.default ?? (f.type === "multiselect" ? [] : f.type === "switch" ? false : f.type === "range" ? (f.options?.[0]?.value ?? "24h") : f.type === "select" ? (f.options?.[0]?.value ?? "") : "")]));
}

/** The filter values of a dashboard, kept per browser; the JSON goes with every request for values. */
export function useFilters(key: string, filters: DashFilter[] | undefined) {
  const [values, setValues] = useStored<Record<string, unknown>>(key, {});
  const merged = useMemo(() => ({ ...defaults(filters), ...values }), [filters, values]);
  const json = useDebounced(JSON.stringify(merged), 350);
  return { values: merged, json, set: (k: string, v: unknown) => setValues({ ...values, [k]: v }) };
}

function DashboardPage({ id, onSelect, onNew }: { id: number; onSelect: (id: number) => void; onNew: () => void }) {
  const { t } = useTranslation();
  const { project, isOwner, canWrite } = useShell();
  const qc = useQueryClient();
  const list = useDashboards(project.id);
  const dash = useDashboard(project.id, id);
  const d = dash.data;
  const shownSpec = d?.draft?.spec ?? d?.spec ?? {};
  const filters = useFilters(`plainboard.dashFilters.${id}`, shownSpec.filters);
  const values = useDashValues(project.id, id, filters.json, !!d?.draft);
  const actions = useActions(project.id);
  const [tab, setTab] = useState(0);
  const [ai, setAi] = useState(false);
  const [dialog, setDialog] = useState<"rename" | "versions" | "share" | null>(null);
  const [running, setRunning] = useState<{ action: Action; values?: Record<string, string> }>();
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = window.setInterval(() => tick((n) => n + 1), 30_000); // "2 min ago" moves on
    return () => window.clearInterval(timer);
  }, []);

  const changes = useMemo(() => (d?.draft ? draftChanges(d.spec, d.draft.spec) : { changed: new Set<string>(), removed: 0 }), [d]);
  const sourceValues: Record<string, DashValue> = values.data?.sources ?? {};
  const refresh = (source?: string) => {
    void api.post(`/projects/${project.id}/dashboards/${id}/refresh`, { filters: filters.values, ...(source ? { source } : {}) }).then(() => qc.invalidateQueries({ queryKey: qk.dashValues(project.id, id) }));
  };
  const actionById = new Map(actions.data?.actions.map((a) => [a.id, a]));
  const ctx: DashCtx = {
    spec: shownSpec,
    values: sourceValues,
    changed: changes.changed,
    history: { pid: project.id, id, filters: filters.json },
    runAction: canWrite
      ? (actionId, preset) => {
          const action = actionById.get(actionId);
          if (action) setRunning({ action, values: preset });
        }
      : undefined,
    actionName: actions.data ? (actionId) => actionById.get(actionId)?.name : undefined,
    refresh: canWrite ? refresh : undefined,
  };
  const tabs = shownSpec.tabs ?? [];
  const current = tabs[Math.min(tab, tabs.length - 1)];

  const remove = async () => {
    if (!d || !confirm(t("dash.confirmDelete", { name: d.name }))) return;
    await api.del(`/projects/${project.id}/dashboards/${id}`);
    const next = list.data?.find((x) => x.id !== id);
    await qc.invalidateQueries({ queryKey: qk.dashboards(project.id) });
    if (next) onSelect(next.id);
  };
  const decide = async (what: "apply" | "discard") => {
    const result = await api.post<Dashboard>(`/projects/${project.id}/dashboards/${id}/draft/${what}`);
    qc.setQueryData(qk.dashboard(project.id, id), result);
    void qc.invalidateQueries({ queryKey: qk.dashboards(project.id) });
  };

  const picker = (
    <Select
      value={String(id)}
      aria-label={t("dash.pick")}
      className="!w-auto"
      onChange={(e) => (e.target.value === "new" ? onNew() : onSelect(Number(e.target.value)))}
      trigger={
        <span className="flex min-w-0 items-center gap-1 font-extrabold" data-part="dash-picker">
          <span className="truncate">{d?.name ?? list.data?.find((x) => x.id === id)?.name}</span>
          <ChevronDown className="size-4 shrink-0 text-fg-3" />
        </span>
      }
    >
      {(list.data ?? []).map((x) => (
        <option key={x.id} value={String(x.id)}>
          {x.name}
        </option>
      ))}
      {isOwner && <option value="new">{t("dash.newOption")}</option>}
    </Select>
  );

  return (
    <DashContext.Provider value={ctx}>
      <div className="relative flex min-h-0 flex-1 flex-col">
        <PageHead title={picker}>
          <span className="max-md:hidden">
            <Updated values={sourceValues} spec={shownSpec} onRefresh={canWrite ? () => refresh() : undefined} />
          </span>
          {canWrite && (
            <>
              <Button icon={<Sparkles className="size-3.5" />} onClick={() => setAi(!ai)} aria-expanded={ai} className="max-sm:hidden" data-part="dash-ai-button">
                {t("dash.changeWithAi")}
              </Button>
              <IconButton label={t("dash.changeWithAi")} onClick={() => setAi(!ai)} aria-expanded={ai} className="sm:hidden">
                <Sparkles className="size-4" />
              </IconButton>
            </>
          )}
          <MenuButton
            label={t("dash.more")}
            icon={<MoreHorizontal className="size-4" />}
            items={[
              ...(isOwner ? [{ key: "rename", label: t("dash.rename"), icon: <Pencil className="size-4 text-fg-2" />, run: () => setDialog("rename") }] : []),
              { key: "versions", label: t("dash.versions"), icon: <History className="size-4 text-fg-2" />, run: () => setDialog("versions") },
              ...(isOwner ? [{ key: "share", label: t("dash.share"), icon: <Link2 className="size-4 text-fg-2" />, run: () => setDialog("share") }] : []),
              ...(isOwner ? [{ key: "delete", label: t("dash.delete"), icon: <Trash2 className="size-4 text-fg-2" />, run: remove, divided: true }] : []),
            ]}
          />
        </PageHead>
        {ai && d && <AiPopover dashboard={d} onClose={() => setAi(false)} />}
        <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
          <div className="@container px-4 pt-1 pb-8">
            {!d ? (
              dash.isError ? <ErrorText error={dash.error} /> : <Spinner className="mt-6 size-5" />
            ) : (
              <>
                {d.draft && (
                  <Proposal draft={d.draft} changed={changes.changed.size} removed={changes.removed} onDecide={isOwner ? decide : undefined} />
                )}
                {tabs.length > 1 && <TabStrip titles={tabs.map((x) => x.title)} index={Math.min(tab, tabs.length - 1)} onChange={setTab} className="mt-2" />}
                <div className="mt-3 flex flex-wrap items-center gap-2">
                  <Filters filters={shownSpec.filters ?? []} values={filters.values} onChange={filters.set} />
                  <span className="ml-auto md:hidden">
                    <Updated values={sourceValues} spec={shownSpec} onRefresh={canWrite ? () => refresh() : undefined} short />
                  </span>
                </div>
                <div className="mt-4">
                  {current?.blocks.length ? (
                    <BlockGrid blocks={current.blocks} />
                  ) : (
                    <p className="py-8 text-center text-fg-3">{t("dash.noBlocks")}</p>
                  )}
                </div>
              </>
            )}
          </div>
        </div>
      </div>
      {d && dialog === "rename" && (
        <NameDialog
          title={t("dash.rename")}
          initial={d.name}
          onClose={() => setDialog(null)}
          onSave={async (name) => {
            qc.setQueryData(qk.dashboard(project.id, id), await api.patch<Dashboard>(`/projects/${project.id}/dashboards/${id}`, { name }));
            void qc.invalidateQueries({ queryKey: qk.dashboards(project.id) });
          }}
        />
      )}
      {d && dialog === "versions" && <VersionsDialog dashboard={d} onClose={() => setDialog(null)} />}
      {d && dialog === "share" && <ShareDialog dashboard={d} onClose={() => setDialog(null)} />}
      {running && <RunActionDialog action={running.action} preset={running.values} onClose={() => setRunning(undefined)} />}
    </DashContext.Provider>
  );
}

/** The filters of the whole page: their values reach every source (as FILTER_<KEY> in scripts). */
export function Filters({ filters, values, onChange }: { filters: DashFilter[]; values: Record<string, unknown>; onChange: (key: string, value: unknown) => void }) {
  if (!filters.length) return null;
  return (
    <div className="flex flex-wrap items-center gap-2" data-part="dash-filters">
      {filters.map((f) => {
        const label = f.label || f.key;
        const value = values[f.key];
        const options = f.options ?? [];
        switch (f.type) {
          case "select":
            return (
              <Select key={f.key} value={String(value ?? "")} aria-label={label} className="!w-auto min-w-36" onChange={(e) => onChange(f.key, e.target.value)}>
                {options.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label || o.value}
                  </option>
                ))}
              </Select>
            );
          case "multiselect": {
            const chosen = Array.isArray(value) ? value.map(String) : [];
            return (
              <div key={f.key} role="group" aria-label={label} className="flex flex-wrap items-center gap-1">
                {options.map((o) => {
                  const on = chosen.includes(o.value);
                  return (
                    <Button key={o.value} size="sm" variant="ghost" aria-pressed={on} className={clsx("ring-1 ring-line-2 ring-inset", on && "plate")} onClick={() => onChange(f.key, on ? chosen.filter((v) => v !== o.value) : [...chosen, o.value])}>
                      {o.label || o.value}
                    </Button>
                  );
                })}
              </div>
            );
          }
          case "range": {
            const choices = options.length ? options : ["24h", "7d", "30d"].map((v) => ({ value: v, label: v }));
            return <Segmented key={f.key} aria-label={label} value={String(value ?? choices[0].value)} onChange={(v) => onChange(f.key, v)} options={choices.map((o) => ({ value: o.value, label: o.label || o.value }))} />;
          }
          case "switch":
            return <Toggle key={f.key} checked={value === true || value === "true"} onChange={(v) => onChange(f.key, v)} label={label} />;
          default:
            return <Input key={f.key} value={String(value ?? "")} onChange={(e) => onChange(f.key, e.target.value)} placeholder={label} aria-label={label} className="!w-48" />;
        }
      })}
    </div>
  );
}

/** A proposal of the AI: drawn in place, dashed, until the owner applies or discards it. */
function Proposal({ draft, changed, removed, onDecide }: { draft: NonNullable<Dashboard["draft"]>; changed: number; removed: number; onDecide?: (what: "apply" | "discard") => Promise<void> }) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState<string>();
  const [error, setError] = useState<unknown>();
  const decide = async (what: "apply" | "discard") => {
    setBusy(what);
    setError(undefined);
    try {
      await onDecide?.(what);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(undefined);
    }
  };
  return (
    <div className="mt-3 border-y border-line bg-sunk px-3 py-2" data-part="dash-proposal">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <span className="flex min-w-0 flex-1 items-start gap-2.5">
          <span className="mk mk-you mt-1.5" />
          <span className="min-w-0">
            <span className="font-semibold">{t("dash.proposal", { by: draft.by })}</span>
            <span className="block text-fg-2">{draft.summary}</span>
            <span className="block text-fg-3">
              {t("dash.proposalCount", { count: changed })}
              {removed > 0 && ` · ${t("dash.proposalRemoved", { count: removed })}`} · {timeAgo(draft.at)}
            </span>
          </span>
        </span>
        {onDecide && (
          <span className="flex gap-2 max-sm:w-full">
            <Button className="max-sm:flex-1" loading={busy === "discard"} disabled={!!busy} onClick={() => decide("discard")}>
              {t("dash.discard")}
            </Button>
            <Button variant="primary" className="max-sm:flex-1" loading={busy === "apply"} disabled={!!busy} onClick={() => decide("apply")}>
              {t("dash.apply")}
            </Button>
          </span>
        )}
      </div>
      <ErrorText error={error} />
    </div>
  );
}

/** "Change with AI": the request goes to the project's manager like a chat message about this dashboard. */
function AiPopover({ dashboard, onClose }: { dashboard: Dashboard; onClose: () => void }) {
  const { t } = useTranslation();
  const { agents, openChat, chat } = useShell();
  const manager = agents.find((a) => a.is_manager);
  const [request, setRequest] = useState("");
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<unknown>();
  const suggestions = [t("dash.suggest.block"), t("dash.suggest.explain"), t("dash.suggest.faster"), t("dash.suggest.phone")];
  const send = async () => {
    if (!manager || !request.trim()) return;
    setBusy(true);
    setError(undefined);
    try {
      await api.post(`/agents/${manager.id}/messages`, { text: t("dash.aiMessage", { name: dashboard.name, id: dashboard.id, request: request.trim() }) });
      setSent(true);
      setRequest("");
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="absolute top-12 right-2 left-2 z-20 rounded-sm bg-bg p-3 shadow-lg ring-1 ring-line-2 sm:left-auto sm:w-[28rem]" data-part="dash-ai">
      <div className="mb-2 flex items-center gap-2 rule-b pb-1">
        <h2 className="caps flex-1">{t("dash.changeWithAi")}</h2>
        <IconButton label={t("common.close")} onClick={onClose}>
          <X className="size-4" />
        </IconButton>
      </div>
      {sent ? (
        <div className="space-y-3">
          <p className="text-fg-2">{t("dash.aiSent")}</p>
          <div className="flex justify-end gap-2">
            <Button onClick={() => setSent(false)}>{t("dash.aiMore")}</Button>
            {manager && chat && (
              <Button variant="primary" onClick={() => openChat(manager.id)}>
                {t("dash.openChat")}
              </Button>
            )}
          </div>
        </div>
      ) : (
        <>
          <Textarea
            rows={3}
            value={request}
            autoFocus
            onChange={(e) => setRequest(e.target.value)}
            placeholder={t("dash.aiPlaceholder")}
            aria-label={t("dash.aiPlaceholder")}
            onKeyDown={(e) => (e.metaKey || e.ctrlKey) && e.key === "Enter" && void send()}
          />
          <div className="mt-2 flex flex-wrap gap-1.5">
            {suggestions.map((s) => (
              <Button key={s} size="sm" variant="ghost" className="ring-1 ring-line ring-inset" onClick={() => setRequest(request ? `${request.trimEnd()} ${s}` : s)}>
                {s}
              </Button>
            ))}
          </div>
          <p className="mt-2 text-fg-3">{t("dash.aiHint")}</p>
          <ErrorText error={error} />
          <div className="mt-3 flex justify-end">
            <Button variant="primary" icon={<Send className="size-3.5" />} loading={busy} disabled={!manager || !request.trim()} onClick={send}>
              {t("dash.aiSend")}
            </Button>
          </div>
        </>
      )}
    </div>
  );
}

function NameDialog({ title, initial = "", onClose, onSave }: { title: string; initial?: string; onClose: () => void; onSave: (name: string) => Promise<void> }) {
  const { t } = useTranslation();
  const [name, setName] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const save = async () => {
    if (!name.trim()) return;
    setBusy(true);
    try {
      await onSave(name.trim());
      onClose();
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onClose={onClose}
      width="max-w-md"
      title={title}
      footer={
        <>
          <Button onClick={onClose}>{t("common.cancel")}</Button>
          <Button variant="primary" loading={busy} disabled={!name.trim()} onClick={save}>
            {t("common.save")}
          </Button>
        </>
      }
    >
      <Field label={t("dash.name")} hint={t("dash.nameHint")}>
        <Input value={name} autoFocus onChange={(e) => setName(e.target.value)} onKeyDown={(e) => e.key === "Enter" && void save()} />
      </Field>
      <ErrorText error={error} />
    </Modal>
  );
}

/** Every saved version of the specification, to look at and to bring back. */
function VersionsDialog({ dashboard, onClose }: { dashboard: Dashboard; onClose: () => void }) {
  const { t } = useTranslation();
  const { project, isOwner } = useShell();
  const qc = useQueryClient();
  const versions = useDashVersions(project.id, dashboard.id, true);
  const [open, setOpen] = useState<number>();
  const [spec, setSpec] = useState<{ version: number; spec: DashSpec }>();
  const [error, setError] = useState<unknown>();
  const show = async (version: number) => {
    if (open === version) return setOpen(undefined);
    setOpen(version);
    setSpec(undefined);
    try {
      setSpec(await api.get<{ version: number; spec: DashSpec }>(`/projects/${project.id}/dashboards/${dashboard.id}/versions/${version}`));
    } catch (e) {
      setError(e);
    }
  };
  const restore = async (version: number) => {
    if (!confirm(t("dash.confirmRestore", { version }))) return;
    try {
      qc.setQueryData(qk.dashboard(project.id, dashboard.id), await api.post<Dashboard>(`/projects/${project.id}/dashboards/${dashboard.id}/versions/${version}/restore`));
      void qc.invalidateQueries({ queryKey: qk.dashVersions(project.id, dashboard.id) });
      onClose();
    } catch (e) {
      setError(e);
    }
  };
  return (
    <Modal open onClose={onClose} title={t("dash.versionsOf", { name: dashboard.name })} footer={<Button onClick={onClose}>{t("common.close")}</Button>}>
      <p className="mb-3 text-fg-2">{t("dash.versionsHint")}</p>
      <ErrorText error={error} />
      {versions.isLoading ? (
        <Spinner className="size-5" />
      ) : (
        <ul className="divide-y divide-line border-t-2 border-b border-t-fg border-b-line" data-part="dash-versions">
          {[...(versions.data ?? [])].sort((a, b) => b.version - a.version).map((v) => (
            <li key={v.version} className="py-2">
              <div className="flex items-center gap-3">
                <button type="button" className="min-w-0 flex-1 text-left" onClick={() => show(v.version)} aria-expanded={open === v.version}>
                  <span className="font-medium">{t("dash.version", { version: v.version })}</span>
                  {v.version === dashboard.version && <span className="ml-2 text-fg-3">{t("dash.currentVersion")}</span>}
                  <span className="block text-fg-2">{v.summary}</span>
                  <span className="block text-fg-3" title={exactTime(v.at)}>
                    {v.by} · {timeAgo(v.at)}
                  </span>
                </button>
                {isOwner && v.version !== dashboard.version && (
                  <Button size="sm" onClick={() => restore(v.version)}>
                    {t("dash.restore")}
                  </Button>
                )}
              </div>
              {open === v.version && (spec?.version === v.version ? <CodeBlock text={JSON.stringify(spec.spec, null, 2)}>{JSON.stringify(spec.spec, null, 2)}</CodeBlock> : <Spinner className="mt-2 size-4" />)}
            </li>
          ))}
        </ul>
      )}
    </Modal>
  );
}

/** A read-only link for people without an account: values from the cache, no actions, no scripts started. */
function ShareDialog({ dashboard, onClose }: { dashboard: Dashboard; onClose: () => void }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const qc = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const link = dashboard.share_token ? `${window.location.origin}/d/${dashboard.share_token}` : null;
  const change = async (on: boolean) => {
    setBusy(true);
    setError(undefined);
    try {
      if (on) await api.post(`/projects/${project.id}/dashboards/${dashboard.id}/share`);
      else await api.del(`/projects/${project.id}/dashboards/${dashboard.id}/share`);
      await qc.invalidateQueries({ queryKey: qk.dashboard(project.id, dashboard.id) });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal open onClose={onClose} width="max-w-lg" title={t("dash.share")} footer={<Button onClick={onClose}>{t("common.close")}</Button>}>
      <p className="mb-3 text-fg-2">{t("dash.shareHint")}</p>
      {link ? (
        <div className="space-y-3">
          <div className="flex items-center gap-2">
            <Input readOnly value={link} onFocus={(e) => e.target.select()} aria-label={t("dash.share")} />
            <CopyButton text={link} />
          </div>
          <Button loading={busy} onClick={() => change(false)}>
            {t("dash.stopSharing")}
          </Button>
        </div>
      ) : (
        <Button variant="primary" icon={<Link2 className="size-3.5" />} loading={busy} onClick={() => change(true)}>
          {t("dash.createLink")}
        </Button>
      )}
      <ErrorText error={error} />
    </Modal>
  );
}
