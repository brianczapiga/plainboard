/** A disconnected runner still has a team. Only the configured mode hides its controls. */
export function agentControls<T extends { enabled: boolean; is_manager: boolean }>(
  runnerless: boolean | undefined,
  agents: readonly T[],
) {
  const configured = runnerless === false;
  return {
    showRunningNow: configured,
    chatAvailable: configured && agents.some((agent) => agent.enabled),
    manager: configured ? agents.find((agent) => agent.is_manager && agent.enabled) : undefined,
  };
}
