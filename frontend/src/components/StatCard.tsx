export type StatTone = "neutral" | "live" | "warn" | "done";

interface Props {
  label: string;
  value: number;
  unit: string;
  badge: string;
  caption: string;
  tone?: StatTone;
}

/**
 * One KPI tile in the dashboard strip. Presentational only: the page derives
 * the numbers, this card just renders them with a tone accent.
 */
export function StatCard({ label, value, unit, badge, caption, tone = "neutral" }: Props) {
  const toneClass = tone === "neutral" ? "" : ` kb-kpi-${tone}`;
  return (
    <article className={`kb-kpi-card${toneClass}`}>
      <div className="kb-kpi-top">
        <span className="kb-kpi-label">{label}</span>
        <span className="kb-kpi-badge">{badge}</span>
      </div>
      <div className="kb-kpi-value">
        {value}
        <span className="kb-kpi-unit">{unit}</span>
      </div>
      <div className="kb-kpi-caption">{caption}</div>
    </article>
  );
}
