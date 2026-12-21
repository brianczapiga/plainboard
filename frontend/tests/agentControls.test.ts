import assert from "node:assert/strict";
import test from "node:test";
import { agentControls } from "../src/lib/agentControls.ts";

const manager = { enabled: true, is_manager: true };
const member = { enabled: true, is_manager: false };

test("runnerless boards use the Backlog even with an enabled manager", () => {
  for (const mode of [true, undefined]) {
    assert.deepEqual(agentControls(mode, [manager, member]), {
      manager: undefined, chatAvailable: false, showRunningNow: false,
    });
  }
});

test("a configured runner keeps its controls independent of connectivity", () => {
  assert.deepEqual(agentControls(false, [manager]), { manager, chatAvailable: true, showRunningNow: true });
  const disabled = { ...manager, enabled: false };
  assert.deepEqual(agentControls(false, [disabled, member]), {
    manager: undefined, chatAvailable: true, showRunningNow: true,
  });
  assert.equal(agentControls(false, [disabled]).chatAvailable, false);
});
