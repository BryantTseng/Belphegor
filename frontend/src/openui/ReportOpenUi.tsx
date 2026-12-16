import { useCallback, useMemo, useState } from "react";
import { Renderer, createParser } from "@openuidev/react-lang";
import { reportLibrary } from "./reportLibrary";

const parser = createParser(reportLibrary.toJSONSchema(), reportLibrary.root);

function isRenderable(source: string): boolean {
  try {
    const result = parser.parse(source);
    if (!result.root) return false;
    return result.meta.errors.every((error) => error.severity === "warning");
  } catch {
    return false;
  }
}

export default function ReportOpenUi({ source }: { source: string }) {
  const valid = useMemo(() => isRenderable(source), [source]);
  const [failed, setFailed] = useState(false);
  const onError = useCallback(
    (errors: { severity?: string }[]) => {
      if (errors.some((error) => error.severity !== "warning")) setFailed(true);
    },
    [],
  );
  if (!valid || failed) return null;
  return (
    <section className="kb-report-openui" aria-label="OpenUI report block">
      <Renderer response={source} library={reportLibrary} onError={onError} />
    </section>
  );
}
