import { useQueryClient } from "@tanstack/react-query";
import { LogOut } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api, signOut as endSession } from "../../api/client";
import { qk, useAuth } from "../../api/queries";
import { squarePicture } from "../../components/Avatar";
import { askToNotify } from "../../components/Mentions";
import { PictureField } from "../../components/PictureField";
import { Button, ErrorText, Field, Input, Toggle } from "../../components/ui";
import { clearDrafts } from "../../lib/drafts";

/** One's own account: picture, name, password, signing out. Saved right away. */
export function AccountEditor() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const auth = useAuth().data;
  const me = auth?.user;
  const passwordEnabled = auth?.oidc_mode !== "native";
  const [name, setName] = useState(me?.name ?? "");
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [saved, setSaved] = useState(false);
  if (!me) return null;

  /** The picture is saved the moment it is chosen (or removed). */
  const picture = async (file: File | null) => {
    setError(null);
    try {
      if (file) {
        const body = new FormData();
        const square = await squarePicture(file).catch(() =>
          Promise.reject(new Error(t("account.pictureUnreadable"))),
        );
        body.append("file", square, "picture");
        await api.put("/auth/me/avatar", body);
      } else {
        await api.del("/auth/me/avatar");
      }
      await Promise.all([
        qc.invalidateQueries({ queryKey: qk.auth }),
        qc.invalidateQueries({ queryKey: qk.directory }),
      ]);
    } catch (err) {
      setError(err);
    }
  };

  const run = async (body: Record<string, unknown>) => {
    setError(null);
    setSaved(false);
    try {
      await api.patch("/auth/me", body);
      await qc.invalidateQueries({ queryKey: qk.auth });
      setCurrent("");
      setNext("");
      setSaved(true);
    } catch (err) {
      setError(err);
    }
  };
  const signOut = async () => {
    clearDrafts();
    await endSession();
  };
  const unlink = async () => {
    if (!confirm(t("auth.confirmUnlinkOidc"))) return;
    setError(null);
    try {
      await api.del("/auth/oidc/link");
      await qc.invalidateQueries({ queryKey: qk.auth });
    } catch (err) {
      setError(err);
    }
  };

  return (
    <div className="space-y-3">
      <PictureField
        person={me}
        name={me.name}
        hint={t("account.pictureHint")}
        onPick={(file) => void picture(file)}
      />
      <div className="flex items-end gap-2">
        <Field
          label={t("auth.name")}
          hint={t("account.signedInAs", { username: me.username })}
          className="min-w-0 flex-1"
        >
          <Input value={name} onChange={(e) => setName(e.target.value)} />
        </Field>
      </div>
      <div>
        <Toggle
          checked={me.show_mentions}
          onChange={(show_mentions) => {
            if (show_mentions) askToNotify();
            return run({ show_mentions });
          }}
          label={t("account.showMentions")}
        />
        <p className="mt-1 text-fg-3">{t("account.showMentionsHint")}</p>
      </div>
      {passwordEnabled && <div className="grid gap-3 sm:grid-cols-2">
        <Field label={t("account.currentPassword")}>
          <Input
            type="password"
            autoComplete="current-password"
            value={current}
            onChange={(e) => setCurrent(e.target.value)}
          />
        </Field>
        <Field label={t("account.newPassword")} hint={t("auth.passwordHint")}>
          <Input
            type="password"
            autoComplete="new-password"
            value={next}
            onChange={(e) => setNext(e.target.value)}
          />
        </Field>
      </div>}
      {auth?.oidc_mode === "linked" && !me.oidc_linked && (
        <form method="post" action="/api/auth/oidc/link">
          <Button type="submit" size="sm">{t("auth.linkOidc")}</Button>
        </form>
      )}
      {auth?.oidc_mode === "linked" && me.oidc_linked && (
        <div className="flex items-center gap-2">
          <span className="text-fg-3">{t("auth.oidcLinked")}</span>
          <Button size="sm" onClick={() => void unlink()}>{t("auth.unlinkOidc")}</Button>
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          size="sm"
          variant="primary"
          disabled={name.trim() === me.name && !(current && next.length >= 8)}
          onClick={() =>
            run({
              ...(name.trim() !== me.name ? { name } : {}),
              ...(current && next.length >= 8
                ? { current_password: current, new_password: next }
                : {}),
            })
          }
        >
          {t("account.save")}
        </Button>
        {saved && <span className="text-ok">{t("account.saved")}</span>}
        <div className="flex-1" />
        <Button
          size="sm"
          icon={<LogOut className="size-3.5" />}
          onClick={signOut}
        >
          {t("account.signOut")}
        </Button>
      </div>
      <ErrorText error={error} />
    </div>
  );
}
