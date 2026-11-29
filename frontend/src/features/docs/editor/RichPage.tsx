import clsx from "clsx";
import { ChevronDown, ChevronLeft, Code2, ExternalLink, Info, Plus, Bold, Italic, Link2, List, ListOrdered } from "lucide-react";
import { useEditorState, type Editor } from "@tiptap/react";
import type { DocPage, DocSite } from "../../../api/types";
import { useRef, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Button, IconButton, Modal, Segmented, Select } from "../../../components/ui";
import { timeAgo } from "../../../lib/format";
import { useDismiss, useMediaQuery } from "../../../lib/hooks";
import { MarkdownArea, Toolbar } from "../PageEditor";
import { releaseHref, releaseOf, useRelease } from "../queries";
import { LanguagesSection, SettingsSection, VersionsSection, type InfoTab } from "./PageInfo";
import { BlockMenu, RichEditor, TableBar, useBlockItems, type RichApi } from "./RichEditor";

export type RichPageProps = {
  pid: number;
  site: DocSite;
  page: DocPage;
  canWrite: boolean;
  title: string;
  setTitle: (v: string) => void;
  body: string;
  setBody: (v: string) => void;
  onBack?: () => void;
  /** Released version, outdated mark, saved meanwhile: what the page tells before its text. */
  notices: ReactNode;
  /** The row that saves, at the foot. */
  saveBar: ReactNode;
};

function SiteLink({ p }: { p: RichPageProps }) {
  const { t } = useTranslation();
  const version = releaseOf(p.site, useRelease());
  if (!p.site.published) return null;
  return (
    <a href={`${releaseHref(p.site, version)}${p.page.path}`} target="_blank" rel="noreferrer" title={t("docs.page.onSite")} aria-label={t("docs.page.onSite")} className="inline-flex size-7 items-center justify-center rounded-sm text-fg-3 hover:bg-sunk hover:text-fg touch:size-11">
      <ExternalLink className="size-4" />
    </a>
  );
}

/** The page's settings, versions and languages under three plain tabs. */
function InfoPanel({ p, tab, setTab, onRestored }: { p: RichPageProps; tab: InfoTab; setTab: (t: InfoTab) => void; onRestored: () => void }) {
  const { t } = useTranslation();
  return (
    <div className="space-y-4">
      <Segmented
        value={tab}
        onChange={setTab}
        aria-label={t("docs.ed.info.title")}
        options={[
          { value: "settings", label: t("docs.ed.info.settings") },
          { value: "versions", label: t("docs.ed.info.versions", { count: p.page.versions }) },
          { value: "languages", label: t("docs.ed.info.languages") },
        ]}
      />
      {tab === "settings" && <SettingsSection pid={p.pid} site={p.site} page={p.page} />}
      {tab === "versions" && <VersionsSection pid={p.pid} page={p.page} canWrite={p.canWrite} onRestored={onRestored} />}
      {tab === "languages" && <LanguagesSection pid={p.pid} site={p.site} page={p.page} canWrite={p.canWrite} />}
    </div>
  );
}

const STYLES = [
  ["p", "docs.ed.style.text"],
  ["2", "docs.ed.style.heading"],
  ["3", "docs.ed.style.subheading"],
  ["4", "docs.ed.style.small"],
] as const;

function ToolbarA({ api, onMarkdown }: { api: RichApi; onMarkdown: () => void }) {
  const { t } = useTranslation();
  const editor = api.editor as Editor;
  const s = useEditorState({
    editor,
    selector: ({ editor: e }) => ({
      level: e.isActive("heading") ? String(e.getAttributes("heading").level) : "p",
      bold: e.isActive("bold"),
      italic: e.isActive("italic"),
      link: e.isActive("link"),
      bullet: e.isActive("bulletList"),
      ordered: e.isActive("orderedList"),
      table: e.isActive("table"),
    }),
  });
  const items = useBlockItems(api.pick, api.link);
  const [menu, setMenu] = useState<{ top: number; left: number } | null>(null);
  const ref = useRef<HTMLDivElement>(null);
  useDismiss(ref, !!menu, () => setMenu(null));
  const b = (on: boolean, label: string, icon: ReactNode, run: () => void, wide = false) =>
    wide ? (
      <Button key={label} variant="ghost" icon={icon} aria-pressed={on} title={label} aria-label={label} onClick={run} className={clsx("shrink-0 !px-2", on && "bg-sunk text-fg")}>
        <span className="hidden lg:inline">{label}</span>
      </Button>
    ) : (
      <IconButton key={label} label={label} aria-pressed={on} onClick={run} className={clsx("shrink-0", on && "bg-sunk text-fg")}>
        {icon}
      </IconButton>
    );
  return (
    <div className="sticky top-0 z-10 border-b border-line bg-bg">
      <div className="scroll-thin flex items-center gap-1 overflow-x-auto px-2 py-1 sm:px-3">
        <Select
          value={s.level}
          aria-label={t("docs.ed.style.label")}
          onChange={(e) => (e.target.value === "p" ? editor.chain().focus().setParagraph().run() : editor.chain().focus().setHeading({ level: Number(e.target.value) as 2 | 3 | 4 }).run())}
          className="!w-36 shrink-0"
        >
          {STYLES.map(([v, k]) => (
            <option key={v} value={v}>
              {t(k)}
            </option>
          ))}
        </Select>
        <span aria-hidden className="mx-1 h-5 w-px shrink-0 bg-line-2" />
        {b(s.bold, t("docs.tool.bold"), <Bold className="size-4" />, () => editor.chain().focus().toggleBold().run())}
        {b(s.italic, t("docs.tool.italic"), <Italic className="size-4" />, () => editor.chain().focus().toggleItalic().run())}
        {b(s.link, t("docs.tool.link"), <Link2 className="size-4" />, api.link, true)}
        <span aria-hidden className="mx-1 h-5 w-px shrink-0 bg-line-2" />
        {b(s.bullet, t("docs.tool.list"), <List className="size-4" />, () => editor.chain().focus().toggleBulletList().run(), true)}
        {b(s.ordered, t("docs.tool.numbered"), <ListOrdered className="size-4" />, () => editor.chain().focus().toggleOrderedList().run(), true)}
        <span aria-hidden className="mx-1 h-5 w-px shrink-0 bg-line-2" />
        <div ref={ref} className="contents">
          <Button
            icon={<Plus className="size-4" />}
            aria-expanded={!!menu}
            onClick={(e) => {
              const r = e.currentTarget.getBoundingClientRect();
              setMenu(menu ? null : { top: r.bottom + 4, left: Math.max(8, Math.min(r.left, document.documentElement.clientWidth - 296)) });
            }}
            className="shrink-0"
          >
            {t("docs.ed.insert")}
            <ChevronDown className="size-3.5" />
          </Button>
          {menu && (
            <BlockMenu
              items={items}
              style={{ position: "fixed", ...menu }}
              onPick={(i) => {
                setMenu(null);
                i.run(editor);
              }}
            />
          )}
        </div>
        <span className="flex-1" />
        <Button size="sm" variant="ghost" icon={<Code2 className="size-3.5" />} onClick={onMarkdown} className="shrink-0" title={t("docs.ed.markdownHint")}>
          {t("docs.ed.markdown")}
        </Button>
      </div>
      {s.table && (
        <div className="flex items-center gap-2 border-t border-line px-2 py-1 sm:px-3">
          <span className="shrink-0 text-fg-3">{t("docs.ed.table.title")}</span>
          <TableBar editor={editor} />
        </div>
      )}
    </div>
  );
}

/** The doc page editor (#203): the page as it looks, written like in a word processor, with Markdown one click away
 * for those who want it, and the page's settings, versions and languages in a panel of plain words. */
export function RichPage(p: RichPageProps) {
  const { t } = useTranslation();
  const wide = useMediaQuery("(min-width: 1280px)");
  const [info, setInfo] = useState<InfoTab | null>(null);
  const [md, setMd] = useState(false);
  const area = useRef<HTMLTextAreaElement>(null);
  const panel = info && <InfoPanel p={p} tab={info} setTab={setInfo} onRestored={() => setInfo(null)} />;
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-2 py-1.5 sm:px-3">
        {p.onBack && (
          <IconButton label={t("docs.back")} onClick={p.onBack} className="md:hidden">
            <ChevronLeft className="size-4" />
          </IconButton>
        )}
        <input value={p.title} onChange={(e) => p.setTitle(e.target.value)} aria-label={t("docs.page.title")} placeholder={t("docs.ed.titlePlaceholder")} className="h-9 min-w-0 flex-1 rounded-sm bg-transparent px-1.5 font-extrabold outline-none hover:bg-sunk focus:bg-sunk" />
        <SiteLink p={p} />
        <Button icon={<Info className="size-4" />} aria-label={t("docs.ed.info.title")} onClick={() => setInfo(info ? null : "settings")} aria-expanded={!!info} className={clsx("shrink-0", info && "bg-sunk")}>
          <span className="hidden sm:inline">{t("docs.ed.info.title")}</span>
        </Button>
      </div>
      <div className="flex min-h-0 flex-1">
        <div className="scroll-thin min-h-0 min-w-0 flex-1 overflow-y-auto">
          <div className="space-y-3 px-3 pt-2 sm:px-4">
            <p className="text-fg-3">
              {t("docs.ed.lastChange", { who: p.page.edited_by || "–", when: timeAgo(p.page.edited_at) })}{" "}
              <button type="button" className="underline hover:text-fg" onClick={() => setInfo("versions")}>
                {t("docs.ed.seeVersions", { count: p.page.versions })}
              </button>
            </p>
            {p.notices}
          </div>
          {md ? (
            <>
              <div className="sticky top-0 z-10 mt-2 flex items-center gap-2 border-y border-line bg-bg px-2 py-1 sm:px-3">
                <Toolbar pid={p.pid} site={p.site} area={area} setBody={p.setBody} />
                <span className="flex-1" />
                <Button size="sm" variant="primary" onClick={() => setMd(false)} className="shrink-0">
                  {t("docs.ed.backToNormal")}
                </Button>
              </div>
              <MarkdownArea pid={p.pid} site={p.site} area={area} value={p.body} onChange={p.setBody} />
            </>
          ) : (
            <div className="mt-2">
              <RichEditor pid={p.pid} site={p.site} value={p.body} onChange={p.setBody} placeholder={t("docs.ed.placeholderA")} toolbar={(api) => api.editor && <ToolbarA api={api} onMarkdown={() => setMd(true)} />} />
            </div>
          )}
        </div>
        {info && wide && <aside className="scroll-thin w-[380px] shrink-0 overflow-y-auto border-l border-line p-4">{panel}</aside>}
      </div>
      {p.saveBar}
      {info && !wide && (
        <Modal open onClose={() => setInfo(null)} title={t("docs.ed.info.titleOf", { title: p.page.title })} width="max-w-2xl">
          {panel}
        </Modal>
      )}
    </div>
  );
}
