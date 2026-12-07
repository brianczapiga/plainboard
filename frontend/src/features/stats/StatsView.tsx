import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useFlowCheck, useStats } from "../../api/queries";
import type { StatsDay, StatsPeriod } from "../../api/types";
import { BarChart, Tile } from "../../components/charts";
import { AgentSquare, PageHead, Segmented, Spinner } from "../../components/ui";
import { useShell } from "../layout/shell-context";

const RANGES = [7, 30, 90];
const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
const money = (value: number) => `$${value.toFixed(2)}`;
const count = (value: number) => compact.format(value);
const sum = (days: StatsDay[], pick: (day: StatsDay) => number) => days.reduce((total, day) => total + pick(day), 0);

function useDuration() {
  const { t } = useTranslation();
  return (seconds: number) => {
    if (seconds < 3600) return t("stats.minutes", { value: Math.round(seconds / 60) });
    if (seconds < 172800) return t("stats.hours", { value: (seconds / 3600).toFixed(1) });
    return t("stats.days", { value: (seconds / 86400).toFixed(1) });
  };
}

export function StatsView() {
  const { t } = useTranslation();
  const { project, agentById } = useShell();
  const [range, setRange] = useState(30);
  const stats = useStats(project.id, range);
  const duration = useDuration();
  const data = stats.data;

  return (
    <div className="flex h-full flex-col">
      <PageHead title={t("stats.title")}>
        <Segmented value={range} onChange={setRange} options={RANGES.map((days) => ({ value: days, label: t("stats.lastDays", { count: days }) }))} />
      </PageHead>
      <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <div className="max-w-5xl px-4 pt-3 pb-6">
        <div className="mb-4 flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
          <p className="text-fg-2">{t("stats.subtitle")}</p>
          <span className="flex flex-wrap gap-x-4 gap-y-1">
            <a
              href={`/api/projects/${project.id}/work-report?days=${range}`}
              download
              title={t("stats.reportHint")}
              className="text-fg-2 underline decoration-line-2 underline-offset-[3px] hover:text-fg hover:decoration-current"
            >
              {t("stats.report")}
            </a>
            <a
              href={`/api/projects/${project.id}/work-log?days=${range}`}
              download
              title={t("stats.logHint")}
              className="text-fg-2 underline decoration-line-2 underline-offset-[3px] hover:text-fg hover:decoration-current"
            >
              {t("stats.log")}
            </a>
          </span>
        </div>
        {!data ? (
          <div className="flex justify-center py-12">
            <Spinner />
          </div>
        ) : (
          <div className="space-y-7">
            <div className="grid grid-cols-2 gap-x-6 rule-t md:grid-cols-4">
              <Tile label={t("stats.ticketsDone")} value={count(sum(data.days, (d) => d.tickets_done))} />
              <Tile label={t("stats.ticketsCreated")} value={count(sum(data.days, (d) => d.tickets_created))} />
              <Tile label={t("stats.openTickets")} value={count(data.open_tickets)} />
              <Tile label={t("stats.cycleTime")} value={data.median_cycle_seconds === null ? "–" : duration(data.median_cycle_seconds)} hint={t("stats.cycleHint")} />
              <Tile label={t("stats.runs")} value={count(sum(data.days, (d) => d.runs))} hint={t("stats.failedRuns", { count: sum(data.days, (d) => d.failed_runs) })} />
              <Tile label={t("stats.tokens")} value={count(sum(data.days, (d) => d.tokens))} />
              <Tile label={t("stats.cost")} value={money(sum(data.days, (d) => d.cost_usd))} />
            </div>
            <Slowdowns projectId={project.id} />
            <Speed days={data.days} current={data.current} previous={data.previous} range={range} updates={data.versions.length} />
            <BarChart
              title={t("stats.ticketsChart")}
              days={data.days}
              format={String}
              series={[
                { label: t("stats.ticketsDone"), color: "bg-ok", pick: (d) => d.tickets_done },
                { label: t("stats.ticketsCreated"), color: "bg-fg-3", pick: (d) => d.tickets_created },
              ]}
            />
            <div className="grid gap-x-6 gap-y-7 md:grid-cols-3">
              <BarChart title={t("stats.runsChart")} days={data.days} format={String} series={[{ label: t("stats.runs"), color: "bg-fg", pick: (d) => d.runs }]} />
              <BarChart title={t("stats.tokensChart")} days={data.days} format={count} series={[{ label: t("stats.tokens"), color: "bg-fg", pick: (d) => d.tokens }]} />
              <BarChart title={t("stats.costChart")} days={data.days} format={money} series={[{ label: t("stats.cost"), color: "bg-fg", pick: (d) => d.cost_usd }]} />
            </div>
            <section>
              <h2 className="caps rule-b pb-1.5">{t("stats.agents")}</h2>
              {data.agents.length === 0 ? (
                <p className="text-fg-3">{t("stats.noAgents")}</p>
              ) : (
                <div className="scroll-thin overflow-x-auto">
                  <table className="w-full tabular-nums">
                    <thead>
                      <tr className="border-b border-line-2 text-left text-fg-3 [&>th]:py-2 [&>th]:pr-4 [&>th]:font-normal [&>th]:whitespace-nowrap">
                        <th>{t("stats.agent")}</th>
                        <th>{t("stats.runs")}</th>
                        <th>{t("stats.failed")}</th>
                        <th>{t("stats.assignmentsDone")}</th>
                        <th>{t("stats.busy")}</th>
                        <th>{t("stats.tokens")}</th>
                        <th>{t("stats.cost")}</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-line">
                      {data.agents.map((row) => {
                        const agent = agentById(row.agent_id);
                        return (
                          <tr key={row.agent_id} className="[&>td]:py-2 [&>td]:pr-4 [&>td]:whitespace-nowrap">
                            <td>
                              <span className="flex items-center gap-2 font-medium">
                                {agent && <AgentSquare agent={agent} />}
                                {agent?.name ?? "?"}
                              </span>
                            </td>
                            <td>{row.runs}</td>
                            <td>{row.failed_runs}</td>
                            <td>{row.assignments_done}</td>
                            <td>{duration(row.busy_seconds)}</td>
                            <td>{count(row.tokens)}</td>
                            <td>{money(row.cost_usd)}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </div>
        )}
      </div>
      </div>
    </div>
  );
}


/** What PlainBoard's own checks found in the last day that slows the team down. No model looks for
 *  these: each is a query with a threshold. The manager sees the same list (flow_check). */
function Slowdowns({ projectId }: { projectId: number }) {
  const { t } = useTranslation();
  const found = useFlowCheck(projectId, 24).data;
  if (!found) return null;
  return (
    <section>
      <h2 className="caps rule-b pb-1.5">{t("stats.slowdowns")}</h2>
      <p className="mt-2 text-fg-3">{t(found.length ? "stats.slowdownsHint" : "stats.slowdownsNone")}</p>
      {found.length > 0 && (
        <ol className="mt-2 divide-y divide-line">
          {found.map((finding) => (
            <li key={finding.key + finding.title} className="py-2.5">
              <div className="font-semibold">{finding.title}</div>
              <div className="text-fg-2">{finding.detail}</div>
              <div className="text-fg-3">→ {finding.action}</div>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

/** How fast work reaches the base branch, and what it costs: this period against the one before,
 *  and day by day, with the days PlainBoard itself was updated marked. That is where a change of
 *  the way of working shows. */
function Speed({ days, current, previous, range, updates }: { days: StatsDay[]; current: StatsPeriod; previous: StatsPeriod; range: number; updates: number }) {
  const { t } = useTranslation();
  const duration = useDuration();
  const before = (value: string) => t("stats.before", { count: range, value });
  const took = (p: StatsPeriod) => (p.landing_seconds === null ? "–" : duration(p.landing_seconds));
  const passed = (p: StatsPeriod) => (p.check_runs ? t("stats.passedOf", { passed: p.check_runs - p.check_runs_failed, total: p.check_runs }) : "–");
  const perBranch = (p: { cost_usd: number; branches_landed: number }) => (p.branches_landed ? p.cost_usd / p.branches_landed : null);
  const price = (value: number | null) => (value === null ? "–" : money(value));
  return (
    <section>
      <h2 className="caps rule-b pb-1.5">{t("stats.speed")}</h2>
      <p className="mt-2 text-fg-3">
        {t("stats.speedHint")}
        {updates > 0 && ` ${t("stats.updateMarks")}`}
      </p>
      <div className="mb-7 grid grid-cols-2 gap-x-6 md:grid-cols-4">
        <Tile label={t("stats.branchesLanded")} value={count(current.branches_landed)} hint={before(count(previous.branches_landed))} />
        <Tile label={t("stats.landingTime")} value={took(current)} hint={before(took(previous))} />
        <Tile label={t("stats.checkRunsPassed")} value={passed(current)} hint={before(passed(previous))} />
        <Tile label={t("stats.costPerBranch")} value={price(perBranch(current))} hint={before(price(perBranch(previous)))} />
      </div>
      <div className="grid gap-x-6 gap-y-7 md:grid-cols-3">
        <BarChart title={t("stats.branchesChart")} days={days} format={String} series={[{ label: t("stats.branchesLanded"), color: "bg-fg", pick: (d) => d.branches_landed }]} />
        <BarChart title={t("stats.landingTimeChart")} days={days} format={duration} series={[{ label: t("stats.landingTime"), color: "bg-fg", pick: (d) => d.landing_seconds }]} />
        <BarChart
          title={t("stats.checkRunsChart")}
          days={days}
          format={String}
          series={[
            { label: t("stats.checkPassed"), color: "bg-ok", pick: (d) => d.check_runs - d.check_runs_failed },
            { label: t("stats.checkFailed"), color: "bg-fg", pick: (d) => d.check_runs_failed },
          ]}
        />
        <BarChart title={t("stats.costPerBranchChart")} days={days} format={money} series={[{ label: t("stats.costPerBranch"), color: "bg-fg", pick: perBranch }]} />
        <BarChart
          title={t("stats.assignmentsChart")}
          days={days}
          format={String}
          series={[
            { label: t("stats.assignmentsWork"), color: "bg-fg", pick: (d) => d.assignments_done - d.repairs },
            { label: t("stats.assignmentsRepairs"), color: "bg-fg-3", pick: (d) => d.repairs },
          ]}
        />
      </div>
    </section>
  );
}

