import type { DashboardStats } from "../dashboardStats";
import { StatCard } from "./StatCard";

interface Props {
  stats: DashboardStats;
  columnCount: number;
}

/**
 * Four-card KPI strip under the dashboard hero. Every value comes straight
 * from `dashboardStats`, so the tiles stay honest with the board payload.
 */
export function DashboardStrip({ stats, columnCount }: Props) {
  return (
    <section className="kb-kpi" aria-label="Board summary">
      <StatCard
        label="Total cards"
        value={stats.total}
        unit="cards"
        badge="all"
        caption={`Across ${columnCount} columns`}
        tone="neutral"
      />
      <StatCard
        label="In progress"
        value={stats.inProgress}
        unit="cards"
        badge="live"
        caption="Doing + planning"
        tone="live"
      />
      <StatCard
        label="Needs action"
        value={stats.needs}
        unit="cards"
        badge="yours"
        caption="Reviews · approvals · access"
        tone="warn"
      />
      <StatCard
        label="Done"
        value={stats.done}
        unit="cards"
        badge="closed"
        caption="Closed columns"
        tone="done"
      />
    </section>
  );
}
