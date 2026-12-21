import { useQueryClient } from "@tanstack/react-query";
import { lazy, Suspense, useEffect, useState } from "react";
import { oidcError } from "./api/client";
import { allowFutureAutomaticSignIn } from "./lib/automaticSignIn";
import { qk, useAuth, useMeta, useSettings } from "./api/queries";
import { Spinner } from "./components/ui";
import { BrowserLinkError, CreateAdmin, Login, OidcErrorText } from "./features/auth/Login";
import { Shell } from "./features/layout/Shell";
import { MCP_CONSENT_PARAM, McpConsent } from "./features/auth/McpConsent";

const SetupWizard = lazy(() => import("./features/onboarding/SetupWizard").then((m) => ({ default: m.SetupWizard })));

export default function App() {
  const auth = useAuth();
  const qc = useQueryClient();

  useEffect(() => {
    const onUnauthorized = () => qc.invalidateQueries({ queryKey: qk.auth });
    window.addEventListener("plainboard:unauthorized", onUnauthorized);
    return () => window.removeEventListener("plainboard:unauthorized", onUnauthorized);
  }, [qc]);

  const signedIn = !!auth.data?.user;
  useEffect(() => {
    if (signedIn) allowFutureAutomaticSignIn();
  }, [signedIn]);

  const mcpConsent = new URLSearchParams(window.location.search).get(MCP_CONSENT_PARAM);
  if (mcpConsent) return <McpConsent request={mcpConsent} />;
  const browserError = new URLSearchParams(window.location.search).get("browser_error");
  if (browserError) return <BrowserLinkError code={browserError} />;
  if (auth.isLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <Spinner className="size-6" />
      </div>
    );
  }
  if (auth.data?.setup_required) return <CreateAdmin status={auth.data} />;
  if (auth.data && !auth.data.user) return <Login oidcMode={auth.data.oidc_mode} localAdminFallback={auth.data.local_admin_fallback} autoRedirect={auth.data.oidc_auto_redirect} />;
  return <SignedIn admin={!!auth.data?.user?.is_admin} />;
}

/** A new installation's admin goes through the basic settings once, before anything else. */
function SignedIn({ admin }: { admin: boolean }) {
  const settings = useSettings();
  // Whether a runner is configured decides which controls the board shows: known before it appears.
  const meta = useMeta();
  if (meta.isPending) {
    return (
      <div className="flex h-full items-center justify-center">
        <Spinner className="size-6" />
      </div>
    );
  }
  if (admin && settings.data && !settings.data.values.setup_done) return (
      <Suspense fallback={null}>
        <SetupWizard />
      </Suspense>
    );
  return (
    <>
      <LinkFailed />
      <Shell />
    </>
  );
}

/** Linking an identity happens signed in: when it failed, the reason stands above the board until closed. */
function LinkFailed() {
  const [open, setOpen] = useState(true);
  if (!open || !oidcError) return null;
  return (
    <div className="fixed inset-x-0 top-0 z-50 flex justify-center p-2">
      <button type="button" className="rounded-sm bg-bg px-3 py-2 shadow ring-1 ring-line" onClick={() => setOpen(false)}>
        <OidcErrorText />
      </button>
    </div>
  );
}
