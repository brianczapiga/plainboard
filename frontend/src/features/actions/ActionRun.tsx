import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Play, Square } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useActions } from "../../api/queries";
import type { Action, ActionOutputData, ActionRun, ActionRunStatus } from "../../api/types";
import { Badge, Button, ErrorText, Field, Input, Modal, Select, Toggle } from "../../components/ui";
import { useShell } from "../layout/shell-context";

const TONE: Record<ActionRunStatus, "sky" | "green" | "red" | "zinc"> = { running: "sky", succeeded: "green", failed: "red", lost: "red", stopped: "zinc" };

export function RunStatus({ status }: { status: ActionRunStatus }) {
  const { t } = useTranslation();
  return <Badge tone={TONE[status] ?? "zinc"}>{t(`actions.status.${status}`)}</Badge>;
}

/** What a run has written so far, live while it runs. */
export function RunOutput({ run }: { run: ActionRun }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const running = run.status === "running";
  const output = useQuery({
    queryKey: ["actionOutput", project.id, run.id, run.status],
    queryFn: () => api.get<ActionOutputData>(`/projects/${project.id}/actions/runs/${run.id}/output`),
    refetchInterval: running ? 2000 : false,
  });
  const ref = useRef<HTMLPreElement>(null);
  const text = output.data?.text ?? run.output;
  useEffect(() => {
    const el = ref.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [text]);
  return (
    <pre ref={ref} data-part="action-output" className="scroll-thin max-h-80 overflow-auto rounded-sm bg-sunk p-2 font-mono text-xs whitespace-pre-wrap">
      {text || t(running ? "actions.noOutputYet" : "actions.noOutput")}
    </pre>
  );
}

export function StopRun({ run }: { run: ActionRun }) {
  const { t } = useTranslation();
  const { project, canWrite } = useShell();
  const qc = useQueryClient();
  if (!canWrite || run.status !== "running") return null;
  return (
    <Button
      size="sm"
      variant="ghost"
      icon={<Square className="size-3.5" />}
      onClick={async () => {
        await api.post(`/projects/${project.id}/actions/runs/${run.id}/stop`);
        qc.invalidateQueries({ queryKey: qk.actions(project.id) });
      }}
    >
      {t("actions.stop")}
    </Button>
  );
}

/** Asks for the action's options, starts it and then shows its run live. */
export function RunActionDialog({ action, onClose, preset }: { action: Action; onClose: () => void; preset?: Record<string, string> }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const qc = useQueryClient();
  const actions = useActions(project.id);
  const [values, setValues] = useState<Record<string, string>>(() => Object.fromEntries(action.options.map((o) => [o.key, preset?.[o.key] ?? (o.default || (o.type === "choice" ? (o.choices[0] ?? "") : o.type === "switch" ? "false" : ""))])));
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [runId, setRunId] = useState<number>();
  const run = runId ? actions.data?.runs.find((r) => r.id === runId) : undefined;
  const set = (key: string, value: string) => setValues((v) => ({ ...v, [key]: value }));

  const start = async () => {
    setError(null);
    setBusy(true);
    try {
      const started = await api.post<ActionRun>(`/projects/${project.id}/actions/${action.id}/run`, { values });
      qc.setQueryData(qk.actions(project.id), (old: typeof actions.data) => (old ? { ...old, runs: [started, ...old.runs.filter((r) => r.id !== started.id)] } : old));
      setRunId(started.id);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onClose={onClose}
      width="max-w-lg"
      title={action.name}
      footer={
        runId ? (
          <>
            {run && <StopRun run={run} />}
            <Button onClick={onClose}>{t("common.close")}</Button>
          </>
        ) : (
          <>
            <Button onClick={onClose}>{t("common.cancel")}</Button>
            <Button variant="primary" icon={<Play className="size-4" />} loading={busy} onClick={start}>
              {t("actions.run")}
            </Button>
          </>
        )
      }
    >
      {runId ? (
        <div className="space-y-2" data-part="action-run">
          <div className="flex items-center gap-2">
            {run && <RunStatus status={run.status} />}
            <span className="text-fg-3">{t("actions.runNumber", { id: runId })}</span>
          </div>
          {run && <RunOutput run={run} />}
        </div>
      ) : (
        <div className="space-y-4">
          {action.description && <p className="text-fg-2">{action.description}</p>}
          {action.options.map((o) => (
            <OptionField key={o.key} option={o} value={values[o.key] ?? ""} onChange={(v) => set(o.key, v)} />
          ))}
          <Field label={t("actions.command")} group>
            <pre className="scroll-thin max-h-40 overflow-auto rounded-sm bg-sunk p-2 font-mono text-xs whitespace-pre-wrap">{action.command}</pre>
          </Field>
          <ErrorText error={error} />
        </div>
      )}
    </Modal>
  );
}

function OptionField({ option, value, onChange }: { option: Action["options"][number]; value: string; onChange: (v: string) => void }) {
  const label = option.label || option.key;
  if (option.type === "switch") return <Toggle checked={value === "true"} onChange={(v) => onChange(v ? "true" : "false")} label={label} />;
  return (
    <Field label={label} hint={<code className="text-xs">${option.key}</code>}>
      {option.type === "choice" ? (
        <Select value={value} onChange={(e) => onChange(e.target.value)}>
          {option.choices.map((c) => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </Select>
      ) : (
        <Input value={value} onChange={(e) => onChange(e.target.value)} />
      )}
    </Field>
  );
}

/** `[Label](action:ID)` in a chat message: a button that runs the action. */
export function ActionButton({ id, children }: { id: number; children: ReactNode }) {
  const { t } = useTranslation();
  const { project, canWrite } = useShell();
  const actions = useActions(project.id);
  const [open, setOpen] = useState(false);
  const action = actions.data?.actions.find((a) => a.id === id);
  if (actions.data && !action) return <span className="text-fg-3 line-through" title={t("actions.missing")}>{children}</span>;
  return (
    <>
      <Button
        size="sm"
        data-part="action-button"
        className="mx-0.5 align-middle"
        icon={<Play className="size-3.5" />}
        disabled={!action || !canWrite}
        title={canWrite ? action?.description : t("actions.viewerHint")}
        onClick={(e) => {
          e.stopPropagation();
          setOpen(true);
        }}
      >
        {children}
      </Button>
      {open && action && <RunActionDialog action={action} onClose={() => setOpen(false)} />}
    </>
  );
}
