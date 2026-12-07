import clsx from "clsx";
import { useQuery } from "@tanstack/react-query";
import { MessagesSquare, Search } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import type { DocAssistantStats, DocQuestion, DocQuestionStatus, DocSite } from "../../api/types";
import { BarChart, Tile } from "../../components/charts";
import { Markdown } from "../../components/Markdown";
import { Badge, Button, EmptyState, ErrorText, Input, Modal, Segmented, Select, Spinner } from "../../components/ui";
import { formatDateTime } from "../../lib/format";
import { useDebounced } from "../../lib/hooks";
import { base } from "./queries";

const RANGES = [7, 30, 90];
const PAGE = 50;
const STATUSES: DocQuestionStatus[] = ["answered", "declined", "blocked", "error", "limit", "cancelled"];
const TONE: Record<DocQuestionStatus, "zinc" | "green" | "amber" | "red"> = { answered: "green", declined: "amber", blocked: "amber", error: "red", limit: "red", cancelled: "zinc" };
const money = (value: number) => `$${value.toFixed(value > 0 && value < 0.01 ? 3 : 2)}`;
const percent = (part: number, whole: number) => (whole ? `${Math.round((100 * part) / whole)} %` : "–");

/** What visitors asked the site's assistant (#225): numbers per day, topics and the latest questions. For people
 *  who write the site only (the server refuses everyone else). */
export function AssistantUsage({ pid, site }: { pid: number; site: DocSite }) {
  const { t } = useTranslation();
  const [days, setDays] = useState(30);
  const root = `${base(pid)}/sites/${site.id}/assistant`;
  const stats = useQuery({
    queryKey: ["doc-assistant-stats", pid, site.id, days],
    queryFn: () => api.get<DocAssistantStats>(`${root}/stats?days=${days}`),
    placeholderData: (prev) => prev,
  });
  const data = stats.data;
  return (
    <div className="space-y-6" data-part="assistant-usage">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-fg-3">{t("docs.usage.kept", { count: site.assistant_keep_days })}</p>
        <Segmented value={days} onChange={setDays} options={RANGES.map((n) => ({ value: n, label: t("stats.lastDays", { count: n }) }))} />
      </div>
      <ErrorText error={stats.error} />
      {!data ? (
        !stats.error && (
          <div className="flex justify-center py-8">
            <Spinner />
          </div>
        )
      ) : data.questions === 0 ? (
        <EmptyState icon={<MessagesSquare className="size-6" />} title={t("docs.usage.empty")}>
          {site.assistant_enabled ? t("docs.usage.emptyHint") : t("docs.usage.off")}
        </EmptyState>
      ) : (
        <>
          <div className="grid grid-cols-2 gap-x-6 rule-t md:grid-cols-4">
            <Tile label={t("docs.usage.questions")} value={String(data.questions)} hint={data.median_seconds == null ? undefined : t("docs.usage.median", { seconds: Math.round(data.median_seconds) })} />
            <Tile label={t("docs.usage.conversations")} value={String(data.conversations)} hint={t("docs.usage.visitors", { count: data.visitors })} />
            <Tile label={t("docs.usage.notAnswered")} value={percent(data.statuses.declined, data.questions)} hint={t("docs.usage.failed", { share: percent(data.statuses.error + data.statuses.limit, data.questions) })} />
            <Tile label={t("docs.usage.cost")} value={money(data.cost_usd)} hint={data.daily_cost > 0 ? t("docs.usage.capHint", { cost: money(data.daily_cost) }) : t("docs.usage.noCap")} />
          </div>
          {Object.keys(data.categories ?? {}).length > 0 && (
            <p className="flex flex-wrap items-center gap-2" data-part="assistant-checked">
              <span className="text-fg-3">{t("docs.usage.checked")}</span>
              {Object.entries(data.categories).map(([category, count]) => (
                <Badge key={category} tone={category === "check_failed" ? "red" : "amber"}>
                  {t(`docs.usage.categories.${category}`, { defaultValue: category })} {count}
                </Badge>
              ))}
            </p>
          )}
          <div className="grid gap-7 md:grid-cols-2">
            <BarChart
              title={t("docs.usage.perDay")}
              days={data.days}
              format={String}
              limit={data.daily_messages}
              limitLabel={t("docs.usage.cap", { value: data.daily_messages })}
              series={[
                { label: t("docs.usage.answered"), color: "bg-fg", pick: (d) => d.questions - d.declined - d.blocked - d.failed },
                { label: t("docs.usage.declined"), color: "bg-you", pick: (d) => d.declined },
                { label: t("docs.usage.blocked"), color: "bg-fg-2", pick: (d) => d.blocked },
                { label: t("docs.usage.errors"), color: "bg-fg-3", pick: (d) => d.failed },
              ]}
            />
            <BarChart
              title={t("docs.usage.costPerDay")}
              days={data.days}
              format={money}
              limit={data.daily_cost > 0 ? data.daily_cost : undefined}
              limitLabel={t("docs.usage.cap", { value: money(data.daily_cost) })}
              series={[{ label: t("docs.usage.cost"), color: "bg-fg", pick: (d) => d.cost_usd }]}
            />
          </div>
          {data.topics.length > 0 && (
            <section>
              <h3 className="caps mb-1.5 rule-b pb-1.5">{t("docs.usage.topics")}</h3>
              <p className="mb-2 text-fg-3">{t("docs.usage.topicsHint")}</p>
              <ol className="divide-y divide-line">
                {data.topics.map((topic, i) => (
                  <li key={i} className="flex items-start gap-3 py-2">
                    <span className="w-8 shrink-0 text-right font-semibold tabular-nums">{topic.count}×</span>
                    <div className="min-w-0 flex-1">
                      <p className="break-words">{topic.question}</p>
                      {topic.examples.length > 0 && <p className="truncate text-fg-3">{topic.examples.join(" · ")}</p>}
                    </div>
                    {topic.declined > 0 && <Badge tone="amber">{t("docs.usage.topicDeclined", { count: topic.declined })}</Badge>}
                  </li>
                ))}
              </ol>
            </section>
          )}
        </>
      )}
      <Questions root={root} days={days} />
    </div>
  );
}

function Questions({ root, days }: { root: string; days: number }) {
  const { t } = useTranslation();
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("");
  const [shown, setShown] = useState(PAGE);
  const [open, setOpen] = useState<number | null>(null);
  const q = useDebounced(query.trim(), 300);
  const list = useQuery({
    queryKey: ["doc-assistant-questions", root, days, q, status, shown],
    queryFn: () => api.get<{ items: DocQuestion[]; total: number }>(`${root}/questions?${new URLSearchParams({ days: String(days), q, status, limit: String(shown) })}`),
    placeholderData: (prev) => prev,
  });
  const items = list.data?.items ?? [];
  return (
    <section>
      <h3 className="caps mb-2 rule-b pb-1.5">{t("docs.usage.latest")}</h3>
      <div className="mb-2 flex flex-wrap gap-2">
        <div className="relative min-w-0 flex-1 basis-56">
          <Search className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-fg-3" aria-hidden />
          <Input value={query} onChange={(e) => setQuery(e.target.value)} placeholder={t("docs.usage.search")} aria-label={t("docs.usage.search")} className="pl-8" />
        </div>
        <div className="w-full sm:w-44">
          <Select aria-label={t("docs.usage.status")} value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">{t("docs.usage.allStatuses")}</option>
            {STATUSES.map((s) => (
              <option key={s} value={s}>
                {t(`docs.usage.statuses.${s}`)}
              </option>
            ))}
          </Select>
        </div>
      </div>
      <ErrorText error={list.error} />
      {list.data && items.length === 0 && <p className="py-4 text-fg-3">{t("docs.usage.noQuestions")}</p>}
      <ul className="divide-y divide-line" data-part="assistant-questions">
        {items.map((item) => (
          <li key={item.id}>
            <button type="button" onClick={() => setOpen(item.id)} className="flex w-full items-start gap-3 py-2 text-left hover:bg-sunk">
              <span className="w-28 shrink-0 text-fg-3 tabular-nums max-sm:hidden">{formatDateTime(item.at)}</span>
              <span className="min-w-0 flex-1">
                <span className="line-clamp-2 break-words">{item.question}</span>
                <span className="block truncate text-fg-3">
                  <span className="sm:hidden">{formatDateTime(item.at)} · </span>
                  {[item.lang, item.release, item.page && `/${item.page}`].filter(Boolean).join(" · ")}
                </span>
              </span>
              <Badge tone={TONE[item.status]}>{item.category && item.status !== "answered" ? t(`docs.usage.categories.${item.category}`, { defaultValue: item.category }) : t(`docs.usage.statuses.${item.status}`)}</Badge>
            </button>
          </li>
        ))}
      </ul>
      {list.data && list.data.total > items.length && (
        <div className="mt-2 flex items-center gap-3">
          <Button variant="ghost" onClick={() => setShown((n) => n + PAGE)}>
            {t("docs.usage.more")}
          </Button>
          <span className="text-fg-3">{t("docs.usage.of", { shown: items.length, total: list.data.total })}</span>
        </div>
      )}
      {open !== null && <Answer url={`${root}/questions/${open}`} onClose={() => setOpen(null)} />}
    </section>
  );
}

function Answer({ url, onClose }: { url: string; onClose: () => void }) {
  const { t } = useTranslation();
  const one = useQuery({ queryKey: ["doc-assistant-question", url], queryFn: () => api.get<DocQuestion>(url) });
  const q = one.data;
  return (
    <Modal open onClose={onClose} title={t("docs.usage.question")} width="max-w-2xl">
      <ErrorText error={one.error} />
      {!q ? (
        !one.error && <Spinner />
      ) : (
        <div className="space-y-4" data-part="assistant-answer">
          <p className="font-semibold break-words whitespace-pre-wrap">{q.question}</p>
          <div className={clsx("rounded-sm p-3 ring-1 ring-inset ring-line-2", !q.answer && "text-fg-3")}>{q.answer ? <Markdown>{q.answer}</Markdown> : t("docs.usage.noAnswer")}</div>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-fg-2">
            <dt className="text-fg-3">{t("docs.usage.status")}</dt>
            <dd>
              <Badge tone={TONE[q.status]}>{t(`docs.usage.statuses.${q.status}`)}</Badge>
            </dd>
            {q.category && (
              <>
                <dt className="text-fg-3">{t("docs.usage.check")}</dt>
                <dd>{[t(`docs.usage.categories.${q.category}`, { defaultValue: q.category }), q.check_error].filter(Boolean).join(": ")}</dd>
              </>
            )}
            <dt className="text-fg-3">{t("docs.usage.when")}</dt>
            <dd>{formatDateTime(q.at)}</dd>
            {q.page && (
              <>
                <dt className="text-fg-3">{t("docs.usage.page")}</dt>
                <dd className="break-all">/{q.page}</dd>
              </>
            )}
            <dt className="text-fg-3">{t("docs.usage.where")}</dt>
            <dd>{[q.lang, q.release || t("docs.usage.current")].filter(Boolean).join(" · ")}</dd>
            {q.model && (
              <>
                <dt className="text-fg-3">{t("docs.usage.model")}</dt>
                <dd>{t("docs.usage.modelLine", { model: q.model, seconds: q.seconds.toFixed(1), tokens: q.tokens, cost: money(q.cost_usd) })}</dd>
              </>
            )}
          </dl>
        </div>
      )}
    </Modal>
  );
}
