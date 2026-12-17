import { useMemo } from "react";
import { SafeHtml } from "../components/Shared";
import { extractOpenUiBlocks } from "./extract";
import { OpenUiBlock } from "./OpenUiBlock";

export function OpenUiMarkdown({ html, text }: { html?: string | null; text?: string | null }) {
  const openUi = useMemo(() => extractOpenUiBlocks(html ?? ""), [html]);
  return (
    <>
      {openUi.blocks.map((source, index) => (
        <OpenUiBlock key={index} source={source} />
      ))}
      {openUi.blocks.length === 0 || openUi.html.trim() ? (
        <SafeHtml html={openUi.html} text={text} />
      ) : null}
    </>
  );
}
