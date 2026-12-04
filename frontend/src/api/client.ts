import { pauseAutomaticSignIn } from "../lib/automaticSignIn";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

type Body = Record<string, unknown> | unknown[] | FormData | undefined;

async function request<T>(method: string, path: string, body?: Body): Promise<T> {
  const init: RequestInit = { method, credentials: "same-origin", headers: {} };
  if (body instanceof FormData) {
    init.body = body;
  } else if (body !== undefined) {
    init.body = JSON.stringify(body);
    (init.headers as Record<string, string>)["Content-Type"] = "application/json";
  }
  const resp = await fetch(`/api${path}`, init);
  if (resp.status === 401 && !path.startsWith("/auth")) {
    window.dispatchEvent(new Event("plainboard:unauthorized"));
  }
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const data = await resp.json();
      detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
    } catch {
      /* not json */
    }
    throw new ApiError(resp.status, detail);
  }
  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: Body) => request<T>("POST", path, body),
  put: <T>(path: string, body?: Body) => request<T>("PUT", path, body),
  patch: <T>(path: string, body?: Body) => request<T>("PATCH", path, body),
  del: <T = void>(path: string) => request<T>("DELETE", path),
};

export function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** Ends this browser's session; an OIDC one also at the identity provider, which then sends the browser back to /. */
export async function signOut(): Promise<void> {
  const out = await api.post<{ end_session_url?: string } | undefined>("/auth/logout");
  pauseAutomaticSignIn();
  if (out?.end_session_url) window.location.assign(out.end_session_url);
  else window.location.reload(); // nothing of this user stays in memory
}

/** Why the last sign-in with the identity provider failed: the callback sends the browser to /?oidc_error=key. Read once. */
export const oidcError: string | null = (() => {
  const url = new URL(window.location.href);
  const key = url.searchParams.get("oidc_error");
  if (key === null) return null;
  url.searchParams.delete("oidc_error");
  window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
  return key;
})();
