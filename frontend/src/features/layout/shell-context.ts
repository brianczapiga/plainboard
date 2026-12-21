import { createContext, useContext } from "react";
import type { Agent, Preview, Project } from "../../api/types";

export interface ShellApi {
  project: Project;
  /** The signed-in user may change things in this project (not a viewer). */
  canWrite: boolean;
  /** ... and its settings, repositories, secrets and members. */
  isOwner: boolean;
  agents: Agent[];
  agentById: (id: number | null | undefined) => Agent | undefined;
  /** The servers agents have left running, to open as a preview. */
  previews: Preview[];
  /** The chat with an agent; `text`: a prepared request in its field, to send or change. */
  openChat: (agentId: number, text?: string) => void;
  /** Agents can be chatted with: not on a runnerless board, where `openChat` does nothing. */
  chat: boolean;
  openTask: (taskId: number) => void;
  /** The ideas, with this idea brought into view. */
  openIdea: (ideaId: number) => void;
  /** The issues, with this issue open. */
  openIssue: (issueId: number) => void;
  /** PlainBoard settings, at a section (admins only: others see no settings). */
  openSettings: (section?: string) => void;
  /** The project's settings, at a section (owners only). */
  openProjectSettings: (section?: string) => void;
  /** Show an address of the agents' environment (e.g. http://localhost:5173/) in the browser window. */
  openBrowser: (address: string) => void;
  /** The side chat next to the views: only on desktop, and not in the chat view itself. */
  panel: { available: boolean; open: boolean; toggle: () => void };
}

export const ShellContext = createContext<ShellApi | null>(null);

export function useShell(): ShellApi {
  const ctx = useContext(ShellContext);
  if (!ctx) throw new Error("useShell outside of ShellContext");
  return ctx;
}
