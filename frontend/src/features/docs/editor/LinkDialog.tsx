import { FileText, Globe } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { DocSite } from "../../../api/types";
import { Button, Field, Input, Modal, Segmented } from "../../../components/ui";
import { useFindPages } from "../queries";

/** Where a link goes, in plain words: a page of these docs (found by its title) or a website. */
export function LinkDialog({
  pid,
  site,
  href,
  text,
  start,
  onPick,
  onRemove,
  onClose,
}: {
  pid: number;
  site: DocSite;
  href?: string;
  text?: string;
  start?: "page" | "web";
  onPick: (href: string, text: string) => void;
  onRemove?: () => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [kind, setKind] = useState<"page" | "web">(start ?? (href && !href.startsWith("doc-page:") ? "web" : "page"));
  const [q, setQ] = useState("");
  const [url, setUrl] = useState(href && !href.startsWith("doc-") ? href : "https://");
  const [label, setLabel] = useState(text ?? "");
  const found = useFindPages(pid, site.id, q.trim() || " ");
  return (
    <Modal
      open
      onClose={onClose}
      title={t(href ? "docs.ed.link.change" : "docs.ed.link.add")}
      width="max-w-lg"
      footer={
        <>
          {onRemove && (
            <Button variant="ghost" onClick={onRemove}>
              {t("docs.ed.link.remove")}
            </Button>
          )}
          <span className="flex-1" />
          <Button variant="ghost" onClick={onClose}>
            {t("common.cancel")}
          </Button>
          {kind === "web" && (
            <Button variant="primary" disabled={!/^(https?:\/\/.+|mailto:.+)/.test(url)} onClick={() => onPick(url.trim(), label.trim() || url.trim())}>
              {t("docs.ed.link.use")}
            </Button>
          )}
        </>
      }
    >
      <div className="space-y-3">
        <Segmented
          value={kind}
          onChange={setKind}
          aria-label={t("docs.ed.link.kind")}
          options={[
            { value: "page", label: <span className="inline-flex items-center gap-1.5"><FileText className="size-4" />{t("docs.ed.link.page")}</span> },
            { value: "web", label: <span className="inline-flex items-center gap-1.5"><Globe className="size-4" />{t("docs.ed.link.web")}</span> },
          ]}
        />
        <Field label={t("docs.ed.link.text")} hint={t("docs.ed.link.textHint")}>
          <Input value={label} onChange={(e) => setLabel(e.target.value)} />
        </Field>
        {kind === "page" ? (
          <>
            <p className="text-fg-2">{t("docs.ed.link.pageHint")}</p>
            <Input autoFocus value={q} onChange={(e) => setQ(e.target.value)} placeholder={t("docs.ed.link.search")} aria-label={t("docs.ed.link.search")} />
            <ul className="divide-y divide-line">
              {(found.data ?? []).map((p) => (
                <li key={p.id}>
                  <button type="button" className="flex w-full items-center gap-2 px-2 py-2 text-left hover:bg-sunk touch:py-3" onClick={() => onPick(`doc-page:${p.id}`, label.trim() || p.title)}>
                    <FileText className="size-4 shrink-0 text-fg-3" />
                    <span className="min-w-0 flex-1 truncate font-medium">{p.title}</span>
                  </button>
                </li>
              ))}
            </ul>
          </>
        ) : (
          <Field label={t("docs.ed.link.address")} hint={t("docs.ed.link.addressHint")}>
            <Input value={url} onChange={(e) => setUrl(e.target.value)} inputMode="url" />
          </Field>
        )}
      </div>
    </Modal>
  );
}
