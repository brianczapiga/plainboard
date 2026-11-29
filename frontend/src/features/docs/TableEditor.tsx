import clsx from "clsx";
import { AlignCenter, AlignLeft, AlignRight, Plus, X } from "lucide-react";
import { useEffect, useRef, useState, type ClipboardEvent, type KeyboardEvent } from "react";
import { useTranslation } from "react-i18next";
import { Button, IconButton, Modal, Textarea } from "../../components/ui";

export type Align = "" | "left" | "center" | "right";
export interface TableData {
  rows: string[][];
  align: Align[];
}
/** A Markdown table in a text: where it stands and what it holds. */
export interface FoundTable extends TableData {
  start: number;
  end: number;
}

const SEPARATOR = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

function cells(line: string): string[] {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
  return s.split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
}

/** The Markdown table the cursor at `pos` stands in, if any. */
export function findTable(value: string, pos: number): FoundTable | null {
  const lines = value.split("\n");
  const starts: number[] = [];
  let at = 0;
  for (const l of lines) {
    starts.push(at);
    at += l.length + 1;
  }
  const i = starts.findLastIndex((s) => s <= pos);
  const isRow = (n: number) => n >= 0 && n < lines.length && lines[n].includes("|") && lines[n].trim() !== "";
  if (!isRow(i)) return null;
  let first = i;
  while (isRow(first - 1)) first--;
  let last = i;
  while (isRow(last + 1)) last++;
  if (last - first < 1 || !SEPARATOR.test(lines[first + 1])) return null;
  const align: Align[] = cells(lines[first + 1]).map((c) => (c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : c.startsWith(":") ? "left" : ""));
  const raw = [lines[first], ...lines.slice(first + 2, last + 1)].map(cells);
  const width = Math.max(align.length, ...raw.map((r) => r.length));
  const rows = raw.map((r) => Array.from({ length: width }, (_, c) => r[c] ?? ""));
  return { rows, align: Array.from({ length: width }, (_, c) => align[c] ?? ""), start: starts[first], end: starts[last] + lines[last].length };
}

/** Clean Markdown: pipes escaped, line breaks as spaces, columns padded, empty rows left out. */
export function tableMarkdown({ rows, align }: TableData): string {
  const clean = rows.map((r) => r.map((c) => c.replace(/\r?\n/g, " ").trim().replace(/\|/g, "\\|")));
  const kept = [clean[0], ...clean.slice(1).filter((r) => r.some((c) => c))];
  const widths = align.map((_, c) => Math.max(3, ...kept.map((r) => r[c].length)));
  const line = (r: string[]) => `| ${r.map((c, i) => (align[i] === "right" ? c.padStart(widths[i]) : align[i] === "center" ? c.padStart(Math.floor((widths[i] + c.length) / 2)).padEnd(widths[i]) : c.padEnd(widths[i]))).join(" | ")} |`;
  const sep = `| ${align.map((a, i) => (a === "center" ? `:${"-".repeat(widths[i] - 2)}:` : a === "right" ? `${"-".repeat(widths[i] - 1)}:` : a === "left" ? `:${"-".repeat(widths[i] - 1)}` : "-".repeat(widths[i]))).join(" | ")} |`;
  return [line(kept[0]), sep, ...kept.slice(1).map(line)].join("\n");
}

/** Tab-separated text as a spreadsheet copies it; quoted cells may hold tabs, line breaks and doubled quotes. */
function parseTsv(text: string): string[][] {
  const rows: string[][] = [[]];
  let cell = "";
  let quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"' && text[i + 1] === '"') {
        cell += '"';
        i++;
      } else if (ch === '"') quoted = false;
      else cell += ch;
    } else if (ch === '"' && cell === "") quoted = true;
    else if (ch === "\t") {
      rows[rows.length - 1].push(cell);
      cell = "";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i++;
      rows[rows.length - 1].push(cell);
      cell = "";
      rows.push([]);
    } else cell += ch;
  }
  rows[rows.length - 1].push(cell);
  while (rows.length > 1 && rows[rows.length - 1].every((c) => c === "")) rows.pop();
  return rows;
}

const NEXT_ALIGN: Record<Align, Align> = { "": "center", left: "center", center: "right", right: "" };
const empty = (n: number) => Array.from({ length: n }, () => "");

/** A table to fill in like a spreadsheet: the first row is the header, Tab and Enter walk the cells, a pasted
 * range from a spreadsheet fills several at once. Gives back clean Markdown. */
export function TableEditor({ initial, onClose, onSave }: { initial: TableData | null; onClose: () => void; onSave: (markdown: string) => void }) {
  const { t } = useTranslation();
  const [rows, setRows] = useState<string[][]>(() => initial?.rows.map((r) => [...r]) ?? [empty(3), empty(3), empty(3)]);
  const [align, setAlign] = useState<Align[]>(() => initial?.align ?? empty(3).map(() => "" as Align));
  const cellRefs = useRef(new Map<string, HTMLTextAreaElement>());
  const focusNext = useRef<[number, number] | null>([0, 0]);
  const cols = align.length;

  useEffect(() => {
    const at = focusNext.current;
    if (!at) return;
    focusNext.current = null;
    const el = cellRefs.current.get(`${at[0]}:${at[1]}`);
    el?.focus();
    el?.select();
  });

  const setCell = (r: number, c: number, v: string) => setRows((rs) => rs.map((row, i) => (i === r ? row.map((x, j) => (j === c ? v : x)) : row)));
  const addRow = (at = rows.length) => setRows((rs) => [...rs.slice(0, at), empty(cols), ...rs.slice(at)]);
  const addColumn = () => {
    setRows((rs) => rs.map((r) => [...r, ""]));
    setAlign((a) => [...a, ""]);
    focusNext.current = [0, cols];
  };
  const removeRow = (r: number) => setRows((rs) => rs.filter((_, i) => i !== r));
  const removeColumn = (c: number) => {
    setRows((rs) => rs.map((r) => r.filter((_, j) => j !== c)));
    setAlign((a) => a.filter((_, j) => j !== c));
  };

  const go = (r: number, c: number) => {
    if (r < rows.length) return cellRefs.current.get(`${r}:${c}`)?.focus();
    focusNext.current = [r, c];
    addRow();
  };
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>, r: number, c: number) => {
    if (e.key === "Tab" && !e.ctrlKey && !e.altKey && !e.metaKey) {
      const i = r * cols + c + (e.shiftKey ? -1 : 1);
      if (i < 0) return;
      e.preventDefault();
      go(Math.floor(i / cols), i % cols);
    } else if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      go(r + 1, c);
    }
  };
  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>, r: number, c: number) => {
    const text = e.clipboardData.getData("text/plain");
    if (!/[\t\n]/.test(text.replace(/\r?\n$/, ""))) return;
    e.preventDefault();
    const grid = parseTsv(text.replace(/\r?\n$/, ""));
    const width = Math.max(cols, c + Math.max(...grid.map((g) => g.length)));
    setAlign((a) => [...a, ...empty(width - a.length).map(() => "" as Align)]);
    setRows((rs) => {
      const next = rs.map((row) => [...row, ...empty(width - row.length)]);
      while (next.length < r + grid.length) next.push(empty(width));
      grid.forEach((g, i) => g.forEach((v, j) => (next[r + i][c + j] = v.replace(/\r?\n/g, " "))));
      return next;
    });
  };

  const alignIcon = (a: Align) => (a === "center" ? <AlignCenter className="size-4" /> : a === "right" ? <AlignRight className="size-4" /> : <AlignLeft className="size-4" />);
  return (
    <Modal
      open
      onClose={onClose}
      title={initial ? t("docs.tableEditor.editTitle") : t("docs.tableEditor.title")}
      width="max-w-4xl"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {t("common.cancel")}
          </Button>
          <Button variant="primary" disabled={cols === 0} onClick={() => onSave(tableMarkdown({ rows, align }))}>
            {initial ? t("docs.tableEditor.apply") : t("docs.tableEditor.insert")}
          </Button>
        </>
      }
    >
      <div className="space-y-3">
        <p className="text-fg-2">{t("docs.tableEditor.hint")}</p>
        <div className="scroll-thin overflow-x-auto pb-1">
          <table className="border-separate border-spacing-1">
            <thead>
              <tr>
                {align.map((a, c) => (
                  <th key={c} className="p-0 font-normal">
                    <div className="flex items-center justify-between">
                      <IconButton label={t("docs.tableEditor.align", { col: c + 1, align: t(`docs.tableEditor.alignment.${a || "left"}`) })} onClick={() => setAlign((al) => al.map((x, j) => (j === c ? NEXT_ALIGN[x] : x)))}>
                        {alignIcon(a)}
                      </IconButton>
                      <IconButton label={t("docs.tableEditor.removeColumn", { col: c + 1 })} disabled={cols === 1} onClick={() => removeColumn(c)}>
                        <X className="size-4" />
                      </IconButton>
                    </div>
                  </th>
                ))}
                <th className="p-0" />
              </tr>
            </thead>
            <tbody>
              {rows.map((row, r) => (
                <tr key={r}>
                  {row.map((v, c) => (
                    <td key={c} className="min-w-36 p-0 align-top">
                      <Textarea
                        ref={(el) => {
                          if (el) cellRefs.current.set(`${r}:${c}`, el);
                          else cellRefs.current.delete(`${r}:${c}`);
                        }}
                        rows={1}
                        value={v}
                        aria-label={r === 0 ? t("docs.tableEditor.headerCell", { col: c + 1 }) : t("docs.tableEditor.cell", { row: r, col: c + 1 })}
                        placeholder={r === 0 ? t("docs.tableEditor.headerPlaceholder") : undefined}
                        onChange={(e) => setCell(r, c, e.target.value.replace(/\r?\n/g, " "))}
                        onKeyDown={(e) => onKey(e, r, c)}
                        onPaste={(e) => onPaste(e, r, c)}
                        className={clsx("max-h-40", r === 0 && "bg-sunk font-semibold", { center: "text-center", right: "text-right", left: "", "": "" }[align[c]])}
                      />
                    </td>
                  ))}
                  <td className="p-0 align-top">
                    {r > 0 && (
                      <IconButton label={t("docs.tableEditor.removeRow", { row: r })} disabled={rows.length === 2} onClick={() => removeRow(r)}>
                        <X className="size-4" />
                      </IconButton>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" icon={<Plus className="size-3.5" />} onClick={() => go(rows.length, 0)}>
            {t("docs.tableEditor.addRow")}
          </Button>
          <Button size="sm" icon={<Plus className="size-3.5" />} onClick={addColumn}>
            {t("docs.tableEditor.addColumn")}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
