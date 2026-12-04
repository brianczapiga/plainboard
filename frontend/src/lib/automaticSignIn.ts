const MANUAL_SIGN_IN = "plainboard:manual-sign-in";

export function allowAutomaticSignIn(): boolean {
  if (new URLSearchParams(window.location.search).get("login") === "manual") return false;
  try {
    return !window.sessionStorage.getItem(MANUAL_SIGN_IN);
  } catch {
    // If we cannot remember sign-out, keep the sign-in button available.
    return false;
  }
}

export function allowFutureAutomaticSignIn(): void {
  try {
    window.sessionStorage.removeItem(MANUAL_SIGN_IN);
  } catch {
    // Sign-in also works if storage is blocked.
  }
}

export function pauseAutomaticSignIn(): void {
  try {
    window.sessionStorage.setItem(MANUAL_SIGN_IN, "1");
  } catch {
    // Automatic sign-in is skipped when browser storage is unavailable.
  }
}
