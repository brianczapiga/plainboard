import { useQuery } from "@tanstack/react-query";
import { LayoutDashboard } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import type { Project, PublicDashboard as Shared } from "../../api/types";
import { EmptyState, Spinner } from "../../components/ui";
import { ShellContext, type ShellApi } from "../layout/shell-context";
import { BlockGrid, DashContext, TabStrip, Updated } from "./blocks";
import { Filters, useFilters } from "./DashboardsView";

/* Text blocks draw Markdown, which looks for the app around it: here there is none, so nothing in it links into the app. */
const noop = () => {};
const OUTSIDE: ShellApi = {
  project: { id: 0 } as Project,
  canWrite: false,
  isOwner: false,
  agents: [],
  agentById: () => undefined,
  previews: [],
  openChat: noop,
  chat: false,
  openTask: noop,
  openIdea: noop,
  openIssue: noop,
  openSettings: noop,
  openProjectSettings: noop,
  openBrowser: noop,
  panel: { available: false, open: false, toggle: noop },
};

/** A dashboard shared by its read-only link (#217): its last values, no actions, no history, no scripts started. */
export default function PublicDashboard({ token }: { token: string }) {
  const { t } = useTranslation();
  const [filterSpec, setFilterSpec] = useState<Shared["spec"]["filters"]>();
  const filters = useFilters(`plainboard.sharedFilters.${token}`, filterSpec);
  const shared = useQuery({
    queryKey: ["sharedDashboard", token, filters.json],
    queryFn: () => api.get<Shared>(`/public/dashboards/${token}?filters=${encodeURIComponent(filters.json)}`),
    refetchInterval: 60_000,
    placeholderData: (previous) => previous,
  });
  const [tab, setTab] = useState(0);
  const d = shared.data;
  useEffect(() => {
    if (d) {
      setFilterSpec(d.spec.filters);
      document.title = `${d.name} · PlainBoard`;
    }
  }, [d]);
  const tabs = d?.spec.tabs ?? [];
  const current = tabs[Math.min(tab, tabs.length - 1)];

  if (shared.isLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <Spinner />
      </div>
    );
  }
  if (!d) return <EmptyState icon={<LayoutDashboard className="size-10" />} title={t("dash.publicGone")} />;
  return (
    <ShellContext.Provider value={OUTSIDE}>
      <DashContext.Provider value={{ spec: d.spec, values: d.values.sources, changed: new Set() }}>
        <div className="scroll-thin h-full overflow-y-auto" data-part="dash-public">
          <header className="flex h-12 items-center gap-2 border-b border-line px-4">
            <h1 className="min-w-0 flex-1 truncate font-extrabold">{d.name}</h1>
            <span className="max-sm:hidden">
              <Updated values={d.values.sources} spec={d.spec} />
            </span>
            <span className="sm:hidden">
              <Updated values={d.values.sources} spec={d.spec} short />
            </span>
          </header>
          <div className="@container mx-auto max-w-[96rem] px-4 pt-1 pb-8">
            {tabs.length > 1 && <TabStrip titles={tabs.map((x) => x.title)} index={Math.min(tab, tabs.length - 1)} onChange={setTab} className="mt-2" />}
            <div className="mt-3">
              <Filters filters={d.spec.filters ?? []} values={filters.values} onChange={filters.set} />
            </div>
            <div className="mt-4">{current && <BlockGrid blocks={current.blocks} />}</div>
            <p className="mt-10 text-fg-3">{t("dash.publicFoot")}</p>
          </div>
        </div>
      </DashContext.Provider>
    </ShellContext.Provider>
  );
}
