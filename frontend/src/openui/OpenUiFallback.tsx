/** Fallback code block rendered when an OpenUI block cannot be parsed or loaded. */
export function OpenUiFallback({ source }: { source: string }) {
  return (
    <section
      className="kb-report-openui kb-report-openui-fallback"
      aria-label="OpenUI source fallback"
    >
      <pre>
        <code className="lang-openui">{source}</code>
      </pre>
    </section>
  );
}
