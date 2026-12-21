/** A disconnected runner still has a team. Only the configured mode hides its controls; unknown counts as with a runner. */
export function agentControls<T extends { enabled: boolean; is_manager: boolean }>(
  runnerless: boolean | undefined,
  agents: readonly T[],
) {
  const configured = runnerless !== true;
  return {
    showRunningNow: configured,
    chatAvailable: configured,
    manager: configured ? agents.find((agent) => agent.is_manager && agent.enabled) : undefined,
  };
}
