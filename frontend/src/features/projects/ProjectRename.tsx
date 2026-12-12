import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk } from "../../api/queries";
import type { Project, RenameResult } from "../../api/types";
import { Button, ErrorText, Field, Input, Toggle } from "../../components/ui";

const slugify = (value: string) =>
  value
    .normalize("NFKD")
    .replace(/[̀-ͯ]/g, "")
    .replace(/[^a-zA-Z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .toLowerCase()
    .slice(0, 60);

/** The project's name and, if asked, its folder (short name): renamed in place on the runner, nothing is
 *  deleted or cloned again. Refused while something of the project runs. */
export function ProjectRename({ project }: { project: Project }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [name, setName] = useState(project.name);
  const [withFolder, setWithFolder] = useState(false);
  const [folder, setFolder] = useState(slugify(project.name) || project.slug);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [result, setResult] = useState<RenameResult | null>(null);
  const folderChanged = withFolder && folder.trim() !== "" && folder.trim() !== project.slug;
  const dirty = (name.trim() !== "" && name.trim() !== project.name) || folderChanged;

  const rename = async () => {
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      setResult(await api.post<RenameResult>(`/projects/${project.id}/rename`, { name: name.trim(), folder: folderChanged ? folder.trim() : null }));
      await qc.invalidateQueries({ queryKey: qk.projects });
      setWithFolder(false);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3">
      <Field label={t("projects.name")} hint={t("projectRename.hint", { folder: project.workspace_path || project.slug })}>
        <Input value={name} onChange={(e) => setName(e.target.value)} />
      </Field>
      <Toggle
        checked={withFolder}
        onChange={(v) => {
          setWithFolder(v);
          if (v) setFolder(slugify(name) || project.slug);
        }}
        label={t("projectRename.alsoFolder")}
      />
      {withFolder && (
        <Field label={t("projectRename.folder")} hint={t(project.workspace_path ? "projectRename.folderHintShared" : "projectRename.folderHint")}>
          <Input className="sm:w-64" value={folder} onChange={(e) => setFolder(e.target.value.toLowerCase())} />
        </Field>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <Button size="md" variant="primary" disabled={!dirty || busy} onClick={rename}>
          {busy ? t("projectRename.renaming") : t("projectRename.rename")}
        </Button>
      </div>
      <ErrorText error={error} />
      {result && <RenameResultView result={result} />}
    </div>
  );
}

/** What a rename changed, the folders it moved and where the old name is still used. */
export function RenameResultView({ result }: { result: RenameResult }) {
  const { t } = useTranslation();
  if (!result.changes.length) return null;
  const moves = result.changes.some((c) => c.what !== "name");
  return (
    <div className="space-y-2 rounded-sm bg-sunk p-3" role="status">
      <p className="font-medium">{t("projectRename.done")}</p>
      <ul className="space-y-1">
        {result.changes.map((c) => (
          <li key={c.what} className="break-all">
            <span className="text-fg-2">{t(`projectRename.what.${c.what}`)}:</span> <code>{c.old}</code> → <code>{c.new}</code>
          </li>
        ))}
      </ul>
      {moves && <p className="text-fg-2">{t("projectRename.moved", { count: result.moved })}</p>}
      {moves && (result.mentions.length ? (
        <div className="space-y-1">
          <p className="text-you-fg">{t("projectRename.mentions")}</p>
          <ul className="list-disc space-y-0.5 pl-5">
            {result.mentions.map((m) => (
              <li key={m}>{m}</li>
            ))}
          </ul>
        </div>
      ) : (
        <p className="text-fg-2">{t("projectRename.noMentions")}</p>
      ))}
    </div>
  );
}
