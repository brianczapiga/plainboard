import clsx from "clsx";
import {
  Code,
  FileSymlink,
  Image as ImageIcon,
  Loader2,
  MessageSquareQuote,
  Minus,
  Network,
  Paperclip,
  Table as TableIcon,
  Trash2,
} from "lucide-react";
import { EditorContent, NodeViewContent, NodeViewWrapper, ReactNodeViewRenderer, useEditor, type Editor, type NodeViewProps } from "@tiptap/react";
import { Placeholder } from "@tiptap/extensions";
import type { Node as PmNode } from "@tiptap/pm/model";
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import type { Attachment, DocSite } from "../../../api/types";
import { errorMessage } from "../../../api/client";
import { Button, IconButton, Input, Segmented, Select, Textarea } from "../../../components/ui";
import { MermaidBlock } from "../../../components/MermaidBlock";
import { CALLOUTS, pictureMode, type CalloutKind } from "../../../docs/Content";
import { useDebounced } from "../../../lib/hooks";
import { useLook } from "../../../lib/theme";
import { upload } from "../PageEditor";
import { LinkDialog } from "./LinkDialog";
import { CALLOUT_KINDS, fileSrc, keeper, richExtensions } from "./rich";
import "./editor.css";
import { droppedFiles } from "../../../lib/drag";

// --- how nodes look while they are edited ---------------------------------------------------------------------

function PictureView({ node, updateAttributes, selected, deleteNode }: NodeViewProps) {
  const { t } = useTranslation();
  const { src, mode } = pictureMode(String(node.attrs.src ?? ""));
  return (
    <NodeViewWrapper className={clsx("pb-picture", selected && "is-selected")} data-drag-handle>
      <img src={fileSrc(src)} alt={node.attrs.alt ?? ""} draggable={false} />
      {mode && <span className="pb-picture-badge">{t(mode === "light" ? "docs.ed.picture.lightOnly" : "docs.ed.picture.darkOnly")}</span>}
      {selected && (
        <div className="pb-picture-bar" contentEditable={false}>
          <Segmented
            value={mode ?? "both"}
            aria-label={t("docs.ed.picture.shownIn")}
            onChange={(m) => updateAttributes({ src: m === "both" ? src : `${src}#${m}` })}
            options={[
              { value: "both", label: t("docs.ed.picture.both") },
              { value: "light", label: t("docs.ed.picture.light") },
              { value: "dark", label: t("docs.ed.picture.dark") },
            ]}
          />
          <Input value={node.attrs.alt ?? ""} onChange={(e) => updateAttributes({ alt: e.target.value })} placeholder={t("docs.ed.picture.alt")} aria-label={t("docs.ed.picture.alt")} className="min-w-40 flex-1" />
          <IconButton label={t("docs.ed.remove")} onClick={deleteNode}>
            <Trash2 className="size-4" />
          </IconButton>
        </div>
      )}
    </NodeViewWrapper>
  );
}

function CalloutView({ node, updateAttributes }: NodeViewProps) {
  const { t } = useTranslation();
  const kind = (CALLOUTS[node.attrs.kind as CalloutKind] ? node.attrs.kind : "NOTE") as CalloutKind;
  const { icon: Icon, tone } = CALLOUTS[kind];
  return (
    <NodeViewWrapper as="aside" className="doc-callout pb-callout" data-tone={tone}>
      <div className="doc-callout-title" contentEditable={false}>
        <Icon className="size-4" aria-hidden />
        <Select
          value={kind}
          aria-label={t("docs.ed.box.kind")}
          onChange={(e) => updateAttributes({ kind: e.target.value })}
          className="!w-auto"
          trigger={<span className="pb-callout-kind">{t(`docsSite.callout.${kind.toLowerCase()}`)} ▾</span>}
        >
          {CALLOUT_KINDS.map((k) => (
            <option key={k} value={k}>
              {t(`docsSite.callout.${k.toLowerCase()}`)}
            </option>
          ))}
        </Select>
      </div>
      <NodeViewContent className="pb-callout-body" />
    </NodeViewWrapper>
  );
}

export const LANGUAGES = ["", "mermaid", "bash", "python", "typescript", "javascript", "json", "yaml", "toml", "sql", "html", "css", "dockerfile", "go", "rust", "diff"];

function CodeView({ node, updateAttributes }: NodeViewProps) {
  const { t } = useTranslation();
  const lang = String(node.attrs.language ?? "");
  const code = useDebounced(node.textContent, 500);
  return (
    <NodeViewWrapper className="doc-code pb-code">
      <div className="doc-code-head" contentEditable={false}>
        <Select value={lang} aria-label={t("docs.ed.code.language")} onChange={(e) => updateAttributes({ language: e.target.value || null })} className="!w-auto" trigger={<span>{lang === "mermaid" ? t("docs.ed.code.diagram") : lang || t("docs.ed.code.plain")} ▾</span>}>
          {LANGUAGES.map((l) => (
            <option key={l} value={l}>
              {l === "" ? t("docs.ed.code.plain") : l === "mermaid" ? t("docs.ed.code.diagram") : l}
            </option>
          ))}
        </Select>
        {lang === "mermaid" && <span>{t("docs.ed.code.diagramHint")}</span>}
      </div>
      <pre>
        <NodeViewContent<"code"> as="code" />
      </pre>
      {lang === "mermaid" && code.trim() && (
        <div className="pb-diagram" contentEditable={false}>
          <MermaidBlock code={code} open={false} fallback={null} />
        </div>
      )}
    </NodeViewWrapper>
  );
}

function HtmlView({ node, updateAttributes }: NodeViewProps) {
  const { t } = useTranslation();
  return (
    <NodeViewWrapper className="pb-html" contentEditable={false}>
      <p className="font-semibold">{t("docs.ed.html.title")}</p>
      <p className="text-fg-3">{t("docs.ed.html.hint")}</p>
      <Textarea value={node.attrs.raw} onChange={(e) => updateAttributes({ raw: e.target.value })} rows={2} className="font-mono" aria-label={t("docs.ed.html.title")} />
    </NodeViewWrapper>
  );
}

// --- what can be put in -----------------------------------------------------------------------------------------

export type BlockItem = { id: string; icon: ReactNode; label: string; hint: string; run: (editor: Editor) => void };

export function useBlockItems(pick: (kind: "picture" | "file") => void, link: () => void): BlockItem[] {
  const { t } = useTranslation();
  const i = (id: string, icon: ReactNode, run: (e: Editor) => void): BlockItem => ({ id, icon, label: t(`docs.ed.block.${id}`), hint: t(`docs.ed.block.${id}Hint`), run });
  return [
    i("picture", <ImageIcon className="size-4" />, () => pick("picture")),
    i("table", <TableIcon className="size-4" />, (e) => e.chain().focus().insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run()),
    i("box", <MessageSquareQuote className="size-4" />, (e) => e.chain().focus().insertContent({ type: "callout", attrs: { kind: "NOTE" }, content: [{ type: "paragraph" }] }).run()),
    i("code", <Code className="size-4" />, (e) => e.chain().focus().setCodeBlock().run()),
    i("diagram", <Network className="size-4" />, (e) => e.chain().focus().insertContent({ type: "codeBlock", attrs: { language: "mermaid" }, content: [{ type: "text", text: "flowchart LR\n  Start --> Finish" }] }).run()),
    i("pageLink", <FileSymlink className="size-4" />, () => link()),
    i("file", <Paperclip className="size-4" />, () => pick("file")),
    i("divider", <Minus className="size-4" />, (e) => e.chain().focus().setHorizontalRule().run()),
  ];
}

export function BlockMenu({ items, active, onPick, style, className }: { items: BlockItem[]; active?: number; onPick: (item: BlockItem) => void; style?: CSSProperties; className?: string }) {
  return (
    <div role="menu" style={style} className={clsx("scroll-thin z-40 max-h-80 w-72 overflow-y-auto rounded-sm bg-bg py-1 shadow-lg ring-1 ring-line-2", className)} onMouseDown={(e) => e.preventDefault()}>
      {items.map((item, n) => (
        <button key={item.id} type="button" role="menuitem" onClick={() => onPick(item)} className={clsx("flex w-full items-start gap-2.5 px-3 py-1.5 text-left touch:py-2.5", n === active ? "bg-sunk" : "hover:bg-sunk")}>
          <span className="mt-0.5 shrink-0 text-fg-2">{item.icon}</span>
          <span className="min-w-0">
            <span className="block font-medium">{item.label}</span>
            <span className="block text-fg-3">{item.hint}</span>
          </span>
        </button>
      ))}
    </div>
  );
}

// --- the editor --------------------------------------------------------------------------------------------------

function fileNodes(files: Attachment[]) {
  return files.map((f) =>
    f.content_type.startsWith("image/")
      ? { type: "image", attrs: { src: `doc-file:${f.id}`, alt: f.filename } }
      : { type: "paragraph", content: [{ type: "text", text: f.filename, marks: [{ type: "link", attrs: { href: `doc-file:${f.id}` } }] }] },
  );
}

export type RichApi = { editor: Editor | null; pick: (kind: "picture" | "file") => void; link: () => void; busy: boolean };

/** The page as it looks, edited in place; Markdown is what it stores, and blocks nobody touched keep their text.
 * The parent draws the toolbar from `toolbar`. */
export function RichEditor({ pid, site, value, onChange, placeholder, toolbar }: { pid: number; site: DocSite; value: string; onChange: (v: string) => void; placeholder: string; toolbar?: (api: RichApi) => ReactNode }) {
  const { t } = useTranslation();
  const look = useLook();
  const last = useRef(value);
  const keep = useRef<((doc: PmNode) => string) | null>(null);
  const file = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [link, setLink] = useState<{ href?: string; text?: string } | null>(null);

  const insertFiles = async (files: File[], at?: number) => {
    if (!files.length || !editor) return;
    setBusy(true);
    setError("");
    try {
      const done = await upload(pid, site, files);
      const chain = editor.chain().focus();
      (at === undefined ? chain.insertContent(fileNodes(done)) : chain.insertContentAt(at, fileNodes(done))).run();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };
  const insertRef = useRef(insertFiles);
  insertRef.current = insertFiles;

  const editor = useEditor({
    extensions: richExtensions(
      {
        image: ReactNodeViewRenderer(PictureView),
        callout: ReactNodeViewRenderer(CalloutView),
        codeBlock: ReactNodeViewRenderer(CodeView),
        rawHtml: ReactNodeViewRenderer(HtmlView),
      },
      [Placeholder.configure({ placeholder: ({ node }) => (node.type.name === "heading" ? t("docs.ed.headingPlaceholder") : placeholder), includeChildren: false })],
    ),
    content: value,
    contentType: "markdown",
    shouldRerenderOnTransaction: false,
    editorProps: {
      attributes: { class: "doc-prose pb-rich", spellcheck: "true", "aria-label": t("docs.page.body") },
      handlePaste: (_view, event) => {
        const files = Array.from(event.clipboardData?.files ?? []);
        if (!files.length) return false;
        void insertRef.current(files);
        return true;
      },
      handleDrop: (view, event) => {
        const files = droppedFiles(event);
        if (!files.length) return false;
        const at = view.posAtCoords({ left: event.clientX, top: event.clientY })?.pos;
        void insertRef.current(files, at);
        return true;
      },
    },
    onCreate: ({ editor }) => {
      keep.current = keeper(editor, value);
    },
    onUpdate: ({ editor }) => {
      const md = keep.current ? keep.current(editor.state.doc) : editor.getMarkdown();
      if (md === last.current) return;
      last.current = md;
      onChange(md);
    },
  });

  // Discarded, taken from someone else or changed as Markdown: the editor follows, and keeps that text from now on.
  useEffect(() => {
    if (editor && value !== last.current) {
      last.current = value;
      editor.commands.setContent(value, { contentType: "markdown", emitUpdate: false });
      keep.current = keeper(editor, value);
    }
  }, [editor, value]);

  const pick = (kind: "picture" | "file") => {
    if (!file.current) return;
    file.current.accept = kind === "picture" ? "image/*" : "";
    file.current.click();
  };
  const openLink = () => {
    if (!editor) return;
    const { from, to } = editor.state.selection;
    if (editor.isActive("link")) {
      editor.chain().focus().extendMarkRange("link").run();
      const sel = editor.state.selection;
      setLink({ href: editor.getAttributes("link").href, text: editor.state.doc.textBetween(sel.from, sel.to) });
    } else setLink({ text: editor.state.doc.textBetween(from, to) });
  };

  const api: RichApi = { editor, pick, link: openLink, busy };
  return (
    <div className="relative min-w-0">
      {toolbar?.(api)}
      <div data-design="slop2gether" data-theme={look.dark ? "slop2gether-dark" : "slop2gether-light"} className="doc-preview pb-paper">
        <EditorContent editor={editor} />
      </div>
      {(busy || error) && (
        <p role="status" className={clsx("fixed right-4 bottom-20 z-30 flex items-center gap-1.5 rounded-sm bg-bg px-2 py-1 shadow-lg ring-1 ring-line-2", error && "text-you-fg")}>
          {busy && <Loader2 className="size-3.5 animate-spin" />}
          {error || t("docs.page.uploading")}
        </p>
      )}
      <input
        ref={file}
        type="file"
        multiple
        hidden
        onChange={(e) => {
          const files = Array.from(e.target.files ?? []);
          e.target.value = "";
          void insertFiles(files);
        }}
      />
      {link &&
        createPortal(
          <LinkDialog
            pid={pid}
            site={site}
            href={link.href}
            text={link.text}
            onClose={() => setLink(null)}
            onRemove={link.href ? () => (editor?.chain().focus().extendMarkRange("link").unsetLink().run(), setLink(null)) : undefined}
            onPick={(href, text) => {
              setLink(null);
              if (!editor) return;
              const { from, to } = editor.state.selection;
              if (from === to) editor.chain().focus().insertContent({ type: "text", text, marks: [{ type: "link", attrs: { href } }] }).insertContent(" ").run();
              else if (text && text !== editor.state.doc.textBetween(from, to)) editor.chain().focus().insertContentAt({ from, to }, { type: "text", text, marks: [{ type: "link", attrs: { href } }] }).run();
              else editor.chain().focus().setLink({ href }).run();
            }}
          />,
          document.body,
        )}
    </div>
  );
}

/** Rows and columns of the table the cursor is in. */
export function TableBar({ editor }: { editor: Editor }) {
  const { t } = useTranslation();
  const b = (key: string, run: () => void) => (
    <Button key={key} size="sm" variant="ghost" onClick={run} className="shrink-0">
      {t(`docs.ed.table.${key}`)}
    </Button>
  );
  const c = () => editor.chain().focus();
  return (
    <div className="scroll-thin flex min-w-0 items-center gap-0.5 overflow-x-auto">
      {b("rowBelow", () => c().addRowAfter().run())}
      {b("columnRight", () => c().addColumnAfter().run())}
      <span aria-hidden className="mx-0.5 h-5 w-px shrink-0 bg-line-2" />
      {b("deleteRow", () => c().deleteRow().run())}
      {b("deleteColumn", () => c().deleteColumn().run())}
      {b("deleteTable", () => c().deleteTable().run())}
    </div>
  );
}
