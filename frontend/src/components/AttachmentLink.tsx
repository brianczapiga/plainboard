import { useQuery } from "@tanstack/react-query";
import { Download } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import { isMarkdownFile, isTextFile, looksBinary, MAX_TEXT_BYTES } from "../lib/textFiles";
import { CodeBlock, Markdown } from "./Markdown";
import { ErrorText, Modal, Spinner } from "./ui";

interface FileRef {
  id: number;
  filename: string;
  content_type: string;
  size?: number;
}

/** Link to an attachment. Text files (Markdown rendered, the rest as plain text) open in the built-in viewer, everything else in the browser. */
export function AttachmentLink({
  file,
  download,
  title,
  className,
  children,
}: {
  file: FileRef;
  download?: boolean;
  title?: string;
  className?: string;
  children: ReactNode;
}) {
  const [viewing, setViewing] = useState(false);
  if (!isTextFile(file)) {
    return download ? (
      <a href={`/api/attachments/${file.id}?inline=false`} title={title} className={className}>
        {children}
      </a>
    ) : (
      <a href={`/api/attachments/${file.id}`} target="_blank" rel="noreferrer" title={title} className={className}>
        {children}
      </a>
    );
  }
  return (
    <>
      <button type="button" onClick={() => setViewing(true)} title={title} className={`text-left ${className ?? ""}`}>
        {children}
      </button>
      {viewing && <TextViewer file={file} onClose={() => setViewing(false)} />}
    </>
  );
}

function TextViewer({ file, onClose }: { file: FileRef; onClose: () => void }) {
  const { t } = useTranslation();
  const content = useQuery({
    queryKey: ["attachment-text", file.id],
    queryFn: async (): Promise<{ text: string } | { refused: "fileTooLarge" | "fileNotText" }> => {
      const resp = await fetch(`/api/attachments/${file.id}`);
      if (!resp.ok) throw new Error(resp.statusText);
      // Chat files sent before their size was kept: the response tells it.
      if (Number(resp.headers.get("content-length")) > MAX_TEXT_BYTES) {
        void resp.body?.cancel();
        return { refused: "fileTooLarge" };
      }
      const text = await resp.text();
      return looksBinary(text) ? { refused: "fileNotText" } : { text };
    },
  });
  const data = content.data;

  useEffect(() => {
    // Capture + stopPropagation: Escape closes only this view, not a modal listening on window.
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      onClose();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [onClose]);

  return createPortal(
    <Modal
      open
      onClose={onClose}
      width="max-w-3xl"
      title={
        <div className="flex items-center gap-2">
          <span className="truncate">{file.filename}</span>
          <a
            href={`/api/attachments/${file.id}?inline=false`}
            aria-label={t("common.download")}
            title={t("common.download")}
            className="shrink-0 rounded-sm p-1 text-fg-3 hover:bg-sunk"
          >
            <Download className="size-4" />
          </a>
        </div>
      }
    >
      {content.isLoading && <Spinner />}
      {content.error && <ErrorText error={content.error} />}
      {data && "refused" in data && <p className="text-fg-2">{t(`common.${data.refused}`)}</p>}
      {data && "text" in data &&
        (isMarkdownFile(file) ? (
          <Markdown>{data.text}</Markdown>
        ) : (
          <div className="prose-chat">
            <CodeBlock text={data.text} alwaysCopy>
              <code className="block whitespace-pre-wrap [overflow-wrap:anywhere]">{data.text}</code>
            </CodeBlock>
          </div>
        ))}
    </Modal>,
    document.body,
  );
}
