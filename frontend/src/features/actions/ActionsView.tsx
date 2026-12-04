import { useQueryClient } from "@tanstack/react-query";
import { ChevronRight, FolderGit2, Play, Trash2, Zap } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useActions } from "../../api/queries";
import type { Action, ActionRun } from "../../api/types";
import { Badge, Button, EmptyState, IconButton, PageHead, Spinner } from "../../components/ui";
import { formatDateTime, timeAgo } from "../../lib/format";
import { useShell } from "../layout/shell-context";
import { RunActionDialog, RunOutput, RunStatus, StopRun } from "./ActionRun";

/** Actions (#213): scripts agents saved, run by a click, with their latest runs live. */
export function ActionsView() {
  const { t } = useTranslation();
  const { project } = useShell();
  const actions = useActions(project.id);
  const [running, setRunning] = useState<Action>();
  const byId = new Map(actions.data?.actions.map((a) => [a.id, a]));

  return (
    <div className="flex h-full flex-col">
      <PageHead title={t("actions.title")} />
      <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
        <div className="max-w-5xl px-4 pt-3 pb-6">
          <p className="mb-4 text-fg-2">{t("actions.subtitle")}</p>
          {actions.isLoading ? (
            <Spinner className="size-5" />
          ) : !actions.data?.actions.length ? (
            <EmptyState icon={<Zap className="size-10" />} title={t("actions.empty")}>
              {t("actions.emptyHint")}
            </EmptyState>
          ) : (
            <ul className="divide-y divide-line border-t-2 border-b border-t-fg border-b-line" data-part="action-list">
              {actions.data.actions.map((a) => (
                <ActionItem key={a.id} action={a} byId={byId} onRun={() => setRunning(a)} />
              ))}
            </ul>
          )}
          {!!actions.data?.runs.length && (
            <>
              <h2 className="mt-8 mb-2 font-extrabold">{t("actions.runs")}</h2>
              <ul className="divide-y divide-line border-t-2 border-b border-t-fg border-b-line" data-part="action-runs">
                {actions.data.runs.map((r) => (
                  <RunItem key={r.id} run={r} action={byId.get(r.action_id)} />
                ))}
              </ul>
            </>
          )}
        </div>
      </div>
      {running && <RunActionDialog action={running} onClose={() => setRunning(undefined)} />}
    </div>
  );
}

function ActionItem({ action, byId, onRun }: { action: Action; byId: Map<number, Action>; onRun: () => void }) {
  const { t } = useTranslation();
  const { project, canWrite, agentById } = useShell();
  const qc = useQueryClient();
  const agent = agentById(action.agent_id);
  const remove = async () => {
    if (!confirm(t("actions.confirmDelete", { name: action.name }))) return;
    await api.del(`/projects/${project.id}/actions/${action.id}`);
    qc.invalidateQueries({ queryKey: qk.actions(project.id) });
  };
  return (
    <li className="px-4 py-3" data-part="action">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2 font-medium">
            <span>{action.name}</span>
            {action.repository && (
              <Badge>
                <FolderGit2 className="mr-1 inline size-3" />
                {action.repository}
              </Badge>
            )}
          </div>
          {action.description && <p className="mt-0.5 text-fg-2">{action.description}</p>}
          <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-fg-3">
            {agent && <span>{t("actions.workspaceOf", { name: agent.name })}</span>}
            {action.options.length > 0 && <span>{t("actions.options", { list: action.options.map((o) => o.label || o.key).join(", ") })}</span>}
            {action.next_ids.length > 0 && <span>{t("actions.then", { list: action.next_ids.map((id) => byId.get(id)?.name ?? `#${id}`).join(", ") })}</span>}
          </div>
          <details className="group mt-1.5">
            <summary className="flex cursor-pointer list-none items-center gap-1 text-fg-3 hover:text-fg">
              <ChevronRight className="size-3.5 transition-transform group-open:rotate-90" />
              {t("actions.commandAndHistory")}
            </summary>
            <pre className="scroll-thin mt-1 max-h-60 overflow-auto rounded-sm bg-sunk p-2 font-mono text-xs whitespace-pre-wrap">{action.command}</pre>
            <ul className="mt-2 space-y-1 text-fg-3" data-part="action-history">
              {[...action.changes].reverse().map((c, i) => (
                <li key={i}>
                  {formatDateTime(c.at)} · {t(`actions.change.${c.what}`, { by: c.by || "?", fields: (c.fields ?? []).join(", ") })}
                  {c.before !== undefined && (
                    <details className="ml-4">
                      <summary className="cursor-pointer">{t("actions.before")}</summary>
                      <pre className="scroll-thin max-h-40 overflow-auto rounded-sm bg-sunk p-2 font-mono text-xs whitespace-pre-wrap">{c.before}</pre>
                    </details>
                  )}
                </li>
              ))}
            </ul>
          </details>
        </div>
        {canWrite && (
          <>
            <Button variant="primary" size="sm" icon={<Play className="size-3.5" />} onClick={onRun}>
              {t("actions.run")}
            </Button>
            <IconButton label={t("common.delete")} onClick={remove}>
              <Trash2 className="size-4" />
            </IconButton>
          </>
        )}
      </div>
    </li>
  );
}

function RunItem({ run, action }: { run: ActionRun; action?: Action }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(run.status === "running");
  const values = Object.entries(run.values);
  return (
    <li className="px-4 py-2" data-part="action-run">
      <div className="flex items-center gap-3">
        <button type="button" className="flex min-w-0 flex-1 items-center gap-2 text-left" onClick={() => setOpen(!open)} aria-expanded={open}>
          <ChevronRight className={`size-3.5 shrink-0 text-fg-3 transition-transform ${open ? "rotate-90" : ""}`} />
          <RunStatus status={run.status} />
          <span className="truncate font-medium">{action?.name ?? t("actions.deleted")}</span>
          <span className="truncate text-fg-3">
            {run.started_by} · {timeAgo(run.created_at)}
            {run.after_run_id ? ` · ${t("actions.chained", { id: run.after_run_id })}` : ""}
          </span>
        </button>
        <StopRun run={run} />
      </div>
      {open && (
        <div className="mt-2 ml-5 space-y-2">
          {values.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {values.map(([k, v]) => (
                <Badge key={k} className="font-mono">
                  {k}={v}
                </Badge>
              ))}
            </div>
          )}
          <RunOutput run={run} />
          {run.exit_code !== null && <p className="text-fg-3">{t("actions.exitCode", { code: run.exit_code })}</p>}
        </div>
      )}
    </li>
  );
}
