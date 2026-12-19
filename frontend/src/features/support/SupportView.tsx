import { useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ChevronLeft, Headset, KeyRound, Plus, Trash2 } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useMeta, useSupportAgents, useSupportRequests } from "../../api/queries";
import type { SupportAgent, SupportPermissions, SupportRequest } from "../../api/types";
import { CodeBlock, CopyButton } from "../../components/Markdown";
import { SaveRow, SavedAtOnce, SettingsLayout, type SettingsSection } from "../../components/SettingsLayout";
import { Badge, Button, EmptyState, ErrorText, Field, IconButton, Input, Modal, PageHead, Select, Spinner, Textarea, Toggle } from "../../components/ui";
import { formatCost, timeAgo } from "../../lib/format";
import { useStored } from "../../lib/hooks";
import { ModelSelect } from "../team/AgentEditor";
import { useShell } from "../layout/shell-context";

const PERMISSIONS: (keyof SupportPermissions)[] = ["code", "tickets", "search", "notes", "ask_manager"];
const PROVIDER = "claude_code";

function Code({ text }: { text: string }) {
  return (
    <div className="prose-chat">
      <CodeBlock alwaysCopy text={text}>
        <code>{text}</code>
      </CodeBlock>
    </div>
  );
}

/** Support agents (#253): agents that answer questions from outside over their own key, set up apart from the team. */
export function SupportView() {
  const { t } = useTranslation();
  const { project } = useShell();
  const list = useSupportAgents(project.id);
  const [openId, setOpenId] = useState<number | null>(null);
  const [creating, setCreating] = useState(false);
  /** A key just made: shown once, on the page of its agent. */
  const [fresh, setFresh] = useState<{ id: number; key: string } | null>(null);
  const [section, setSection] = useStored<string>("plainboard.supportSection", "general");
  const open = list.data?.find((a) => a.id === openId);

  if (open)
    return (
      <SupportAgentPage
        key={open.id}
        agent={open}
        section={section}
        onSection={setSection}
        freshKey={fresh?.id === open.id ? fresh.key : null}
        onKey={(key) => setFresh(key === null ? null : { id: open.id, key })}
        onBack={() => {
          setOpenId(null);
          setFresh(null);
        }}
      />
    );

  return (
    <div className="flex h-full flex-col">
      <PageHead title={t("support.title")}>
        <Button variant="primary" icon={<Plus className="size-4" />} onClick={() => setCreating(true)}>
          {t("support.add")}
        </Button>
      </PageHead>
      <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
        <div className="max-w-5xl px-4 pt-3 pb-6">
          <p className="mb-4 text-fg-2">{t("support.subtitle")}</p>
          {list.isLoading ? (
            <Spinner />
          ) : list.error ? (
            <ErrorText error={list.error} />
          ) : !list.data?.length ? (
            <EmptyState icon={<Headset className="size-10" />} title={t("support.none")}>
              <p>{t("support.noneHint")}</p>
            </EmptyState>
          ) : (
            <div className="rule-t">
              {list.data.map((a) => {
                const given = PERMISSIONS.filter((p) => a.permissions[p]);
                return (
                  <article
                    key={a.id}
                    data-part="support-agent"
                    onClick={() => setOpenId(a.id)}
                    className="grid cursor-pointer grid-cols-[9px_minmax(0,1fr)] gap-x-2.5 gap-y-1.5 border-b border-line py-3 hover:bg-sunk sm:grid-cols-[9px_minmax(0,14rem)_minmax(0,1fr)_auto]"
                  >
                    <span className={clsx("mk mt-1.5", a.enabled && a.key_hint && "mk-run")} aria-hidden />
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <h2 className="truncate font-extrabold">{a.name}</h2>
                        {!a.enabled && <Badge tone="red">{t("support.disabled")}</Badge>}
                      </div>
                      <p className="truncate text-fg-3">{a.model || t("support.defaultModel")}</p>
                    </div>
                    <div className="col-start-2 flex min-w-0 flex-wrap items-center gap-1.5 sm:col-start-auto">
                      {given.length ? given.map((p) => <Badge key={p}>{t(`support.perm.${p}`)}</Badge>) : <span className="text-fg-3">{t("support.noPermissions")}</span>}
                    </div>
                    <div className="col-start-2 text-fg-3 sm:col-start-auto sm:text-right">
                      <p className="whitespace-nowrap">{a.key_hint ? t("support.keyHint", { hint: a.key_hint }) : t("support.noKey")}</p>
                      <p className="whitespace-nowrap">{a.last_used_at ? t("support.lastUsed", { when: timeAgo(a.last_used_at) }) : t("support.neverUsed")}</p>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </div>
      </div>
      {creating && (
        <CreateDialog
          onClose={() => setCreating(false)}
          onCreated={(agent, key) => {
            setCreating(false);
            setOpenId(agent.id);
            if (key) setFresh({ id: agent.id, key });
            setSection(key ? "access" : "general");
          }}
        />
      )}
    </div>
  );
}

function CreateDialog({ onClose, onCreated }: { onClose: () => void; onCreated: (agent: SupportAgent, key: string | null) => void }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const qc = useQueryClient();
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const create = async () => {
    setBusy(true);
    setError(null);
    try {
      const made = await api.post<SupportAgent & { key?: string }>(`/projects/${project.id}/support-agents`, { name: name.trim(), provider: PROVIDER });
      await qc.invalidateQueries({ queryKey: qk.supportAgents(project.id) });
      onCreated(made, made.key ?? null);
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
      title={t("support.add")}
      width="max-w-md"
      footer={
        <>
          {!!error && (
            <div className="w-full">
              <ErrorText error={error} />
            </div>
          )}
          <Button onClick={onClose}>{t("common.cancel")}</Button>
          <Button variant="primary" loading={busy} disabled={!name.trim()} onClick={create}>
            {t("support.create")}
          </Button>
        </>
      }
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (name.trim()) void create();
        }}
      >
        <Field label={t("support.name")} hint={t("support.createHint")}>
          <Input autoFocus value={name} placeholder={t("support.namePlaceholder")} onChange={(e) => setName(e.target.value)} />
        </Field>
      </form>
    </Modal>
  );
}

function SupportAgentPage({
  agent,
  section,
  onSection,
  freshKey,
  onKey,
  onBack,
}: {
  agent: SupportAgent;
  section: string;
  onSection: (id: string) => void;
  freshKey: string | null;
  onKey: (key: string | null) => void;
  onBack: () => void;
}) {
  const { t } = useTranslation();
  const { project } = useShell();
  const qc = useQueryClient();
  const path = `/projects/${project.id}/support-agents/${agent.id}`;
  const patch = async (body: Partial<SupportAgent>) => {
    const saved = await api.patch<SupportAgent>(path, body);
    qc.setQueryData<SupportAgent[]>(qk.supportAgents(project.id), (list) => list?.map((a) => (a.id === saved.id ? saved : a)));
  };
  const remove = async () => {
    if (!confirm(t("support.confirmDelete", { name: agent.name }))) return;
    await api.del(path);
    await qc.invalidateQueries({ queryKey: qk.supportAgents(project.id) });
    onBack();
  };

  const sections: SettingsSection[] = [
    { id: "general", label: t("support.section.general"), description: t("support.section.generalHint"), content: <GeneralForm agent={agent} onSave={patch} onDelete={remove} /> },
    { id: "notes", label: t("support.section.notes"), description: t("support.section.notesHint"), content: <NotesForm agent={agent} onSave={patch} /> },
    { id: "permissions", label: t("support.section.permissions"), description: t("support.section.permissionsHint"), content: <PermissionsForm agent={agent} onSave={patch} /> },
    {
      id: "access",
      label: t("support.section.access"),
      description: t("support.section.accessHint"),
      content: <AccessForm agent={agent} path={path} freshKey={freshKey} onKey={onKey} onSave={patch} />,
    },
    { id: "requests", label: t("support.section.requests"), description: t("support.section.requestsHint"), content: <Requests agent={agent} /> },
  ];

  return (
    <div className="flex h-full flex-col">
      <PageHead
        title={
          <span className="flex min-w-0 items-center gap-1">
            <IconButton label={t("support.back")} onClick={onBack} className="-ml-2">
              <ChevronLeft className="size-4" />
            </IconButton>
            <span className="truncate">{agent.name}</span>
          </span>
        }
      />
      <SettingsLayout label={agent.name} sections={sections} current={section} onChange={onSection} />
    </div>
  );
}

type Save = (body: Partial<SupportAgent>) => Promise<void>;

function GeneralForm({ agent, onSave, onDelete }: { agent: SupportAgent; onSave: Save; onDelete: () => Promise<void> }) {
  const { t } = useTranslation();
  const meta = useMeta();
  const provider = meta.data?.providers.find((p) => p.name === (agent.provider || PROVIDER));
  const initial = useMemo(
    () => ({
      name: agent.name,
      model: agent.model ?? "",
      effort: agent.effort ?? "",
      instructions: agent.instructions,
      enabled: agent.enabled,
      only_relevant: agent.only_relevant,
      context_tokens: agent.context_tokens,
      idle_minutes: agent.idle_minutes,
      batch_seconds: agent.batch_seconds,
    }),
    [agent],
  );
  const [form, setForm] = useState(initial);
  const set = (p: Partial<typeof form>) => setForm((f) => ({ ...f, ...p }));
  const dirty = JSON.stringify(form) !== JSON.stringify(initial);
  const [error, setError] = useState<unknown>(null);
  return (
    <>
      <Field label={t("support.name")}>
        <Input value={form.name} onChange={(e) => set({ name: e.target.value })} />
      </Field>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field group label={t("support.model")} hint={t("support.modelHint")}>
          <ModelSelect provider={provider} value={form.model} defaultLabel={t("support.defaultModel")} onChange={(model) => set({ model })} />
        </Field>
        <Field label={t("support.effort")} hint={t("support.effortHint")}>
          <Select value={form.effort} onChange={(e) => set({ effort: e.target.value })}>
            <option value="">{t("team.effortDefault")}</option>
            {(provider?.efforts ?? []).map((e) => (
              <option key={e} value={e}>
                {e}
              </option>
            ))}
          </Select>
        </Field>
      </div>
      <Field label={t("support.instructions")} hint={t("support.instructionsHint")}>
        <Textarea rows={6} value={form.instructions} placeholder={t("support.instructionsPlaceholder")} onChange={(e) => set({ instructions: e.target.value })} className="font-mono" />
      </Field>
      <div className="space-y-1">
        <Toggle checked={form.enabled} onChange={(enabled) => set({ enabled })} label={t("support.enabled")} />
        <p className="text-fg-3">{t("support.enabledHint")}</p>
      </div>
      <div className="space-y-1">
        <Toggle checked={form.only_relevant} onChange={(only_relevant) => set({ only_relevant })} label={t("support.onlyRelevant")} />
        <p className="text-fg-3">{t("support.onlyRelevantHint")}</p>
      </div>
      <h3 className="caps rule-b pt-2 pb-1.5">{t("support.longConversations")}</h3>
      <div className="grid gap-4 sm:grid-cols-3">
        <Field label={t("support.contextTokens")} hint={t("support.contextTokensHint")}>
          <Input type="number" min={5000} step={1000} value={form.context_tokens} onChange={(e) => set({ context_tokens: Number(e.target.value) })} />
        </Field>
        <Field label={t("support.idleMinutes")} hint={t("support.idleMinutesHint")}>
          <Input type="number" min={1} value={form.idle_minutes} onChange={(e) => set({ idle_minutes: Number(e.target.value) })} />
        </Field>
        <Field label={t("support.batchSeconds")} hint={t("support.batchSecondsHint")}>
          <Input type="number" min={0} max={300} value={form.batch_seconds} onChange={(e) => set({ batch_seconds: Number(e.target.value) })} />
        </Field>
      </div>
      <SaveRow
        dirty={dirty && !!form.name.trim()}
        onSave={() => onSave({ ...form, name: form.name.trim(), model: form.model || null, effort: form.effort || null })}
      >
        <Button variant="danger" icon={<Trash2 className="size-3.5" />} onClick={() => onDelete().catch(setError)}>
          {t("common.delete")}
        </Button>
      </SaveRow>
      <ErrorText error={error} />
    </>
  );
}

function NotesForm({ agent, onSave }: { agent: SupportAgent; onSave: Save }) {
  const { t } = useTranslation();
  const [notes, setNotes] = useState(agent.notes);
  useEffect(() => setNotes(agent.notes), [agent.notes]);
  const kept = notes.map((n) => n.trim()).filter(Boolean);
  const dirty = JSON.stringify(kept) !== JSON.stringify(agent.notes);
  return (
    <>
      {notes.length === 0 && <p className="text-fg-3">{t("support.noNotes")}</p>}
      <ul className="rule-t">
        {notes.map((note, i) => (
          <li key={i} className="flex items-start gap-2 border-b border-line py-2">
            <Textarea
              rows={2}
              maxLength={1000}
              value={note}
              aria-label={t("support.noteLabel", { n: i + 1 })}
              placeholder={t("support.notePlaceholder")}
              onChange={(e) => setNotes(notes.map((n, j) => (j === i ? e.target.value : n)))}
            />
            <IconButton label={t("common.remove")} onClick={() => setNotes(notes.filter((_, j) => j !== i))}>
              <Trash2 className="size-3.5" />
            </IconButton>
          </li>
        ))}
      </ul>
      <Button size="sm" icon={<Plus className="size-3.5" />} disabled={notes.length >= 50} onClick={() => setNotes([...notes, ""])}>
        {t("support.addNote")}
      </Button>
      <SaveRow dirty={dirty} onSave={() => onSave({ notes: kept })} />
    </>
  );
}

function PermissionsForm({ agent, onSave }: { agent: SupportAgent; onSave: Save }) {
  const { t } = useTranslation();
  return (
    <>
      <ul className="rule-t">
        {PERMISSIONS.map((p) => (
          <li key={p} data-part="support-permission" className="space-y-1 border-b border-line py-3">
            <Toggle checked={agent.permissions[p]} onChange={(v) => onSave({ permissions: { ...agent.permissions, [p]: v } })} label={t(`support.perm.${p}`)} />
            <p className="pl-11 text-fg-3">{t(`support.permHint.${p}`)}</p>
          </li>
        ))}
      </ul>
      <p className="text-fg-3">{t("support.permissionsWho")}</p>
      <SavedAtOnce />
    </>
  );
}

function AccessForm({
  agent,
  path,
  freshKey,
  onKey,
  onSave,
}: {
  agent: SupportAgent;
  path: string;
  freshKey: string | null;
  onKey: (key: string | null) => void;
  onSave: Save;
}) {
  const { t } = useTranslation();
  const { project } = useShell();
  const qc = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const initial = useMemo(
    () => ({
      rate_per_minute: agent.rate_per_minute,
      rate_per_day: agent.rate_per_day,
      messages_per_day: agent.messages_per_day,
      keep_days: agent.keep_days,
      webhook_url: agent.webhook_url,
    }),
    [agent],
  );
  const [form, setForm] = useState(initial);
  const set = (p: Partial<typeof form>) => setForm((f) => ({ ...f, ...p }));
  const dirty = JSON.stringify(form) !== JSON.stringify(initial);

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
      await qc.invalidateQueries({ queryKey: qk.supportAgents(project.id) });
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const newKey = () =>
    (!agent.key_hint || confirm(t("support.confirmNewKey"))) &&
    run(async () => onKey((await api.post<{ key: string }>(`${path}/key`, {})).key));
  const revoke = () =>
    confirm(t("support.confirmRevoke")) &&
    run(async () => {
      await api.del(`${path}/key`);
      onKey(null);
    });

  const url = `${window.location.origin}/api/v1/support`;
  const key = freshKey ?? "<key>";
  const curl = `curl -X POST ${url}/messages \\
  -H "Authorization: Bearer ${key}" \\
  -H "Content-Type: application/json" \\
  -d '{"conversation": "thread-123", "wait": 30, "messages": [
        {"id": "1001", "author": "ann", "at": "2026-12-18T14:03:00Z", "text": "How do I install it?"}]}'`;
  const python = `import requests

URL = "${url}"
HEADERS = {"Authorization": "Bearer ${key}"}
posted = set()  # messages close together share one request: post its answer once

def read(conversation, message, answer=True):
    """message: {"id", "author", "at", "text"}. answer=False only reads it along (no turn)."""
    body = {"conversation": conversation, "messages": [message], "answer": answer, "wait": 30}
    r = requests.post(f"{URL}/messages", headers=HEADERS, json=body).json()["request"]
    while r and r["status"] in ("queued", "working", "asking_manager"):
        r = requests.get(f"{URL}/requests/{r['id']}?wait=30", headers=HEADERS).json()
    if r and r["status"] == "answered" and r["id"] not in posted:  # not: no_reply, failed, cancelled
        posted.add(r["id"])
        return r["answer"], r["reply_to"]  # reply_to: the message's id it answers

# e.g. in a Discord bot: read every message along (a thread is a conversation of its own)
# and reply to the message the answer refers to
# @client.event
# async def on_message(message):
#     own = message.author == client.user  # its own posts: context only
#     msg = {"id": str(message.id), "author": message.author.display_name,
#            "at": message.created_at.isoformat(), "text": message.content}
#     result = await asyncio.to_thread(read, f"discord-{message.channel.id}", msg, not own)
#     if result:
#         answer, reply_to = result
#         target = await message.channel.fetch_message(int(reply_to)) if reply_to else message
#         await target.reply(answer)`;

  return (
    <>
      <Field group label={t("support.key")} hint={t("support.keyExplain")}>
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <span className={clsx("mr-auto", !agent.key_hint && "text-fg-3")}>
            {agent.key_hint ? (
              <>
                <span className="font-mono">••••{agent.key_hint}</span>
                <span className="text-fg-3">
                  {" · "}
                  {t("support.keyCreated", { when: timeAgo(agent.key_created_at) })}
                  {" · "}
                  {agent.last_used_at ? t("support.lastUsed", { when: timeAgo(agent.last_used_at) }) : t("support.neverUsed")}
                </span>
              </>
            ) : (
              t("support.noKey")
            )}
          </span>
          <Button size="sm" icon={<KeyRound className="size-3.5" />} loading={busy} onClick={newKey}>
            {agent.key_hint ? t("support.newKey") : t("support.makeKey")}
          </Button>
          {agent.key_hint && (
            <Button size="sm" variant="danger" disabled={busy} onClick={revoke}>
              {t("support.revoke")}
            </Button>
          )}
        </div>
      </Field>
      <ErrorText error={error} />
      {freshKey && (
        <div className="space-y-1 rounded-sm bg-you-bg p-3">
          <p className="text-you-fg">{t("support.copyKey")}</p>
          <div className="flex items-center gap-1">
            <Input readOnly value={freshKey} onFocus={(e) => e.target.select()} className="font-mono" />
            <CopyButton text={freshKey} className="size-8 touch:size-11" />
          </div>
        </div>
      )}
      <div className="space-y-2">
        <h3 className="font-semibold">{t("support.example")}</h3>
        <p className="text-fg-2">{t("support.exampleHint")}</p>
        <Code text={curl} />
        <p className="text-fg-2">{t("support.exampleBot")}</p>
        <Code text={python} />
        <p className="text-fg-3">{t("support.exampleStatus")}</p>
      </div>

      <h3 className="caps rule-b pt-2 pb-1.5">{t("support.limits")}</h3>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label={t("support.perMinute")} hint={t("support.perMinuteHint")}>
          <Input type="number" min={1} value={form.rate_per_minute} onChange={(e) => set({ rate_per_minute: Number(e.target.value) })} />
        </Field>
        <Field label={t("support.perDay")} hint={t("support.perDayHint")}>
          <Input type="number" min={1} value={form.rate_per_day} onChange={(e) => set({ rate_per_day: Number(e.target.value) })} />
        </Field>
        <Field label={t("support.messagesPerDay")} hint={t("support.messagesPerDayHint")}>
          <Input type="number" min={1} value={form.messages_per_day} onChange={(e) => set({ messages_per_day: Number(e.target.value) })} />
        </Field>
        <Field label={t("support.keepDays")} hint={t("support.keepDaysHint")}>
          <Input type="number" min={1} value={form.keep_days} onChange={(e) => set({ keep_days: Number(e.target.value) })} />
        </Field>
      </div>
      <Field label={t("support.webhook")} hint={t("support.webhookHint")}>
        <Input type="url" value={form.webhook_url} placeholder="https://bot.example.com/plainboard" onChange={(e) => set({ webhook_url: e.target.value.trim() })} />
      </Field>
      {agent.webhook_url && agent.webhook_secret && (
        <Field group label={t("support.webhookSecret")} hint={t("support.webhookSecretHint")}>
          <div className="flex items-center gap-1">
            <Input readOnly value={agent.webhook_secret} onFocus={(e) => e.target.select()} className="font-mono" />
            <CopyButton text={agent.webhook_secret} className="size-8 touch:size-11" />
          </div>
        </Field>
      )}
      <SaveRow dirty={dirty} onSave={() => onSave(form)} />
    </>
  );
}

const MARK: Record<SupportRequest["status"], string> = {
  queued: "mk-plan",
  working: "mk-run",
  asking_manager: "mk-run",
  answered: "mk-done",
  no_reply: "",
  failed: "mk-you",
  cancelled: "",
};

function Requests({ agent }: { agent: SupportAgent }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const requests = useSupportRequests(project.id, agent.id);
  if (requests.isLoading) return <Spinner />;
  if (requests.error) return <ErrorText error={requests.error} />;
  if (!requests.data?.length) return <p className="text-fg-3">{t("support.noRequests")}</p>;
  return (
    <ul className="rule-t">
      {requests.data.map((r) => (
        <li key={r.id} data-part="support-request" className="border-b border-line">
          <details className="group">
            <summary className="grid cursor-pointer list-none grid-cols-[9px_minmax(0,1fr)_auto] items-baseline gap-x-2.5 py-2.5 hover:bg-sunk">
              <span className={clsx("mk", MARK[r.status])} aria-hidden />
              <span className="min-w-0">
                <span className="line-clamp-2 font-medium group-open:line-clamp-none">{r.question}</span>
                <span className="block text-fg-3">
                  {t(`support.status.${r.status}`)}
                  {r.status === "working" && r.activity ? ` · ${r.activity}` : ""}
                  {r.conversation ? ` · ${r.conversation}` : ""}
                  {r.reply_to ? ` · ${t("support.replyTo", { id: r.reply_to })}` : ""}
                  {r.cost_usd ? ` · ${[r.model, formatCost(r.cost_usd)].filter(Boolean).join(" · ")}` : ""}
                </span>
              </span>
              <span className="text-right whitespace-nowrap text-fg-3">{timeAgo(r.created_at)}</span>
            </summary>
            <div className="pb-3 pl-[19px] whitespace-pre-wrap">
              {r.answer ? (
                r.answer
              ) : r.error ? (
                <span className="text-you-fg">{r.error}</span>
              ) : (
                <span className="text-fg-3">{t(r.status === "no_reply" ? "support.noReply" : "support.noAnswer")}</span>
              )}
            </div>
          </details>
        </li>
      ))}
    </ul>
  );
}
