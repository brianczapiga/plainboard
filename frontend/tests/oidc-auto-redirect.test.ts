import assert from "node:assert/strict";
import test from "node:test";
import { allowAutomaticSignIn, allowFutureAutomaticSignIn, pauseAutomaticSignIn } from "../src/lib/automaticSignIn.ts";

test("automatic sign-in waits for an explicit retry after sign-out or a redirect attempt", (t) => {
  const values = new Map<string, string>();
  const location = { search: "" };
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    location,
    sessionStorage: {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => values.set(key, value),
      removeItem: (key: string) => values.delete(key),
    },
  } });
  t.after(() => { Reflect.deleteProperty(globalThis, "window"); });
  assert.equal(allowAutomaticSignIn(), true);
  pauseAutomaticSignIn();
  assert.equal(allowAutomaticSignIn(), false);
  allowFutureAutomaticSignIn();
  assert.equal(allowAutomaticSignIn(), true);

  location.search = "?login=manual";
  assert.equal(allowAutomaticSignIn(), false);
});
