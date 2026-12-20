import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { api, ApiError, errorMessage } from "../../api/client";
import { Button, Spinner } from "../../components/ui";
import { AuthPage } from "./Login";

type Consent = { client: string; destination: string; redirect_uri: string; local: boolean; user: string; simplified: boolean };
type Permission = "read" | "full";

/** The server names an expired or broken MCP sign-in by an auth.oidcError key; anything else is shown as it came. */
function failureText(err: unknown, t: (key: string) => string): string {
  const key = err instanceof ApiError ? err.message : "";
  return key.startsWith("mcp_") ? t(`auth.oidcError.${key}`) : errorMessage(err);
}

/** The query parameter the sign-in callback sends the browser to: /?mcp_consent=<request>. */
export const MCP_CONSENT_PARAM = "mcp_consent";

/** Whether an MCP client may act as this person, and with which permissions. Shown before (and apart from)
 *  the browser's own sign-in: the MCP connection has a session of its own, named by its own cookie. */
export function McpConsent({ request }: { request: string }) {
  const { t } = useTranslation();
  const [consent, setConsent] = useState<Consent | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [permission, setPermission] = useState<Permission>("read");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api.get<Consent>(`/auth/mcp/consent?request=${encodeURIComponent(request)}`).then(setConsent, setFailure);
  }, [request]);

  const decide = async (decision: "approve" | "deny") => {
    setBusy(true);
    try {
      const done = await api.post<{ redirect: string }>("/auth/mcp/consent", { request, decision, permission: consent?.simplified ? null : permission });
      // The request names this authorization: it stays here, not in the client's Referer.
      window.history.replaceState(window.history.state, "", "/");
      window.location.assign(done.redirect);
    } catch (err) {
      setFailure(err);
      setBusy(false);
    }
  };

  const options: { value: Permission; label: string; hint: string }[] = [
    { value: "read", label: t("auth.mcpConsent.readOnly"), hint: t("auth.mcpConsent.readOnlyHint") },
    { value: "full", label: t("auth.mcpConsent.full"), hint: t("auth.mcpConsent.fullHint") },
  ];

  return (
    <AuthPage title={t("auth.mcpConsent.title")}>
      {failure ? (
        <>
          <p role="alert" className="text-you-fg">{failureText(failure, t)}</p>
          <a className="underline underline-offset-4" href="/">{t("auth.backToPlainBoard")}</a>
        </>
      ) : !consent ? (
        <Spinner className="size-6" />
      ) : (
        <form className="space-y-5" onSubmit={(e) => { e.preventDefault(); void decide("approve"); }}>
          <p className="text-fg-2">
            {t("auth.mcpConsent.request", { client: consent.client || t("auth.mcpConsent.unnamedClient"), user: consent.user })}
          </p>
          <div className="space-y-1">
            <div className="font-semibold">{t("auth.mcpConsent.destination")}</div>
            <div className="break-all rounded-sm bg-sunk px-3 py-2 font-mono ring-1 ring-line">{consent.redirect_uri}</div>
            {!consent.local && <p role="alert" className="rounded-sm bg-you-bg p-3 text-you-fg">{t("auth.mcpConsent.notLocal", { destination: consent.destination })}</p>}
          </div>
          {consent.simplified ? (
            <p className="text-fg-2">{t("auth.mcpConsent.simplified")}</p>
          ) : (
            <fieldset className="space-y-1">
              <legend className="font-semibold">{t("auth.mcpConsent.permissions")}</legend>
              {options.map((o) => (
                <label key={o.value} className="flex cursor-pointer gap-3 border-b border-line py-2.5">
                  <input type="radio" name="permission" value={o.value} checked={permission === o.value} onChange={() => setPermission(o.value)} />
                  <span>
                    {o.label}
                    <span className="block text-fg-3">{o.hint}</span>
                  </span>
                </label>
              ))}
            </fieldset>
          )}
          <div className="flex gap-2">
            <Button type="submit" variant="primary" loading={busy}>{t("auth.mcpConsent.allow")}</Button>
            <Button type="button" disabled={busy} onClick={() => void decide("deny")}>{t("auth.mcpConsent.cancel")}</Button>
          </div>
        </form>
      )}
    </AuthPage>
  );
}
