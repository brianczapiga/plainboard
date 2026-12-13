import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { ChevronLeft, ChevronRight, Play, RefreshCw } from "lucide-react";
import { createContext, useContext, useMemo, useState, type CSSProperties, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk } from "../../api/queries";
import type { DashBlock, DashSource, DashSpec, DashStatus, DashValue } from "../../api/types";
import { Markdown, TicketText } from "../../components/Markdown";
import { Button, IconButton, Input, Segmented, Spinner } from "../../components/ui";
import { exactTime, formatBytes, timeAgo } from "../../lib/format";

/* Dashboards (#217): every block type of the specification, drawn from the values of its source. A block
   that fails keeps showing its last values, with the error in its source line. */

type Opts = Record<string, any>;
type Row = Record<string, unknown>;

export interface DashCtx {
  spec: DashSpec;
  values: Record<string, DashValue>;
  /** Blocks the draft adds or changes: drawn dashed. */
  changed: Set<string>;
  /** Where the history of a source comes from; none on the public page. */
  history?: { pid: number; id: number; filters: string };
  /** Runs an action after asking; none where nobody may run them. */
  runAction?: (actionId: number, values?: Record<string, string>) => void;
  actionName?: (actionId: number) => string | undefined;
  refresh?: (source: string) => void;
}

export const DashContext = createContext<DashCtx | null>(null);
const useDash = () => useContext(DashContext)!;

/** A dot path into a source's JSON ("disk.used", "rows.0.value"). */
export function pick(data: unknown, path?: string): unknown {
  if (!path) return data;
  return path.split(".").reduce<unknown>((value, key) => {
    if (value == null || typeof value !== "object") return undefined;
    return (value as Record<string, unknown>)[key];
  }, data);
}

function rows(data: unknown): Row[] {
  if (!Array.isArray(data)) return [];
  return data.map((r) => (r && typeof r === "object" ? (r as Row) : { value: r }));
}

const num = (v: unknown): number | null => {
  const n = typeof v === "number" ? v : typeof v === "string" && v.trim() !== "" ? Number(v) : NaN;
  return Number.isFinite(n) ? n : null;
};
const text = (v: unknown): string => (v == null ? "" : typeof v === "object" ? JSON.stringify(v) : String(v));

/** A number as the block's options say: number, percent, bytes, duration (seconds) or money. */
export function formatValue(value: unknown, o: Opts = {}): string {
  const n = num(value);
  if (n === null) return value == null ? "–" : text(value);
  const decimals = typeof o.decimals === "number" ? o.decimals : undefined;
  const plain = (x: number) => new Intl.NumberFormat(undefined, { maximumFractionDigits: decimals ?? (Math.abs(x) < 10 ? 2 : Math.abs(x) < 100 ? 1 : 0), minimumFractionDigits: decimals ?? 0 }).format(x);
  const unit = o.unit ? ` ${o.unit}` : "";
  switch (o.format) {
    case "percent":
      return `${plain(n)}%`;
    case "bytes":
      return formatBytes(n);
    case "duration":
      return n < 90 ? `${plain(n)} s` : n < 5400 ? `${plain(n / 60)} min` : n < 172800 ? `${plain(n / 3600)} h` : `${plain(n / 86400)} d`;
    case "money":
      return new Intl.NumberFormat(undefined, { style: "currency", currency: o.currency || "USD", maximumFractionDigits: decimals ?? 2 }).format(n);
    case "compact":
      return new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 }).format(n) + unit;
    default:
      return plain(n) + unit;
  }
}

const STATUSES: DashStatus[] = ["ok", "warn", "down", "unknown"];
function asStatus(v: unknown): DashStatus {
  const s = text(v).toLowerCase();
  if (STATUSES.includes(s as DashStatus)) return s as DashStatus;
  if (["up", "pass", "passed", "green", "healthy", "true", "success", "succeeded"].includes(s)) return "ok";
  if (["degraded", "warning", "yellow", "slow"].includes(s)) return "warn";
  if (["error", "fail", "failed", "red", "false", "critical"].includes(s)) return "down";
  return "unknown";
}

export function Mark({ status }: { status: DashStatus }) {
  return <span className={clsx("mk", status === "ok" ? "mk-done" : status === "warn" ? "mk-plan" : status === "down" ? "mk-you" : "border border-dashed border-fg-3")} aria-hidden />;
}

function StatusWord({ status, label }: { status: DashStatus; label?: string }) {
  const { t } = useTranslation();
  return <span className={clsx(status === "down" ? "text-you-fg" : "text-fg-3")}>{label || t(`dash.status.${status}`)}</span>;
}

/** Above or below a threshold: the state a number stands for. */
function thresholdStatus(value: number | null, o: Opts): DashStatus | undefined {
  if (value === null || (o.warn == null && o.down == null)) return undefined;
  const below = o.direction === "below";
  const past = (limit: unknown) => limit != null && (below ? value <= Number(limit) : value >= Number(limit));
  return past(o.down) ? "down" : past(o.warn) ? "warn" : "ok";
}

/* ---------- Frame and grid ---------- */

/** How wide a block is: its own columns of twelve on a wide dashboard; half or all of it on a narrow one. */
function spanOf(w = 12): { className: string; style: CSSProperties } {
  const cols = Math.min(12, Math.max(1, Math.round(w)));
  return {
    className: clsx(cols <= 3 ? "col-span-6" : "col-span-12", cols > 3 && cols <= 6 && "@xl:col-span-6", "@3xl:col-[span_var(--w)/span_var(--w)]"),
    style: { "--w": cols } as CSSProperties,
  };
}

export function BlockGrid({ blocks }: { blocks: DashBlock[] }) {
  return (
    <div className="grid grid-cols-12 gap-x-6 gap-y-8" data-part="dash-grid">
      {blocks.map((b) => {
        const span = spanOf(b.w);
        return (
          <div key={b.id} className={clsx("min-w-0", span.className)} style={span.style}>
            <BlockView block={b} />
          </div>
        );
      })}
    </div>
  );
}

function sourceLabel(id: string, source?: DashSource): string {
  if (!source) return id;
  if (source.kind === "script" && source.command) {
    const words = source.command.trim().split(/\s+/);
    const file = /^(python3?|node|bash|sh|uv|npx|bun|deno|ruby|perl|php)$/.test(words[0]) ? words[1] : words[0];
    // A file it runs names it best; an inline script (python3 - <<EOF, bash -c ...) is called by its id.
    return file && /^[\w./-]+$/.test(file) && !file.startsWith("-") && /[./]/.test(file) ? file.split("/").pop()! : id;
  }
  if (source.kind === "http" && source.url) {
    try {
      return new URL(source.url).host;
    } catch {
      return id;
    }
  }
  if (source.kind === "plainboard") return `PlainBoard: ${source.query ?? id}`;
  return id;
}

export function everyText(seconds: number | null | undefined, t: (k: string, o?: Opts) => string): string | null {
  if (!seconds) return null;
  return seconds < 3600 ? t("dash.everyMin", { count: Math.round(seconds / 60) }) : t("dash.everyHour", { count: Math.round(seconds / 3600) });
}

/** Under each block: where its values come from, how often, and how old they are; or why they failed. */
function SourceLine({ id, pending }: { id: string; pending?: boolean }) {
  const { t } = useTranslation();
  const { spec, values, refresh } = useDash();
  const source = spec.sources?.[id];
  const value = values[id];
  const every = source?.kind === "static" ? null : everyText(value?.interval ?? source?.interval, t);
  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-x-2 text-fg-3" data-part="dash-source">
      <span className="font-mono">{source?.kind === "static" ? t("dash.static") : sourceLabel(id, source)}</span>
      {every && <span>· {every}</span>}
      {value?.running ? (
        <span className="flex items-center gap-1">· <Spinner className="size-3" /> {t("dash.refreshing")}</span>
      ) : (
        value?.at && <span title={exactTime(value.at)}>· {timeAgo(value.at)}</span>
      )}
      {value?.error && pending && value.data == null ? (
        <span className="basis-full">{t("dash.runsWhenApplied")}</span>
      ) : value?.error && (
        <span className="basis-full text-you-fg" title={value.error}>
          {t("dash.failed", { when: timeAgo(value.error_at) })}: <span className="line-clamp-2 inline">{value.error}</span>
          {refresh && (
            <button type="button" className="ml-2 underline underline-offset-2 hover:text-fg" onClick={() => refresh(id)}>
              {t("dash.retry")}
            </button>
          )}
        </span>
      )}
    </div>
  );
}

function Frame({ block, tools, children, bare }: { block: DashBlock; tools?: ReactNode; children: ReactNode; bare?: boolean }) {
  const { t } = useTranslation();
  const { changed } = useDash();
  const draft = changed.has(block.id);
  const tag = draft && <span className="rounded-sm px-1.5 text-fg-2 ring-1 ring-fg-3 ring-inset">{t("dash.draft")}</span>;
  return (
    <section data-part="dash-block" data-type={block.type} className={clsx("min-w-0", draft && "outline-2 outline-offset-4 outline-fg-3 outline-dashed")}>
      {bare ? (
        tag && <div className="mb-1 flex justify-end">{tag}</div>
      ) : (
        <header className="mb-2 flex min-h-7 items-center gap-2 rule-b pb-1">
          <h2 className="caps min-w-0 flex-1 truncate">{block.title}</h2>
          {tools}
          {tag}
        </header>
      )}
      {children}
      {block.source && <SourceLine id={block.source} pending={draft} />}
    </section>
  );
}

/* ---------- Blocks ---------- */

export function BlockView({ block }: { block: DashBlock }) {
  const { t } = useTranslation();
  const { values } = useDash();
  const o: Opts = block.options ?? {};
  const value = block.source ? values[block.source] : undefined;
  const data = block.source ? pick(value?.data, block.path) : undefined;
  const waiting = !!block.source && value?.data === undefined && !value?.error;
  const empty = waiting ? <p className="py-2 text-fg-3">{value?.running || !value ? t("dash.loading") : t("dash.noValues")}</p> : null;

  switch (block.type) {
    case "kpi":
      return (
        <Frame block={block} bare>
          <Kpi block={block} data={data} o={o} />
        </Frame>
      );
    case "line":
    case "area":
    case "bar":
      return (
        <Frame block={block}>
          {o.history ? <HistoryChart block={block} o={o} /> : empty ?? <XYChart kind={block.type} data={rows(data)} o={o} />}
        </Frame>
      );
    case "pie":
      return <Frame block={block}>{empty ?? <Pie data={rows(data)} o={o} />}</Frame>;
    case "heatmap":
      return <Frame block={block}>{empty ?? <Heatmap data={data} o={o} />}</Frame>;
    case "table":
      return <Frame block={block}>{empty ?? <Table data={rows(data)} o={o} />}</Frame>;
    case "list":
      return <Frame block={block}>{empty ?? <List data={data} />}</Frame>;
    case "status":
      return <Frame block={block}>{empty ?? <StatusLights data={data} strip={o.layout ? o.layout === "strip" : (block.w ?? 12) >= 12} />}</Frame>;
    case "progress":
      return <Frame block={block}>{empty ?? <Progress data={data} o={o} />}</Frame>;
    case "markdown":
      return (
        <Frame block={block}>
          {empty ?? <Markdown>{typeof data === "string" ? data : text(o.text ?? "")}</Markdown>}
        </Frame>
      );
    case "action":
      return (
        <Frame block={block}>
          {o.text && <p className="mb-2 text-fg-2">{text(o.text)}</p>}
          <ActionButtons o={o} />
        </Frame>
      );
    case "link":
      return (
        <Frame block={block}>
          <LinkBlock url={text(o.url ?? data)} label={o.label} embed={!!o.embed} height={num(o.height) ?? block.h ?? 320} />
        </Frame>
      );
    case "tickets":
      return <Frame block={block}>{empty ?? <Tickets data={rows(data)} />}</Frame>;
    case "log":
      return <Frame block={block}>{empty ?? <Log data={data} lines={num(o.lines) ?? 20} />}</Frame>;
    case "tabs":
      return <TabsBlock block={block} />;
    case "section":
      return (
        <Frame block={block}>
          <BlockGrid blocks={block.blocks ?? []} />
        </Frame>
      );
    case "group":
    case "row":
      return (
        <section className="min-w-0" data-part="dash-group">
          {block.title && <h2 className="caps mb-2 rule-b pb-1">{block.title}</h2>}
          <BlockGrid blocks={block.blocks ?? []} />
        </section>
      );
    default:
      return (
        <Frame block={block}>
          <p className="text-fg-3">{t("dash.unknownType", { type: block.type })}</p>
        </Frame>
      );
  }
}

function TabsBlock({ block }: { block: DashBlock }) {
  const tabs = block.tabs ?? [];
  const [index, setIndex] = useState(0);
  const current = tabs[Math.min(index, tabs.length - 1)];
  const short = tabs.length <= 4 && tabs.every((t) => t.title.length <= 14);
  const choice = tabs.map((t, i) => ({ value: i, label: t.title }));
  return (
    <Frame block={block} tools={short && <Segmented value={index} onChange={setIndex} options={choice} />}>
      {!short && <TabStrip titles={tabs.map((t) => t.title)} index={index} onChange={setIndex} className="mb-4" />}
      {current && <BlockGrid blocks={current.blocks} />}
    </Frame>
  );
}

/** Tabs: the current one on the 2px rule. */
export function TabStrip({ titles, index, onChange, className }: { titles: string[]; index: number; onChange: (i: number) => void; className?: string }) {
  return (
    <div role="tablist" className={clsx("scroll-thin flex gap-1 overflow-x-auto border-b border-line", className)} data-part="dash-tabs">
      {titles.map((title, i) => (
        <button
          key={i}
          type="button"
          role="tab"
          aria-selected={i === index}
          onClick={() => onChange(i)}
          className={clsx("-mb-px h-9 shrink-0 border-b-2 px-2.5 whitespace-nowrap touch:h-11", i === index ? "border-fg font-semibold" : "border-transparent text-fg-2 hover:text-fg")}
        >
          {title}
        </button>
      ))}
    </div>
  );
}

function useHistory(source: string | undefined, path: string | undefined, enabled: boolean, days = 30) {
  const { history } = useDash();
  return useQuery({
    queryKey: [...qk.dashValues(history?.pid ?? 0, history?.id ?? 0), "history", source, path, history?.filters, days],
    queryFn: () =>
      api.get<{ points: { at: string; value: number }[] }>(
        `/projects/${history!.pid}/dashboards/${history!.id}/history/${source}?filters=${encodeURIComponent(history!.filters)}&path=${encodeURIComponent(path ?? "")}&days=${days}`,
      ),
    enabled: enabled && !!history && !!source,
    staleTime: 60_000,
  });
}

function Kpi({ block, data, o }: { block: DashBlock; data: unknown; o: Opts }) {
  const obj = data && typeof data === "object" && !Array.isArray(data) ? (data as Row) : undefined;
  const value = obj ? obj.value : data;
  const status = obj?.status != null ? asStatus(obj.status) : thresholdStatus(num(value), o);
  const history = useHistory(block.source, block.path ? (obj ? `${block.path}.value` : block.path) : obj ? "value" : undefined, !!o.spark);
  const points = history.data?.points ?? [];
  return (
    <div className="min-w-0 border-b border-line py-2.5" data-part="dash-kpi">
      <div className="flex items-center gap-1.5 truncate text-fg-3">
        {status && <Mark status={status} />}
        {block.title}
      </div>
      <div className="flex items-end justify-between gap-2">
        <span className={clsx("font-extrabold whitespace-nowrap", status === "down" && "text-you-fg")}>{formatValue(value, o)}</span>
        {points.length > 1 && <Spark values={points.map((p) => p.value)} />}
      </div>
      {(obj?.hint != null || o.hint) && <div className="truncate text-fg-3">{text(obj?.hint ?? o.hint)}</div>}
    </div>
  );
}

function Spark({ values }: { values: number[] }) {
  const max = Math.max(...values),
    min = Math.min(...values);
  const pts = values.map((v, i) => `${(i / (values.length - 1)) * 60},${18 - ((v - min) / (max - min || 1)) * 16}`).join(" ");
  return (
    <svg viewBox="0 0 60 20" className="h-5 w-16 shrink-0 text-fg-2" aria-hidden>
      <polyline points={pts} fill="none" stroke="currentColor" strokeWidth={1.5} vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
    </svg>
  );
}

/** Series colours in a fixed order: the text colour first, then label hues that are neither the confirm green nor vermilion. */
const HUES = [250, 300, 75, 200, 340];
const seriesColor = (i: number) => (i === 0 ? "var(--fg)" : `oklch(var(--sq-l) var(--sq-c) ${HUES[(i - 1) % HUES.length]})`);

function looksLikeTime(v: unknown) {
  return typeof v === "string" && /^\d{4}-\d{2}-\d{2}/.test(v);
}
function axisLabel(v: unknown): string {
  if (looksLikeTime(v)) {
    const d = new Date(String(v));
    return String(v).length > 10 ? d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }
  return text(v);
}

function HistoryChart({ block, o }: { block: DashBlock; o: Opts }) {
  const { t } = useTranslation();
  const history = useHistory(block.source, block.path, true, num(o.days) ?? 30);
  if (history.isLoading) return <p className="py-2 text-fg-3">{t("dash.loading")}</p>;
  const data = (history.data?.points ?? []).map((p) => ({ at: p.at, value: p.value }));
  if (data.length < 2) return <p className="py-2 text-fg-3">{t("dash.historyEmpty")}</p>;
  return <XYChart kind={block.type} data={data} o={{ ...o, x: "at", y: ["value"], labels: { value: block.title } }} />;
}

function XYChart({ kind, data, o }: { kind: string; data: Row[]; o: Opts }) {
  const { t } = useTranslation();
  const [hover, setHover] = useState<number | null>(null);
  const x: string = o.x ?? (data[0] ? Object.keys(data[0]).find((k) => num(data[0][k]) === null) : undefined) ?? "x";
  const ys: string[] = (Array.isArray(o.y) ? o.y : o.y ? [o.y] : data[0] ? Object.keys(data[0]).filter((k) => k !== x && num(data[0][k]) !== null) : []).slice(0, 6);
  const name = (k: string) => text(o.labels?.[k] ?? k);
  const stacked = !!o.stacked && ys.length > 1;
  if (!data.length || !ys.length) return <p className="py-2 text-fg-3">{t("dash.noValues")}</p>;
  const val = (r: Row, k: string) => num(r[k]) ?? 0;
  const total = (r: Row) => ys.reduce((s, k) => s + val(r, k), 0);
  const max = Math.max(1e-9, ...data.map((r) => (stacked ? total(r) : Math.max(...ys.map((k) => val(r, k))))));
  const min = kind === "line" && !o.zero ? Math.min(0, ...data.flatMap((r) => ys.map((k) => val(r, k)))) : 0;
  const span = max - min || 1;
  const legend = ys.length > 1 && (
    <div className="mb-2 flex flex-wrap gap-3 text-fg-3">
      {ys.map((k, i) => (
        <span key={k} className="flex items-center gap-1.5">
          <span className="size-[7px] rounded-[1px]" style={{ background: seriesColor(i) }} />
          {name(k)}
        </span>
      ))}
    </div>
  );

  if (kind === "bar" && o.horizontal) {
    return (
      <figure className="min-w-0">
        {legend}
        <ul className="space-y-1.5">
          {data.map((r, i) => (
            <li key={i} className="grid grid-cols-[minmax(0,9rem)_1fr_auto] items-center gap-2">
              <span className="truncate text-fg-2">{axisLabel(r[x])}</span>
              <span className="flex h-2.5 gap-0.5">
                {ys.map((k, j) => (
                  <span key={k} className="h-full rounded-r-[2px]" style={{ width: `${(val(r, k) / max) * (stacked ? 100 : 100 / ys.length)}%`, background: seriesColor(j) }} />
                ))}
              </span>
              <span className="text-right tabular-nums">{ys.map((k) => formatValue(r[k], o)).join(" · ")}</span>
            </li>
          ))}
        </ul>
      </figure>
    );
  }

  const px = (i: number) => (data.length === 1 ? 50 : (i / (data.length - 1)) * 100);
  const py = (v: number) => 100 - ((v - min) / span) * 100;
  let base = data.map(() => 0);
  const layers = ys.map((k) => {
    const lower = base;
    const upper = data.map((r, i) => (stacked ? lower[i] : 0) + val(r, k));
    base = upper;
    return { k, lower: stacked ? lower : data.map(() => min), upper };
  });
  return (
    <figure className="min-w-0">
      {legend}
      <div className="relative" style={{ height: o.height ?? "9rem" }} onMouseLeave={() => setHover(null)}>
        {[0, 0.5, 1].map((f) => (
          <div key={f} className="absolute inset-x-0 border-t border-dashed border-line" style={{ top: `${f * 100}%` }} />
        ))}
        <span className="absolute top-0.5 left-0 z-[1] bg-bg pr-1 text-fg-3">{formatValue(max, o)}</span>
        {kind === "bar" ? (
          <div className="absolute inset-0 flex items-stretch gap-0.5">
            {data.map((r, i) => (
              <div key={i} className={clsx("flex min-w-0 flex-1 items-end justify-center gap-px", hover === i && "bg-sunk")}>
                {stacked ? (
                  <div className="flex h-full w-full max-w-4 flex-col-reverse gap-px">
                    {ys.map((k, j) => (
                      <div key={k} style={{ height: `${(val(r, k) / span) * 100}%`, background: seriesColor(j) }} className="min-h-0 shrink-0 last:rounded-t-[2px]" />
                    ))}
                  </div>
                ) : (
                  ys.map((k, j) => <div key={k} className="w-full max-w-3 rounded-t-[2px]" style={{ height: `${(Math.max(0, val(r, k) - min) / span) * 100}%`, minHeight: val(r, k) ? 2 : 0, background: seriesColor(j) }} />)
                )}
              </div>
            ))}
          </div>
        ) : (
          <svg viewBox="0 0 100 100" preserveAspectRatio="none" className="absolute inset-0 size-full overflow-visible" aria-hidden>
            {layers.map((l, j) => {
              const line = l.upper.map((v, i) => `${px(i)},${py(v)}`).join(" ");
              const back = l.lower.map((v, i) => `${px(i)},${py(v)}`).reverse().join(" ");
              return (
                <g key={l.k}>
                  {kind === "area" && <polygon points={`${line} ${back}`} style={{ fill: seriesColor(j), opacity: 0.14 }} />}
                  <polyline points={line} fill="none" style={{ stroke: seriesColor(j) }} strokeWidth={2} vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
                </g>
              );
            })}
            {hover !== null && <line x1={px(hover)} x2={px(hover)} y1={0} y2={100} className="stroke-fg-3" strokeWidth={1} vectorEffect="non-scaling-stroke" />}
          </svg>
        )}
        <div className="absolute inset-0 flex">
          {data.map((_, i) => (
            <div key={i} className="flex-1" onMouseEnter={() => setHover(i)} onClick={() => setHover(i)} />
          ))}
        </div>
        {hover !== null && (
          <div
            className="pointer-events-none absolute top-6 z-10 rounded-sm bg-bg px-2.5 py-1.5 whitespace-nowrap shadow-lg ring-1 ring-line-2"
            style={{ left: `${px(hover)}%`, transform: `translateX(-${px(hover)}%)` }}
          >
            <div className="font-medium">{axisLabel(data[hover][x])}</div>
            {ys.map((k, j) => (
              <div key={k} className="flex items-center gap-1.5 text-fg-2">
                {ys.length > 1 && <span className="size-[7px] rounded-[1px]" style={{ background: seriesColor(j) }} />}
                {name(k)}: <span className="font-semibold text-fg">{formatValue(data[hover][k], o)}</span>
              </div>
            ))}
          </div>
        )}
      </div>
      <div className="mt-1 flex justify-between gap-2 text-fg-3">
        <span>{axisLabel(data[0][x])}</span>
        {data.length > 2 && <span>{axisLabel(data[Math.floor(data.length / 2)][x])}</span>}
        <span>{axisLabel(data[data.length - 1][x])}</span>
      </div>
      <table className="sr-only">
        <tbody>
          {data.map((r, i) => (
            <tr key={i}>
              <td>{axisLabel(r[x])}</td>
              {ys.map((k) => (
                <td key={k}>{formatValue(r[k], o)}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </figure>
  );
}

function Pie({ data, o }: { data: Row[]; o: Opts }) {
  const { t } = useTranslation();
  const labelKey: string = o.label ?? "label";
  const valueKey: string = o.value ?? "value";
  const sorted = data.map((r) => ({ label: text(r[labelKey]), value: num(r[valueKey]) ?? 0 })).sort((a, b) => b.value - a.value);
  const parts = sorted.length > 5 ? [...sorted.slice(0, 4), { label: t("dash.other"), value: sorted.slice(4).reduce((s, p) => s + p.value, 0) }] : sorted;
  const sum = parts.reduce((s, p) => s + p.value, 0) || 1;
  let offset = 0;
  return (
    <figure className="flex min-w-0 flex-wrap items-center gap-6">
      <svg viewBox="0 0 42 42" className="size-32 shrink-0 -rotate-90" aria-hidden>
        <circle cx="21" cy="21" r="15.9" fill="none" className="stroke-line" strokeWidth="6" />
        {parts.map((p, i) => {
          const share = (p.value / sum) * 100;
          const el = <circle key={p.label} cx="21" cy="21" r="15.9" fill="none" style={{ stroke: seriesColor(i) }} strokeWidth="6" strokeDasharray={`${Math.max(0, share - 0.6)} ${100 - share + 0.6}`} strokeDashoffset={-offset} pathLength={100} />;
          offset += share;
          return el;
        })}
      </svg>
      <ul className="min-w-0 flex-1 divide-y divide-line">
        {parts.map((p, i) => (
          <li key={p.label} className="flex items-center gap-2 py-1">
            <span className="size-[7px] shrink-0 rounded-[1px]" style={{ background: seriesColor(i) }} />
            <span className="min-w-0 flex-1 truncate">{p.label}</span>
            <span className="tabular-nums">{formatValue(p.value, o)}</span>
            <span className="w-12 text-right text-fg-3 tabular-nums">{Math.round((p.value / sum) * 100)}%</span>
          </li>
        ))}
      </ul>
    </figure>
  );
}

function Heatmap({ data, o }: { data: unknown; o: Opts }) {
  const { t } = useTranslation();
  const d = (data ?? {}) as { x?: unknown[]; y?: unknown[]; values?: unknown[][] };
  const xs = d.x ?? [];
  const ys = d.y ?? [];
  const values = d.values ?? [];
  const max = Math.max(1e-9, ...values.flat().map((v) => num(v) ?? 0));
  if (!values.length) return <p className="py-2 text-fg-3">{t("dash.noValues")}</p>;
  return (
    <div className="scroll-thin overflow-x-auto">
      <table className="border-separate border-spacing-0.5">
        <thead>
          <tr>
            <th />
            {xs.map((x, i) => (
              <th key={i} className="px-0.5 font-normal text-fg-3">
                {text(x)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {values.map((row, j) => (
            <tr key={j}>
              <th className="pr-2 text-left font-normal whitespace-nowrap text-fg-3">{text(ys[j])}</th>
              {row.map((v, i) => (
                <td key={i} title={`${text(ys[j])} · ${text(xs[i])}: ${formatValue(v, o)}`} className="h-5 min-w-5 rounded-[2px] bg-line">
                  <div className="size-full min-h-5 rounded-[2px] bg-fg" style={{ opacity: ((num(v) ?? 0) / max) * 0.92 }} />
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

interface Column {
  key: string;
  label?: string;
  type?: "text" | "number" | "status" | "date" | "link" | "code";
  format?: "relative" | "datetime" | "date" | "time";
}

/** A cell's point in time: an ISO 8601 string or a Unix time (seconds or milliseconds); null if it is none. */
function timeOf(v: unknown): number | null {
  if (typeof v === "number" && Number.isFinite(v)) return v < 1e11 ? v * 1000 : v;
  if (typeof v !== "string" || !/^\d{4}-\d{2}-\d{2}/.test(v.trim())) return null;
  const ms = Date.parse(v.trim());
  return Number.isNaN(ms) ? null : ms;
}

function formatTime(ms: number, format: Column["format"]): string {
  const d = new Date(ms);
  const otherYear = d.getFullYear() !== new Date().getFullYear();
  const day: Intl.DateTimeFormatOptions = { day: "2-digit", month: "2-digit", ...(otherYear ? { year: "numeric" } : {}) };
  const clock: Intl.DateTimeFormatOptions = { hour: "2-digit", minute: "2-digit" };
  if (format === "date") return d.toLocaleDateString(undefined, day);
  if (format === "time") return d.toLocaleTimeString(undefined, clock);
  if (format === "datetime") return d.toLocaleString(undefined, { ...day, ...clock });
  return timeAgo(d.toISOString());
}

function Cell({ value, column, o }: { value: unknown; column: Column; o: Opts }) {
  switch (column.type) {
    case "number":
      return <>{formatValue(value, { ...o, ...(column as Opts) })}</>;
    case "status": {
      const status = asStatus(value);
      return (
        <span className="flex items-center gap-2">
          <Mark status={status} />
          <StatusWord status={status} />
        </span>
      );
    }
    case "date": {
      const ms = timeOf(value);
      if (ms === null) return <>{text(value)}</>;
      return <span title={new Date(ms).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}>{formatTime(ms, column.format)}</span>;
    }
    case "link": {
      const link = value && typeof value === "object" ? (value as Row) : { url: value };
      const url = text(link.url);
      return /^https?:\/\//.test(url) ? (
        <a href={url} target="_blank" rel="noreferrer" className="underline decoration-line-2 underline-offset-[3px] hover:decoration-current">
          {text(link.label ?? url)}
        </a>
      ) : (
        <>{text(link.label ?? url)}</>
      );
    }
    case "code":
      return <code className="font-mono">{text(value)}</code>;
    default:
      return <>{text(value)}</>;
  }
}

function Table({ data, o }: { data: Row[]; o: Opts }) {
  const { t } = useTranslation();
  const [query, setQuery] = useState("");
  const [sort, setSort] = useState<{ key: string; desc: boolean } | null>(null);
  const [page, setPage] = useState(0);
  const columns: Column[] = useMemo(
    () =>
      Array.isArray(o.columns) && o.columns.length
        ? o.columns.map((c: Column | string) => (typeof c === "string" ? { key: c } : c))
        : Object.keys(data[0] ?? {})
            .slice(0, 8)
            .map((key) => ({ key, type: num(data[0][key]) !== null && typeof data[0][key] === "number" ? "number" : "text" })),
    [o.columns, data],
  );
  // Columns without a type whose values are ISO timestamps sort by time, too.
  const timed = (c: Column) => c.type === "date" || ((!c.type || c.type === "text") && data.some((r) => r[c.key] != null && r[c.key] !== "") && data.every((r) => r[c.key] == null || r[c.key] === "" || (typeof r[c.key] === "string" && timeOf(r[c.key]) !== null)));
  const sortColumn = sort ? columns.find((c) => c.key === sort.key) : undefined;
  const byTime = sortColumn ? timed(sortColumn) : false;
  const filtered = query ? data.filter((r) => columns.some((c) => text(r[c.key]).toLowerCase().includes(query.toLowerCase()))) : data;
  const sorted = sort
    ? [...filtered].sort((a, b) => {
        const [x, y] = [a[sort.key], b[sort.key]];
        if (byTime) {
          const [p, q] = [timeOf(x), timeOf(y)];
          if (p === null || q === null) return p === q ? 0 : p === null ? 1 : -1;
          return sort.desc ? q - p : p - q;
        }
        const cmp = num(x) !== null && num(y) !== null ? num(x)! - num(y)! : text(x).localeCompare(text(y));
        return sort.desc ? -cmp : cmp;
      })
    : filtered;
  const size = num(o.page_size) ?? 0;
  const pages = size ? Math.max(1, Math.ceil(sorted.length / size)) : 1;
  const shown = size ? sorted.slice(Math.min(page, pages - 1) * size, (Math.min(page, pages - 1) + 1) * size) : sorted;
  return (
    <div>
      {o.search && <Input value={query} onChange={(e) => setQuery(e.target.value)} placeholder={t("dash.search")} aria-label={t("dash.search")} className="mb-2" />}
      <div className="scroll-thin overflow-x-auto">
        <table className="w-full tabular-nums">
          <thead>
            <tr className="border-b border-line-2 text-left text-fg-3 [&>th]:py-1.5 [&>th]:pr-4 [&>th]:font-normal [&>th]:whitespace-nowrap">
              {columns.map((c) => (
                <th key={c.key} className={clsx(c.type === "number" && "text-right")} aria-sort={sort?.key === c.key ? (sort.desc ? "descending" : "ascending") : undefined}>
                  <button type="button" className="hover:text-fg" onClick={() => setSort(sort?.key === c.key ? { key: c.key, desc: !sort.desc } : { key: c.key, desc: false })}>
                    {c.label ?? c.key}
                    {sort?.key === c.key && (sort.desc ? " ↓" : " ↑")}
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {shown.map((r, i) => (
              <tr key={i} className="hover:bg-sunk [&>td]:py-1.5 [&>td]:pr-4 [&>td]:whitespace-nowrap">
                {columns.map((c) => (
                  <td key={c.key} className={clsx(c.type === "number" && "text-right", c.type === "code" && "font-mono")}>
                    <Cell value={r[c.key]} column={c} o={o} />
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!shown.length && <p className="py-2 text-fg-3">{t("dash.noRows")}</p>}
      {pages > 1 && (
        <div className="mt-1 flex items-center justify-end gap-1 text-fg-3">
          <IconButton label={t("dash.previous")} disabled={page === 0} onClick={() => setPage(page - 1)}>
            <ChevronLeft className="size-4" />
          </IconButton>
          {t("dash.page", { page: Math.min(page, pages - 1) + 1, pages })}
          <IconButton label={t("dash.next")} disabled={page >= pages - 1} onClick={() => setPage(page + 1)}>
            <ChevronRight className="size-4" />
          </IconButton>
        </div>
      )}
    </div>
  );
}

function List({ data }: { data: unknown }) {
  const { t } = useTranslation();
  const items: Row[] = Array.isArray(data) ? data.map((r) => (r && typeof r === "object" ? (r as Row) : { text: r })) : [];
  if (!items.length) return <p className="py-2 text-fg-3">{t("dash.noRows")}</p>;
  const marks = items.some((r) => r.status != null);
  return (
    <ol className="divide-y divide-line">
      {items.map((r, i) => {
        const url = text(r.url);
        return (
          <li key={i} className="flex items-baseline gap-2.5 py-1.5">
            {marks && (
              <span className="w-3 shrink-0 self-center">
                {r.status != null && <Mark status={asStatus(r.status)} />}
              </span>
            )}
            <span className="min-w-0 flex-1">
              {/^https?:\/\//.test(url) ? (
                <a href={url} target="_blank" rel="noreferrer" className="hover:underline">
                  {text(r.text ?? r.title)}
                </a>
              ) : (
                text(r.text ?? r.title)
              )}
            </span>
            {r.at != null && (
              <span className="shrink-0 text-fg-3 tabular-nums" title={looksLikeTime(r.at) ? exactTime(text(r.at)) : undefined}>
                {looksLikeTime(r.at) ? timeAgo(text(r.at)) : text(r.at)}
              </span>
            )}
          </li>
        );
      })}
    </ol>
  );
}

function StatusLights({ data, strip }: { data: unknown; strip: boolean }) {
  const items = (Array.isArray(data) ? data : data && typeof data === "object" ? [data] : []).map((r) => r as Row);
  return (
    <ul className={clsx(strip ? "grid grid-cols-2 gap-x-6 @xl:grid-cols-3 @3xl:grid-cols-5" : "divide-y divide-line")} data-part="dash-status">
      {items.map((r, i) => {
        const status = asStatus(r.status);
        return (
          <li key={i} className={clsx("flex min-w-0 items-center gap-2.5 py-1.5", strip && "border-b border-line")} title={r.text != null ? text(r.text) : undefined}>
            <Mark status={status} />
            <span className="min-w-0 flex-1 truncate font-medium">{text(r.name ?? r.label)}</span>
            <StatusWord status={status} label={strip ? undefined : r.text != null ? text(r.text) : undefined} />
          </li>
        );
      })}
    </ul>
  );
}

function Progress({ data, o }: { data: unknown; o: Opts }) {
  const items: Row[] = Array.isArray(data) ? data.map((r) => (r && typeof r === "object" ? (r as Row) : { value: r })) : [data && typeof data === "object" ? (data as Row) : { value: data }];
  return (
    <div>
      {items.map((r, i) => {
        const value = num(r.value) ?? 0;
        const max = num(r.max) ?? num(o.max) ?? 100;
        const share = Math.min(1, Math.max(0, value / (max || 1)));
        const limit = num(o.warn) ?? 0.9;
        const full = share >= (limit > 1 ? limit / max : limit);
        const percent = max === 100 && !o.unit;
        return (
          <div key={i} className="py-1.5" data-part="dash-progress">
            <div className="flex justify-between gap-2">
              <span className="truncate">{text(r.label ?? o.label ?? "")}</span>
              <span className={clsx("whitespace-nowrap", full ? "font-semibold text-you-fg" : "text-fg-2")}>
                {percent ? `${formatValue(value, { decimals: 0 })}%` : `${formatValue(value, o)} / ${formatValue(max, o)}`}
              </span>
            </div>
            <div className="mt-1 h-1.5 rounded-[2px] bg-line">
              <div className={clsx("h-full rounded-[2px]", full ? "bg-you" : "bg-fg")} style={{ width: `${share * 100}%` }} />
            </div>
            {r.hint != null && <div className="mt-0.5 text-fg-3">{text(r.hint)}</div>}
          </div>
        );
      })}
    </div>
  );
}

function ActionButtons({ o }: { o: Opts }) {
  const { t } = useTranslation();
  const { runAction, actionName } = useDash();
  const list: Opts[] = Array.isArray(o.actions) ? o.actions : [o];
  return (
    <div className="flex flex-wrap gap-2" data-part="dash-actions">
      {list.map((a, i) => {
        const id = num(a.action_id);
        const name = id !== null ? actionName?.(id) : undefined;
        return (
          <Button
            key={i}
            size="sm"
            variant={i === 0 ? "primary" : "secondary"}
            icon={<Play className="size-3.5" />}
            disabled={!runAction || id === null || (actionName && !name)}
            title={!runAction ? t("actions.viewerHint") : actionName && !name ? t("actions.missing") : undefined}
            onClick={() => id !== null && runAction?.(id, a.values)}
          >
            {text(a.label ?? name ?? t("dash.runAction"))}
          </Button>
        );
      })}
    </div>
  );
}

function LinkBlock({ url, label, embed, height }: { url: string; label?: string; embed: boolean; height: number }) {
  const safe = /^https?:\/\//.test(url) || url.startsWith("/");
  if (!safe) return <p className="text-fg-3">{url || "–"}</p>;
  return embed ? (
    <iframe src={url} title={label || url} sandbox="allow-scripts allow-forms allow-popups" className="w-full rounded-sm ring-1 ring-line" style={{ height }} />
  ) : (
    <a href={url} target="_blank" rel="noreferrer" className="underline decoration-line-2 underline-offset-[3px] hover:decoration-current">
      {label || url}
    </a>
  );
}

function Tickets({ data }: { data: Row[] }) {
  const { t } = useTranslation();
  if (!data.length) return <p className="py-2 text-fg-3">{t("dash.noRows")}</p>;
  return (
    <ul className="divide-y divide-line">
      {data.map((r, i) => (
        <li key={i} className="flex items-baseline gap-2.5 py-1.5">
          <span className="shrink-0 text-fg-3 tabular-nums">
            <TicketText text={`#${text(r.number)}`} />
          </span>
          <span className={clsx("min-w-0 flex-1 truncate", r.priority === "urgent" ? "font-extrabold" : r.priority === "high" && "font-semibold")}>{text(r.title)}</span>
          {r.status != null && <span className="shrink-0 text-fg-3">{t(`taskStatus.${text(r.status)}`, { defaultValue: text(r.status) })}</span>}
        </li>
      ))}
    </ul>
  );
}

function Log({ data, lines }: { data: unknown; lines: number }) {
  const all = Array.isArray(data) ? data.map(text) : text(data).split("\n");
  return <pre className="scroll-thin max-h-80 overflow-auto rounded-sm bg-sunk p-2 font-mono whitespace-pre-wrap">{all.slice(-lines).join("\n")}</pre>;
}

/** "Updated 2 min ago · every 5 min" for the whole dashboard, with a button that refreshes all its sources. */
export function Updated({ values, spec, onRefresh, short }: { values: Record<string, DashValue>; spec: DashSpec; onRefresh?: () => void; short?: boolean }) {
  const { t } = useTranslation();
  const used = Object.keys(spec.sources ?? {}).filter((k) => spec.sources![k].kind !== "static");
  const ats = used.map((k) => values[k]?.at).filter(Boolean) as string[];
  const latest = ats.sort().pop();
  const intervals = used.map((k) => values[k]?.interval ?? spec.sources![k].interval).filter((n): n is number => !!n);
  const running = used.some((k) => values[k]?.running);
  const every = everyText(intervals.length ? Math.min(...intervals) : null, t);
  if (!used.length) return null;
  return (
    <span className="flex items-center gap-1 whitespace-nowrap text-fg-3" data-part="dash-updated">
      {running ? <Spinner className="size-3.5" /> : null}
      <span title={latest ? exactTime(latest) : undefined}>
        {latest ? (short ? timeAgo(latest) : t("dash.updated", { when: timeAgo(latest) })) : t("dash.notYet")}
        {!short && every && ` · ${every}`}
      </span>
      {onRefresh && (
        <IconButton label={t("dash.refresh")} onClick={onRefresh} disabled={running}>
          <RefreshCw className={clsx("size-4", running && "animate-spin")} />
        </IconButton>
      )}
    </span>
  );
}
