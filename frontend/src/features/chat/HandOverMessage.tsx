import clsx from "clsx";
import { Lightbulb } from "lucide-react";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { useAllIdeas } from "../../api/queries";
import { TicketText } from "../../components/Markdown";
import { useShell } from "../layout/shell-context";

// The server writes it (services/ideas.hand_over): the manager knows the message by this start.
const HAND_OVER = "Ideas handed over:";

type HandOver = { ideas: { id: number; title: string }[]; note: string };

/** A message from the ideas view (#163): its ideas ("- i12 Title" lines) and the person's note after them. */
export function handOverOf(text: string): HandOver | null {
  if (!text.startsWith(HAND_OVER)) return null;
  const lines = text.slice(HAND_OVER.length).replace(/^\n/, "").split("\n");
  const ideas: HandOver["ideas"] = [];
  let i = 0;
  for (; i < lines.length; i++) {
    const m = /^- i(\d+) (.*)$/.exec(lines[i]);
    if (!m) break;
    ideas.push({ id: Number(m[1]), title: m[2] });
  }
  return ideas.length ? { ideas, note: lines.slice(i).join("\n").trim() } : null;
}

/** Ideas handed to the manager (#205): the person's note first, then each idea in a ruled row with its
 * state now (with the manager, a ticket whose number links it, merged or left out), live from the ideas' events. */
export function HandOverMessage({ handOver, manager, head, note }: { handOver: HandOver; manager: string; head: ReactNode; note: ReactNode }) {
  const { t } = useTranslation();
  const { project, openIdea, openTask } = useShell();
  const all = useAllIdeas(project.id).data?.ideas ?? [];
  const ideas = new Map(all.map((i) => [i.id, i]));
  const tickets = handOver.ideas.filter((i) => ideas.get(i.id)?.status === "taken").length;
  return (
    <div data-part="msg" data-role="user" data-handover="" className="border-b border-line bg-sunk px-4 py-2.5">
      {head}
      {handOver.note && <div className="mb-2">{note}</div>}
      <div data-part="handover-ideas" className="rounded-sm bg-bg ring-1 ring-line-2 ring-inset">
        <div className="flex items-center gap-2 border-b border-line px-2.5 py-1.5 text-fg-2">
          <Lightbulb className="size-4 shrink-0 text-fg-3" />
          <span className="min-w-0 flex-1 truncate">{t("chat.handOver.title", { count: handOver.ideas.length, name: manager })}</span>
          <span className="shrink-0 text-fg-3">{t("chat.handOver.tickets", { done: tickets, total: handOver.ideas.length })}</span>
        </div>
        <ul>
          {handOver.ideas.map((item) => {
            const idea = ideas.get(item.id);
            const state = idea?.status ?? "open";
            const task = state === "taken" ? idea?.task_id : null; // a closed idea has left the board: its ticket shows it
            return (
              <li key={item.id} className="flex items-baseline gap-2 border-b border-line px-2.5 py-1.5 last:border-b-0 touch:min-h-11">
                <span className={clsx("mk self-center", state === "taken" ? "mk-done" : (state === "open" || state === "reading") && "mk-plan")} />
                <button
                  type="button"
                  title={task ? t("chat.openTicket") : t("chat.handOver.open")}
                  onClick={() => (task ? openTask(task) : openIdea(item.id))}
                  className="min-w-0 flex-1 text-left font-medium break-words hover:underline hover:decoration-line-2 hover:underline-offset-[3px]"
                >
                  {idea?.title || item.title}
                </button>
                <span className="shrink-0 text-fg-2">
                  {state === "taken" ? (
                    idea?.task_number && <TicketText text={`#${idea.task_number}`} />
                  ) : state === "merged" ? (
                    t("chat.handOver.merged", { id: idea?.merged_into_id })
                  ) : state === "dismissed" ? (
                    t("chat.handOver.dismissed")
                  ) : (
                    <span className="text-fg-3">{t("chat.handOver.waiting", { name: manager })}</span>
                  )}
                </span>
              </li>
            );
          })}
        </ul>
      </div>
    </div>
  );
}
