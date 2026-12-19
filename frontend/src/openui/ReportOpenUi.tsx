import { useCallback, useEffect, useState } from "react";
import { Renderer } from "@openuidev/react-lang";
import { OpenUiFallback } from "./OpenUiFallback";
import { reportLibrary } from "./reportLibrary";

export default function ReportOpenUi({ source }: { source: string }) {
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    setFailed(false);
  }, [source]);
  const onError = useCallback(
    (errors: { severity?: string }[]) => {
      if (errors.some((error) => error.severity !== "warning")) setFailed(true);
    },
    [],
  );
  if (!source.trim() || failed) return <OpenUiFallback source={source} />;
  return (
    <section className="kb-report-openui" aria-label="OpenUI report block">
      <Renderer response={source} library={reportLibrary} onError={onError} />
    </section>
  );
}
