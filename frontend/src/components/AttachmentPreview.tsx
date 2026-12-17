import { useState } from "react";

import { attachmentDownloadUrl, attachmentKind, attachmentThumbUrl, safeUrl } from "../utils";

interface PreviewFile {
  name: string;
  url?: string | null;
  mime?: string | null;
  is_image?: boolean | null;
}

/**
 * An attachment shown in place: images, video and audio natively; PDFs, HTML
 * and text in a frame (the bridge serves HTML under a sandbox CSP, and the
 * frame is sandboxed too). Anything else stays a link. Every preview keeps
 * Open and Download links.
 */
export function AttachmentPreview({ file }: { file: PreviewFile }) {
  const [failed, setFailed] = useState(false);
  const href = safeUrl(file.url);
  if (!href) return <span className="kb-attachment-name">{file.name}</span>;
  const kind = failed ? "file" : attachmentKind(file);
  const download = attachmentDownloadUrl(file.url);

  let body = null;
  if (kind === "image") {
    body = (
      <img
        src={attachmentThumbUrl(file.url) ?? href}
        alt={file.name}
        loading="lazy"
        decoding="async"
        onError={() => setFailed(true)}
      />
    );
  } else if (kind === "video") {
    body = <video src={href} controls preload="metadata" onError={() => setFailed(true)} />;
  } else if (kind === "audio") {
    body = <audio src={href} controls preload="metadata" onError={() => setFailed(true)} />;
  } else if (kind === "pdf" || kind === "text") {
    body = <iframe src={href} title={file.name} loading="lazy" />;
  } else if (kind === "html") {
    body = (
      <iframe src={href} title={file.name} loading="lazy" sandbox="allow-scripts allow-popups" />
    );
  }

  return (
    <figure className={`kb-attachment-preview kb-attachment-${kind}`}>
      {body}
      <figcaption>
        <span className="kb-attachment-name" title={file.name}>
          {body ? null : "📎 "}
          {file.name}
        </span>
        <a href={href} target="_blank" rel="noopener noreferrer">
          Open ↗
        </a>
        {download ? <a href={download}>Download</a> : null}
      </figcaption>
    </figure>
  );
}
