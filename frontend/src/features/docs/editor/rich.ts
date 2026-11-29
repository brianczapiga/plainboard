import { Node, mergeAttributes, type AnyExtension, type Editor, type JSONContent, type NodeViewRenderer } from "@tiptap/core";
import type { Node as PmNode } from "@tiptap/pm/model";
import CodeBlock from "@tiptap/extension-code-block";
import Image from "@tiptap/extension-image";
import { TableKit } from "@tiptap/extension-table";
import { Markdown } from "@tiptap/markdown";
import StarterKit from "@tiptap/starter-kit";

export const CALLOUT_KINDS = ["NOTE", "TIP", "IMPORTANT", "WARNING", "CAUTION"] as const;
export type Kind = (typeof CALLOUT_KINDS)[number];

/** `doc-file:<id>` → the file's address in the app, `doc-page:<id>` stays as it is (only the editor follows it). */
export function fileSrc(src: string): string {
  const m = src.match(/^doc-file:(\d+)/);
  return m ? `/api/attachments/${m[1]}` : src;
}

/** A GitHub callout (`> [!NOTE]` …) as a box of its own. */
export const Callout = Node.create({
  name: "callout",
  group: "block",
  content: "block+",
  defining: true,
  addAttributes() {
    return { kind: { default: "NOTE" } };
  },
  parseHTML() {
    return [{ tag: "aside[data-callout]", getAttrs: (el) => ({ kind: (el as HTMLElement).dataset.callout ?? "NOTE" }) }];
  },
  renderHTML({ node, HTMLAttributes }) {
    return ["aside", mergeAttributes(HTMLAttributes, { "data-callout": node.attrs.kind, class: "doc-callout" }), 0];
  },
  markdownTokenizer: {
    name: "callout",
    level: "block",
    start: (src: string) => {
      const m = src.match(/^ {0,3}> ?\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]/im);
      return m ? m.index! : -1;
    },
    tokenize(src, _tokens, lexer) {
      const m = src.match(/^( {0,3}> ?\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][^\n]*(?:\n|$))((?: {0,3}>[^\n]*(?:\n|$))*)/i);
      if (!m) return undefined;
      const first = m[1].replace(/^ {0,3}> ?\[!\w+\]\s*/, "");
      const rest = m[3].split("\n").map((l) => l.replace(/^ {0,3}> ?/, "")).join("\n");
      return { type: "callout", raw: m[0], kind: m[2].toUpperCase(), tokens: lexer.blockTokens((first ? first + "\n" : "") + rest) };
    },
  },
  parseMarkdown: (token, h) => {
    const children = h.parseChildren(token.tokens ?? []);
    return h.createNode("callout", { kind: (token as { kind?: string }).kind }, children.length ? children : [{ type: "paragraph" }]);
  },
  renderMarkdown: (node, h) => {
    const inner = h.renderChildren(node.content ?? [], "\n\n").replace(/\n+$/, "");
    return [`> [!${node.attrs?.kind ?? "NOTE"}]`, ...inner.split("\n").map((l: string) => (l ? `> ${l}` : ">"))].join("\n");
  },
});

/** An HTML block kept exactly as written: the editor shows it, it never rewrites it. */
export const RawHtml = Node.create({
  name: "rawHtml",
  group: "block",
  atom: true,
  addAttributes() {
    return { raw: { default: "" } };
  },
  parseHTML() {
    return [{ tag: "div[data-raw-html]", getAttrs: (el) => ({ raw: (el as HTMLElement).dataset.rawHtml ?? "" }) }];
  },
  renderHTML({ node }) {
    return ["div", { "data-raw-html": node.attrs.raw }];
  },
  markdownTokenizer: {
    name: "rawHtml",
    level: "block",
    start: (src: string) => {
      const m = src.match(/^ {0,3}<(?:[a-zA-Z][\w-]*|!--)/m);
      return m ? m.index! : -1;
    },
    tokenize(src) {
      const m = src.match(/^ {0,3}<(?:[a-zA-Z][\w-]*|!--)[^\n]*(?:\n(?![ \t]*\n)[^\n]*)*(?:\n|$)/);
      if (!m) return undefined;
      return { type: "rawHtml", raw: m[0], text: m[0].replace(/\n+$/, "") };
    },
  },
  parseMarkdown: (token, h) => h.createNode("rawHtml", { raw: token.text ?? "" }),
  renderMarkdown: (node) => node.attrs?.raw ?? "",
});

type Views = Partial<Record<"image" | "callout" | "codeBlock" | "rawHtml", NodeViewRenderer>>;

const PictureNode = Image.configure({ inline: false, allowBase64: false }).extend({
  renderHTML({ HTMLAttributes }) {
    const src = String(HTMLAttributes.src ?? "");
    const mode = src.match(/#(light|dark)$/)?.[1];
    return ["img", mergeAttributes(HTMLAttributes, { src: fileSrc(src), "data-mode": mode })];
  },
});

/** What a doc page can hold, with Markdown as the stored form; `views` are the editor's own drawings of nodes
 * (pictures with their mode, boxes with their kind, code with its language). */
export function richExtensions(views: Views = {}, extra: AnyExtension[] = []): AnyExtension[] {
  const view = <T extends { extend: (c: { addNodeView: () => NodeViewRenderer }) => T }>(ext: T, v?: NodeViewRenderer): T => (v ? ext.extend({ addNodeView: () => v }) : ext);
  return [
    StarterKit.configure({
      codeBlock: false,
      heading: { levels: [1, 2, 3, 4] },
      underline: false,
      link: {
        openOnClick: false,
        autolink: true,
        protocols: ["doc-page", "doc-file", "mailto"],
        isAllowedUri: (url, ctx) => /^doc-(page|file):\d+/.test(url) || ctx.defaultValidate(url),
      },
    }),
    view(CodeBlock.configure({ defaultLanguage: null }), views.codeBlock),
    view(PictureNode, views.image),
    TableKit.configure({ table: { resizable: false } }),
    view(Callout, views.callout),
    view(RawHtml, views.rawHtml),
    Markdown.configure({ indentation: { style: "space", size: 2 } }),
    ...extra,
  ];
}

/** Writes the editor's page back as Markdown, keeping the page's own text for every block that did not change:
 * the editor writes Markdown its own way (`*` for `_`, padded tables), and an edit in one place should not
 * rewrite the rest. Unchanged as a whole, it is the text as it came. */
export function keeper(editor: Editor, source: string): (doc: PmNode) => string {
  const manager = editor.markdown;
  if (!manager) return () => editor.getMarkdown();
  const write = (json: JSONContent) => manager.serialize({ type: "doc", content: [json] }).replace(/\n+$/, "");
  const cache = new WeakMap<PmNode, string>();
  const one = (node: PmNode) => {
    let s = cache.get(node);
    if (s === undefined) {
      s = write(node.toJSON());
      cache.set(node, s);
    }
    return s;
  };
  const blocks = (doc: PmNode) => {
    const out: string[] = [];
    doc.forEach((n) => {
      const s = one(n);
      if (s.trim()) out.push(s);
    });
    return out;
  };
  // Each block of the source, found by what the editor writes for it, with the space that followed it.
  const kept = new Map<string, number>();
  const raws: string[] = [];
  const gaps: string[] = [];
  let span = 1;
  try {
    const marked = manager.instance;
    for (const token of new marked.Lexer(marked.defaults).lex(source)) {
      const raw = token.raw.replace(/\n+$/, "");
      if (!raw.trim()) {
        if (gaps.length) gaps[gaps.length - 1] += token.raw;
        continue;
      }
      raws.push(raw);
      gaps.push(token.raw.slice(raw.length));
      const parts = (manager.parse(raw).content ?? []).map(write).filter((x) => x.trim());
      if (!parts.length) continue;
      span = Math.max(span, parts.length);
      const key = parts.join("\n\n");
      if (!kept.has(key)) kept.set(key, raws.length - 1);
    }
  } catch {
    // Not split: every block is written the editor's way.
  }
  const base = blocks(editor.state.doc).join("\n\n");
  const end = source.endsWith("\n") ? "\n" : "";
  return (doc) => {
    const s = blocks(doc);
    if (s.join("\n\n") === base) return source;
    let out = "";
    let prev = -2;
    for (let i = 0; i < s.length; ) {
      let k = Math.min(span, s.length - i);
      let at = -1;
      for (; k > 0; k--) {
        at = kept.get(s.slice(i, i + k).join("\n\n")) ?? -1;
        if (at >= 0) break;
      }
      if (out) out += at >= 0 && at === prev + 1 && /\n/.test(gaps[prev]) ? gaps[prev] : "\n\n";
      out += at >= 0 ? raws[at] : s[i];
      prev = at >= 0 ? at : -2;
      i += Math.max(k, 1);
    }
    return out.replace(/\n+$/, "") + end;
  };
}
