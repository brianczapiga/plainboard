import clsx from "clsx";
import { useState } from "react";
import { useTranslation } from "react-i18next";

/** Charts and figures shared by the statistics pages (project statistics, a doc site's assistant). */

export const shortDate = (date: string) => new Date(`${date}T00:00:00Z`).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });

/** A day of a chart: its date (YYYY-MM-DD, UTC) and, where known, how often PlainBoard was updated that day. */
export interface ChartDay {
  date: string;
  updates?: number;
}

export interface Series<D extends ChartDay> {
  label: string;
  color: string;
  /** null: nothing to show for that day (e.g. a time when nothing landed). */
  pick: (day: D) => number | null;
}

/** Bars per day, one or more series side by side; ``limit``: a cap drawn as a dashed line with its label. */
export function BarChart<D extends ChartDay>({ title, days, series, format, limit, limitLabel }: { title: string; days: D[]; series: Series<D>[]; format: (value: number) => string; limit?: number; limitLabel?: string }) {
  const { t } = useTranslation();
  const [hovered, setHovered] = useState<number | null>(null);
  const peak = Math.max(0, ...days.flatMap((day) => series.map((s) => s.pick(day) ?? 0)));
  // A cap far above every bar would flatten them: then it is only named in the caption.
  const drawn = limit !== undefined && limit > 0 && limit <= Math.max(peak, 1e-9) * 3 ? limit : undefined;
  const highest = Math.max(peak, drawn ?? 0);
  const place = hovered === null ? 0 : ((hovered + 0.5) / days.length) * 100;
  const shown = (value: number | null) => (value === null ? "–" : format(value));

  // relative: the table for screen readers is positioned absolutely. Without a positioned box around
  // it, it sits in the page itself, far below the fold, and the whole page scrolls.
  return (
    <figure className="relative min-w-0">
      <figcaption className="mb-4 flex flex-wrap items-center justify-between gap-x-4 gap-y-1 rule-b pb-1.5">
        <span className="caps">{title}</span>
        {limit !== undefined && limit > 0 && drawn === undefined && <span className="text-fg-3">{limitLabel ?? format(limit)}</span>}
        {series.length > 1 && (
          <span className="flex flex-wrap gap-3 text-fg-3">
            {series.map((s) => (
              <span key={s.label} className="flex items-center gap-1.5">
                <span className={clsx("size-[7px] rounded-[1px]", s.color)} />
                {s.label}
              </span>
            ))}
          </span>
        )}
      </figcaption>
      <div className="relative" aria-hidden onMouseLeave={() => setHovered(null)}>
        <div className="absolute inset-x-0 top-0 border-t border-dashed border-line" />
        <span className="absolute top-0.5 left-0 z-[1] bg-bg pr-1 text-fg-3">{format(highest)}</span>
        {drawn !== undefined && highest > 0 && (
          <div data-part="chart-limit" className="pointer-events-none absolute inset-x-0 z-[2] border-t border-dashed border-you" style={{ top: `calc(${1 - drawn / highest} * 7rem)` }}>
            <span className="absolute right-0 bottom-0.5 bg-bg pl-1 text-you-fg">{limitLabel ?? format(drawn)}</span>
          </div>
        )}
        <div className="flex h-28 items-stretch border-b border-line">
          {days.map((day, index) => (
            <div key={day.date} onMouseEnter={() => setHovered(index)} onClick={() => setHovered(index)} className={clsx("relative flex min-w-0 flex-1 items-end justify-center gap-px px-px", hovered === index && "bg-sunk")}>
              {/* PlainBoard itself was updated that day: what comes after ran on another version. */}
              {(day.updates ?? 0) > 0 && <span className="absolute inset-y-0 left-0 border-l border-dashed border-fg-3" />}
              {series.map((s) => {
                const value = s.pick(day) ?? 0;
                return <div key={s.label} className={clsx("max-w-3 min-w-0 flex-1", s.color)} style={{ height: highest ? `${(value / highest) * 100}%` : 0, minHeight: value > 0 ? 2 : 0 }} />;
              })}
            </div>
          ))}
        </div>
        {hovered !== null && (
          <div className="pointer-events-none absolute top-1 z-10 rounded-sm bg-bg px-2.5 py-1.5 whitespace-nowrap shadow-lg ring-1 ring-line-2" style={{ left: `${place}%`, transform: `translateX(-${place}%)` }}>
            <div className="font-medium">{shortDate(days[hovered].date)}</div>
            {series.map((s) => (
              <div key={s.label} className="flex items-center gap-1.5 text-fg-2">
                <span className={clsx("size-[7px] rounded-[1px]", s.color)} />
                {s.label}: <span className="font-semibold text-fg">{shown(s.pick(days[hovered]))}</span>
              </div>
            ))}
            {(days[hovered].updates ?? 0) > 0 && <div className="text-fg-3">{t("stats.updated", { count: days[hovered].updates })}</div>}
          </div>
        )}
        <div className="mt-1 flex justify-between text-fg-3">
          <span>{shortDate(days[0].date)}</span>
          <span>{shortDate(days[days.length - 1].date)}</span>
        </div>
      </div>
      <table className="sr-only">
        <caption>{title}</caption>
        <thead>
          <tr>
            <th>{t("stats.date")}</th>
            {series.map((s) => (
              <th key={s.label}>{s.label}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {days.map((day) => (
            <tr key={day.date}>
              <td>{shortDate(day.date)}</td>
              {series.map((s) => (
                <td key={s.label}>{shown(s.pick(day))}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </figure>
  );
}

export function Tile({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="border-b border-line py-2.5">
      <div className="text-fg-3">{label}</div>
      <div className="font-extrabold">{value}</div>
      {hint && <div className="text-fg-3">{hint}</div>}
    </div>
  );
}
