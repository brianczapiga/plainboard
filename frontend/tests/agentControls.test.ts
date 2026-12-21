import assert from "node:assert/strict";
import test from "node:test";
import { agentControls } from "../src/lib/agentControls.ts";

const manager = { enabled: true, is_manager: true };
const member = { enabled: true, is_manager: false };

test("runnerless boards use the Backlog even with an enabled manager", () => {
  assert.deepEqual(agentControls(true, [manager, member]), {
    manager: undefined, chatAvailable: false, showRunningNow: false,
  });
});

test("with a runner, or before the mode is known, the controls stay as they were", () => {
  for (const mode of [false, undefined]) {
    assert.deepEqual(agentControls(mode, [manager]), { manager, chatAvailable: true, showRunningNow: true });
    const disabled = { ...manager, enabled: false };
    assert.deepEqual(agentControls(mode, [disabled, member]), {
      manager: undefined, chatAvailable: true, showRunningNow: true,
    });
  }
});
