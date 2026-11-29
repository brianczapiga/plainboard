import clsx from "clsx";
import { Check, Clock, Globe, Languages, RotateCcw, X } from "lucide-react";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../../api/client";
import type { DocPage, DocSite, DocTranslationItem } from "../../../api/types";
import { Button, ErrorText, Field, Input, Select, Spinner, Textarea, Toggle } from "../../../components/ui";
import { formatDateTime, timeAgo } from "../../../lib/format";
import { diffLines } from "../../chat/ToolCode";
import { DocMarkdown } from "../DocMarkdown";
import { folded, languageLabel, TranslationDialog } from "../PageEditor";
import { base, rel, useDocOutline, useDocsRefresh, useDocVersion, useDocVersions, useRelease } from "../queries";

export type InfoTab = "settings" | "versions" | "languages";

/** The page's settings in plain words: where it is found, where it shows in the menu, what it describes. */
export function SettingsSection({ pid, site, page }: { pid: number; site: DocSite; page: DocPage }) {
  const { t } = useTranslation();
  const refresh = useDocsRefresh(pid);
  const release = useRelease();
  const outline = useDocOutline(pid, page.site_id);
  const [slug, setSlug] = useState(page.slug);
  const [paths, setPaths] = useState(page.paths.join("\n"));
  const [area, setArea] = useState(page.area_id ?? null);
  const [group, setGroup] = useState(page.group_id ?? null);
  const [humanOnly, setHumanOnly] = useState(!!page.human_only);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const areas = outline.data?.areas ?? [];
  const groups = (outline.data?.groups ?? []).filter((g) => area === null || g.area_id === null || g.area_id === area);
  const placeable = page.parent_id === null && areas.length + (outline.data?.groups.length ?? 0) > 0;
  const placed = area !== (page.area_id ?? null) || group !== (page.group_id ?? null);
  const list = paths.split("\n").map((p) => p.trim()).filter(Boolean);
  const dirty = slug !== page.slug || list.join("\n") !== page.paths.join("\n") || placed || humanOnly !== !!page.human_only;
  const address = `${(site.url ?? "").replace(/\/+$/, "")}/${page.path.replace(/[^/]+$/, "")}${slug}`;
  return (
    <div className="space-y-5">
      <Field label={t("docs.ed.info.address")} hint={t("docs.ed.info.addressHint")}>
        <Input value={slug} onChange={(e) => setSlug(e.target.value.toLowerCase().replace(/[^a-z0-9-]/g, "-"))} />
      </Field>
      <p className="-mt-3 flex items-center gap-1.5 truncate text-fg-3">
        <Globe className="size-3.5 shrink-0" />
        <span className="truncate">{address}</span>
      </p>
      {placeable && (
        <>
          <Field label={t("docs.ed.info.area")} hint={t("docs.ed.info.areaHint")}>
            <Select
              value={area ?? ""}
              aria-label={t("docs.ed.info.area")}
              onChange={(e) => {
                const next = e.target.value ? Number(e.target.value) : null;
                setArea(next);
                const g = outline.data?.groups.find((x) => x.id === group);
                if (g && g.area_id !== null && g.area_id !== next) setGroup(null);
              }}
            >
              <option value="">{t("docs.ed.info.everyArea")}</option>
              {areas.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.title}
                </option>
              ))}
            </Select>
          </Field>
          <Field label={t("docs.ed.info.group")} hint={t("docs.ed.info.groupHint")}>
            <Select
              value={group ?? ""}
              aria-label={t("docs.ed.info.group")}
              onChange={(e) => {
                const next = e.target.value ? Number(e.target.value) : null;
                setGroup(next);
                const g = outline.data?.groups.find((x) => x.id === next);
                if (g?.area_id != null) setArea(g.area_id);
              }}
            >
              <option value="">{t("docs.ed.info.noGroup")}</option>
              {groups.map((g) => (
                <option key={g.id} value={g.id}>
                  {g.title}
                </option>
              ))}
            </Select>
          </Field>
        </>
      )}
      <div className="space-y-1">
        <Toggle checked={humanOnly} onChange={setHumanOnly} label={t("docs.page.humanOnly")} />
        <p className="text-fg-3">{t("docs.ed.info.humanOnlyHint")}</p>
      </div>
      <Field label={t("docs.ed.info.paths")} hint={t("docs.ed.info.pathsHint")}>
        <Textarea rows={2} value={paths} onChange={(e) => setPaths(e.target.value)} placeholder="app/plainboard/services/docs.py" className="font-mono" />
      </Field>
      <div className="flex items-center gap-3">
        <Button
          variant="primary"
          disabled={!dirty}
          loading={busy}
          onClick={async () => {
            setBusy(true);
            setError(null);
            try {
              await api.patch(rel(`${base(pid)}/pages/${page.id}`, release), { ...(slug !== page.slug ? { slug } : {}), ...(placed ? { area_id: area, group_id: group } : {}), ...(humanOnly !== !!page.human_only ? { human_only: humanOnly } : {}), paths: list });
              await refresh();
              setSaved(true);
            } catch (e) {
              setError(e);
            } finally {
              setBusy(false);
            }
          }}
        >
          {t("docs.ed.info.save")}
        </Button>
        <span className={clsx(dirty ? "text-fg-2" : "text-ok")}>{dirty ? t("docs.ed.info.notSaved") : saved ? t("settingsPage.saved") : ""}</span>
        <ErrorText error={error} />
      </div>
    </div>
  );
}

/** Earlier versions as a list of who changed what when; one opens with its changes in words, and comes back with one click. */
export function VersionsSection({ pid, page, canWrite, onRestored }: { pid: number; page: DocPage; canWrite: boolean; onRestored?: () => void }) {
  const { t } = useTranslation();
  const versions = useDocVersions(pid, page.id, true);
  const list = versions.data ?? [];
  const [chosen, setChosen] = useState<number | null>(null);
  const [confirm, setConfirm] = useState(false);
  const index = Math.max(0, list.findIndex((v) => v.id === chosen));
  const version = list[index];
  const before = list[index + 1];
  const a = useDocVersion(pid, page.id, before?.id ?? null);
  const b = useDocVersion(pid, page.id, version?.id ?? null);
  const refresh = useDocsRefresh(pid);
  const release = useRelease();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const rows = useMemo(() => (b.data ? folded(diffLines(a.data?.body ?? "", b.data.body ?? "")) : []), [a.data, b.data]);
  if (versions.isLoading) return <Spinner />;
  return (
    <div className="space-y-4">
      <p className="text-fg-2">{t("docs.ed.versions.intro")}</p>
      <ol className="border-y border-line">
        {list.map((v, i) => (
          <li key={v.id}>
            <button
              type="button"
              onClick={() => {
                setChosen(v.id);
                setConfirm(false);
              }}
              className={clsx("flex w-full items-start gap-3 border-b border-line px-2.5 py-2 text-left last:border-0 touch:py-3", v.id === version?.id ? "bg-sunk" : "hover:bg-sunk")}
            >
              <span className={clsx("mt-1.5 size-2 shrink-0 rounded-full", i === 0 ? "bg-ok" : "border border-fg-3")} aria-hidden />
              <span className="min-w-0 flex-1">
                <span className="flex items-center justify-between gap-2">
                  <span className="truncate font-medium">{i === 0 ? t("docs.ed.versions.now") : timeAgo(v.created_at)}</span>
                  <span className="shrink-0 text-fg-3">{formatDateTime(v.created_at)}</span>
                </span>
                <span className="block text-fg-2">{v.reason || t("docs.ed.versions.noReason")}</span>
                <span className="block text-fg-3">{t("docs.ed.versions.by", { who: v.author || "–" })}</span>
              </span>
            </button>
          </li>
        ))}
      </ol>
      {version && (
        <div className="space-y-3">
          <h3 className="caps rule-b pb-1">{before ? t("docs.ed.versions.whatChanged") : t("docs.ed.versions.first")}</h3>
          {b.data && a.data && a.data.title !== b.data.title && (
            <p>
              {t("docs.ed.versions.renamed")} <span className="bg-del/15 px-1 text-del line-through">{a.data.title}</span> → <span className="bg-ok/15 px-1 text-ok">{b.data.title}</span>
            </p>
          )}
          {b.isLoading || (before && a.isLoading) ? (
            <Spinner />
          ) : (
            <div className="space-y-0.5">
              {rows.length === 0 && <p className="text-fg-3">{t("docs.ed.versions.noChange")}</p>}
              {groups(rows).map((g, i) =>
                g.k === "fold" ? (
                  <p key={i} className="py-1 text-fg-3">
                    {t("docs.ed.versions.same", { count: g.count })}
                  </p>
                ) : g.k === " " ? (
                  <p key={i} className="py-1 text-fg-3">
                    {t("docs.ed.versions.same", { count: g.lines.length })}
                  </p>
                ) : (
                  <div key={i} className={clsx("my-1 border-l-2 py-1 pl-3", g.k === "+" ? "border-ok bg-ok/10" : "border-del bg-del/10")}>
                    <p className={clsx("font-semibold", g.k === "+" ? "text-ok" : "text-del")}>{t(g.k === "+" ? "docs.ed.versions.added" : "docs.ed.versions.removed")}</p>
                    <div className={clsx(g.k === "-" && "opacity-70")}>
                      <DocMarkdown text={g.lines.join("\n")} />
                    </div>
                  </div>
                ),
              )}
            </div>
          )}
          {canWrite && index > 0 && (
            <div className="space-y-2 border-t border-line pt-3">
              {confirm ? (
                <>
                  <p>{t("docs.ed.versions.confirm", { when: formatDateTime(version.created_at) })}</p>
                  <div className="flex flex-wrap gap-2">
                    <Button
                      variant="primary"
                      icon={<RotateCcw className="size-4" />}
                      loading={busy}
                      onClick={async () => {
                        setBusy(true);
                        setError(null);
                        try {
                          await api.post(rel(`${base(pid)}/pages/${page.id}/versions/${version.id}/restore`, release));
                          await refresh();
                          onRestored?.();
                        } catch (e) {
                          setError(e);
                        } finally {
                          setBusy(false);
                        }
                      }}
                    >
                      {t("docs.ed.versions.yes")}
                    </Button>
                    <Button variant="ghost" onClick={() => setConfirm(false)}>
                      {t("common.cancel")}
                    </Button>
                  </div>
                </>
              ) : (
                <Button icon={<RotateCcw className="size-4" />} onClick={() => setConfirm(true)}>
                  {t("docs.ed.versions.restore")}
                </Button>
              )}
              <ErrorText error={error} />
            </div>
          )}
        </div>
      )}
    </div>
  );
}

type Group = { k: "fold"; count: number } | { k: "+" | "-" | " "; lines: string[] };

/** Diff rows as blocks: what went and what came are shown as the page draws them, unchanged text as a count. */
function groups(rows: ReturnType<typeof folded>): Group[] {
  const out: Group[] = [];
  for (const r of rows) {
    if (r.k === "gap") continue;
    if (r.k === "fold") {
      const last = out[out.length - 1];
      if (last?.k === " ") out[out.length - 1] = { k: "fold", count: last.lines.length + r.count };
      else out.push({ k: "fold", count: r.count });
      continue;
    }
    const last = out[out.length - 1];
    if (r.k === " " && last?.k === "fold") last.count += 1;
    else if (last && last.k === r.k) last.lines.push(r.c);
    else out.push({ k: r.k, lines: [r.c] });
  }
  return out.filter((g) => g.k === "fold" || g.lines.some((l) => l.trim()));
}

const STATE = {
  current: { icon: <Check className="size-4 text-ok" />, key: "current" },
  outdated: { icon: <Clock className="size-4 text-fg-2" />, key: "outdated" },
  missing: { icon: <span className="size-3 rounded-full border border-dashed border-fg-3" />, key: "missing" },
  failed: { icon: <X className="size-4 text-you-fg" />, key: "failed" },
} as const;

/** One line per language: is it up to date, and what happens next, in words. */
export function LanguagesSection({ pid, site, page, canWrite }: { pid: number; site: DocSite; page: DocPage; canWrite: boolean }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState<string | null>(null);
  const [asked, setAsked] = useState(false);
  if (page.translations.length === 0) {
    return (
      <div className="flex items-start gap-3 text-fg-2">
        <Languages className="mt-0.5 size-4 shrink-0" />
        <p>{t("docs.ed.lang.none")}</p>
      </div>
    );
  }
  const stale = page.translations.some((tr) => tr.state !== "current");
  return (
    <div className="space-y-4">
      <p className="text-fg-2">{t("docs.ed.lang.intro", { language: languageLabel(site.language ?? "en") })}</p>
      <ul className="border-y border-line">
        {page.translations.map((tr) => (
          <LanguageRow key={tr.lang} tr={tr} onOpen={() => setOpen(tr.lang)} />
        ))}
      </ul>
      {canWrite && site.translator && stale && (
        <Button
          disabled={asked}
          icon={<Languages className="size-4" />}
          onClick={async () => {
            await api.post(`${base(pid)}/sites/${site.id}/translate`);
            setAsked(true);
          }}
        >
          {t(asked ? "docs.ed.lang.asked" : "docs.ed.lang.now")}
        </Button>
      )}
      {open && <TranslationDialog pid={pid} site={site} page={page} lang={open} canWrite={canWrite} onClose={() => setOpen(null)} />}
    </div>
  );
}

function LanguageRow({ tr, onOpen }: { tr: DocTranslationItem; onOpen: () => void }) {
  const { t } = useTranslation();
  const s = STATE[tr.state];
  return (
    <li className="flex items-center gap-3 border-b border-line px-2.5 py-2 last:border-0">
      <span className="flex size-5 shrink-0 items-center justify-center">{s.icon}</span>
      <span className="min-w-0 flex-1">
        <span className="block font-medium">
          {languageLabel(tr.lang)} · <span className={clsx(tr.state === "failed" ? "text-you-fg" : tr.state === "current" ? "text-ok" : "text-fg-2")}>{t(`docs.ed.lang.state.${s.key}`)}</span>
        </span>
        <span className="block text-fg-3">{t(`docs.ed.lang.hint.${s.key}`)}{tr.translated_at ? ` ${t("docs.ed.lang.when", { when: timeAgo(tr.translated_at) })}` : ""}</span>
      </span>
      <Button size="sm" onClick={onOpen}>
        {t("docs.ed.lang.open")}
      </Button>
    </li>
  );
}
