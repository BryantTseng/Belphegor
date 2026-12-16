import { createLibrary, defineComponent } from "@openuidev/react-lang";
import { z } from "zod/v4";

const toneSchema = z.enum(["info", "ok", "warn", "error"]);

const Summary = defineComponent({
  name: "Summary",
  description: "A short highlighted paragraph summarizing one finding or outcome.",
  props: z.object({
    text: z.string().describe("Summary text to display"),
    tone: toneSchema.optional().describe("Visual tone: info, ok, warn, or error"),
  }),
  component: ({ props }) => (
    <div className={`kb-openui-summary kb-openui-tone-${props.tone ?? "info"}`}>
      {props.text}
    </div>
  ),
});

const MetricItem = z.object({
  label: z.string().describe("Metric name"),
  value: z.string().describe("Metric value, already formatted for display"),
  hint: z.string().optional().describe("Optional supporting detail"),
});

const Metrics = defineComponent({
  name: "Metrics",
  description: "A compact grid of key label/value metrics with optional hints.",
  props: z.object({
    items: z.array(MetricItem).describe("Metrics to display"),
  }),
  component: ({ props }) => (
    <div className="kb-openui-metrics">
      {props.items.map((item, index) => (
        <div className="kb-openui-metric" key={index}>
          <span className="kb-openui-metric-label">{item.label}</span>
          <span className="kb-openui-metric-value">{item.value}</span>
          {item.hint ? <span className="kb-openui-metric-hint">{item.hint}</span> : null}
        </div>
      ))}
    </div>
  ),
});

const ChecklistItem = z.object({
  label: z.string().describe("Checklist item text"),
  done: z.boolean().describe("Whether the item is complete"),
  detail: z.string().optional().describe("Optional detail shown under the label"),
});

const Checklist = defineComponent({
  name: "Checklist",
  description: "A list of completed and pending checks with optional details.",
  props: z.object({
    items: z.array(ChecklistItem).describe("Checklist items in display order"),
  }),
  component: ({ props }) => (
    <ul className="kb-openui-checklist">
      {props.items.map((item, index) => (
        <li
          className={`kb-openui-check${item.done ? " kb-openui-check-done" : ""}`}
          key={index}
        >
          <span className="kb-openui-check-icon" aria-hidden="true">
            {item.done ? "✓" : "○"}
          </span>
          <span className="kb-openui-check-body">
            <span className="kb-openui-check-label">{item.label}</span>
            {item.detail ? (
              <span className="kb-openui-check-detail">{item.detail}</span>
            ) : null}
          </span>
          <span className="kb-sr-only">{item.done ? "Done" : "Pending"}</span>
        </li>
      ))}
    </ul>
  ),
});

const Table = defineComponent({
  name: "Table",
  description: "A simple table with string columns and rows.",
  props: z.object({
    columns: z.array(z.string()).describe("Column headers in order"),
    rows: z.array(z.array(z.string())).describe("Rows containing cell strings in column order"),
  }),
  component: ({ props }) => (
    <div className="kb-openui-table-wrap">
      <table className="kb-openui-table">
        <thead>
          <tr>
            {props.columns.map((column, index) => (
              <th key={index} scope="col">
                {column}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {props.rows.map((row, rowIndex) => (
            <tr key={rowIndex}>
              {props.columns.map((_column, columnIndex) => (
                <td key={columnIndex}>{row[columnIndex] ?? ""}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  ),
});

const LinkItem = z.object({
  label: z.string().describe("Link text"),
  url: z.string().describe("Link target URL (http or https only)"),
  note: z.string().optional().describe("Optional detail shown next to the link"),
});

function httpUrl(raw: string): string | null {
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

const Links = defineComponent({
  name: "Links",
  description: "A list of labeled links; non-http(s) URLs render as plain text.",
  props: z.object({
    items: z.array(LinkItem).describe("Links to display"),
  }),
  component: ({ props }) => (
    <ul className="kb-openui-links">
      {props.items.map((item, index) => {
        const href = httpUrl(item.url);
        return (
          <li className="kb-openui-link-item" key={index}>
            {href ? (
              <a href={href} target="_blank" rel="noopener noreferrer">
                {item.label}
              </a>
            ) : (
              <span className="kb-openui-link-label">{item.label}</span>
            )}
            {item.note ? <span className="kb-openui-link-note">{item.note}</span> : null}
          </li>
        );
      })}
    </ul>
  ),
});

const sectionSchema = z.union([
  Summary.ref,
  Metrics.ref,
  Checklist.ref,
  Table.ref,
  Links.ref,
]);

const Report = defineComponent({
  name: "Report",
  description:
    "Root container for a structured report: a title, short status line, and ordered sections.",
  props: z.object({
    title: z.string().describe("Report title"),
    status: z.string().describe("Short status label, e.g. 'All checks passed'"),
    sections: z
      .array(sectionSchema)
      .describe("Ordered sections: Summary, Metrics, Checklist, Table, or Links"),
  }),
  component: ({ props, renderNode }) => (
    <section className="kb-openui-report">
      <header className="kb-openui-head">
        <h3 className="kb-openui-title">{props.title}</h3>
        <span className="kb-openui-status">{props.status}</span>
      </header>
      <div className="kb-openui-sections">{renderNode(props.sections)}</div>
    </section>
  ),
});

export const reportLibrary = createLibrary({
  components: [Report, Summary, Metrics, Checklist, Table, Links],
  root: "Report",
});
