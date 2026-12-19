import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getReport, queryKeys, refreshPrLinks, submitAccess, submitReport } from "../api";
import type {
  PrLink,
  ReportAction,
  ReportActionInput,
  ReportAnswer,
  ReportQuestion,
  UploadResponse,
} from "../types";
import { useEscape, useColorScheme } from "../hooks";
import { useAttachmentComposer } from "../useAttachmentComposer";
import { ErrorNotice, Skeleton } from "./Shared";
import { ImageLightbox } from "./ImageLightbox";
import type { ImageLightboxTarget } from "./ImageLightbox";
import { UploadChips } from "./UploadChips";
import { isModEnter, safeUrl } from "../utils";
import { AttachmentPreview } from "./AttachmentPreview";
import { olderPrLinks, primaryPrLink } from "../prSummary";
import { OpenUiMarkdown } from "../openui/OpenUiMarkdown";

interface Props {
  cardId: string;
  commentId: string;
  onClose: () => void;
  /** Called after a successful action so the drawer/board can refresh. */
  onChanged: () => void;
  onUpload: (cardId: string, file: File) => Promise<UploadResponse>;
  uploadPending: boolean;
  notify: (text: string, error?: boolean) => void;
}

type ReportMutationInput = Pick<ReportActionInput, "action" | "answers" | "reply_text">;

const MERMAID_URL = "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";

/** Visuals inside the report body that open the in-place lightbox. */
const ZOOM_SELECTOR =
  ".kb-markdown img, .kb-attachment-image img, .mermaid-wrap svg, .diagram-img";

/** Display label for a saved PR link; falls back to repo/number, then the URL. */
function prLinkLabel(link: PrLink): string {
  if (link.label) return link.label;
  if (link.repo && link.number != null && link.number !== "") {
    return `${link.repo} #${link.number}`;
  }
  if (link.repo) return link.repo;
  if (link.title) return link.title;
  return link.url;
}

/** Recommended option for a single-choice question, falling back to the first. */
function defaultSelection(question: ReportQuestion): string[] {
  if (question.multi) return [];
  const option = question.options.find((item) => item.recommended) ?? question.options[0];
  return option ? [option.label] : [];
}

/**
 * Native centered bottom-sheet report/Q&A panel opened from the card drawer:
 * it slides up from the bottom edge on top of the drawer. Mirrors the
 * standalone /report page: renders the saved report HTML plus the same review
 * actions, and refreshes the card once an action is accepted.
 */
export function ReportPanel({
  cardId,
  commentId,
  onClose,
  onChanged,
  onUpload,
  uploadPending,
  notify,
}: Props) {
  const closeRef = useRef<HTMLButtonElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);
  const initialisedRef = useRef<string | null>(null);
  /** Original Mermaid sources so a theme flip can re-render from scratch. */
  const mermaidSourcesRef = useRef<WeakMap<Element, string>>(new WeakMap());
  const scheme = useColorScheme();
  const queryClient = useQueryClient();
  const [selections, setSelections] = useState<Record<string, string[]>>({});
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [replyText, setReplyText] = useState("");
  const [flash, setFlash] = useState<string | null>(null);
  const [zoomTarget, setZoomTarget] = useState<ImageLightboxTarget | null>(null);

  const {
    textareaRef,
    fileInputRef,
    uploads,
    dragging,
    busy,
    onSelect,
    onPaste,
    onDragOver,
    onDragLeave,
    onDrop,
    openFilePicker,
    onFileInputChange,
  } = useAttachmentComposer({
    cardId,
    value: replyText,
    setValue: setReplyText,
    onUpload,
    uploadPending,
    notify,
  });

  useEscape(true, onClose);

  useEffect(() => {
    closeRef.current?.focus();
  }, [commentId]);

  useEffect(() => {
    setReplyText("");
    setFlash(null);
  }, [cardId, commentId]);

  const reportQuery = useQuery({
    queryKey: queryKeys.report(cardId, commentId),
    queryFn: ({ signal }) => getReport(cardId, commentId, signal),
  });

  const response = reportQuery.data;
  const report = response?.report;
  const questions = report?.questions ?? [];

  // Seed the form once per report so a background refetch never wipes edits.
  useEffect(() => {
    if (!report || initialisedRef.current === report.comment_id) return;
    initialisedRef.current = report.comment_id;
    const next: Record<string, string[]> = {};
    for (const question of report.questions ?? []) next[question.id] = defaultSelection(question);
    setSelections(next);
    setNotes({});
  }, [report]);

  // Render mermaid diagrams when the report body contains them. Failures are
  // swallowed so the raw <pre class="mermaid"> text remains readable offline.
  // Re-runs on a scheme flip: the saved source is restored first, since Mermaid
  // replaces the node content with an SVG and would otherwise skip processed
  // nodes. The CDN import is cached by the browser after the first pass.
  useEffect(() => {
    const host = bodyRef.current;
    if (!host || host.querySelectorAll("pre.mermaid").length === 0) return;
    let cancelled = false;
    void (async () => {
      try {
        const mod = await import(/* @vite-ignore */ MERMAID_URL);
        if (cancelled) return;
        const mermaid = mod?.default ?? mod;
        const nodes = host.querySelectorAll("pre.mermaid");
        if (nodes.length === 0) return;
        for (const node of nodes) {
          const saved = mermaidSourcesRef.current.get(node);
          if (saved == null) {
            mermaidSourcesRef.current.set(node, node.textContent ?? "");
          } else {
            node.textContent = saved;
            node.removeAttribute("data-processed");
          }
        }
        if (cancelled) return;
        mermaid?.initialize?.({
          startOnLoad: false,
          theme: scheme === "dark" ? "dark" : "default",
        });
        if (cancelled) return;
        await mermaid?.run?.({ nodes });
      } catch {
        /* offline / CDN failure: leave the raw diagram text in place */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [report?.body_html, scheme]);

  // Delegated zoom handling for every visual in the report body: body markdown
  // images, attachment thumbnails, fenced diagram images and Mermaid SVGs.
  // Delegation also covers SVGs Mermaid renders after this effect runs.
  useEffect(() => {
    const host = bodyRef.current;
    if (!host) return;

    const targetFor = (node: Element | null): ImageLightboxTarget | null => {
      if (!node || !host.contains(node)) return null;
      if (node instanceof SVGSVGElement) return { svg: node, alt: "diagram" };
      if (node instanceof HTMLImageElement) {
        return { src: node.currentSrc || node.src, alt: node.alt };
      }
      return null;
    };

    const findNode = (target: EventTarget | null): Element | null => {
      if (!(target instanceof Element)) return null;
      const node = target.closest(ZOOM_SELECTOR);
      return node && host.contains(node) ? node : null;
    };

    const onClick = (event: MouseEvent): void => {
      // Modified / middle clicks keep the anchor's native open-in-new-tab.
      if (event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const candidate = targetFor(findNode(event.target));
      if (!candidate) return;
      event.preventDefault();
      setZoomTarget(candidate);
    };

    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key !== "Enter" && event.key !== " ") return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const node = event.target instanceof Element ? event.target.closest(".kb-markdown img") : null;
      const candidate = targetFor(node);
      if (!candidate) return;
      event.preventDefault();
      setZoomTarget(candidate);
    };

    host.addEventListener("click", onClick);
    host.addEventListener("keydown", onKeyDown);
    return () => {
      host.removeEventListener("click", onClick);
      host.removeEventListener("keydown", onKeyDown);
    };
  }, [report?.body_html]);

  // Body markdown images and attachment images are not natively focusable;
  // make them keyboard operable.
  useEffect(() => {
    const host = bodyRef.current;
    if (!host) return;
    for (const img of host.querySelectorAll<HTMLImageElement>(".kb-markdown img, .kb-attachment-image img")) {
      img.tabIndex = 0;
      img.setAttribute("role", "button");
      const alt = img.alt.trim();
      img.setAttribute("aria-label", alt ? `Zoom image: ${alt}` : "Zoom image");
    }
  }, [report?.body_html]);

  const mutation = useMutation({
    mutationFn: (input: ReportMutationInput) =>
      submitReport({ card_id: cardId, comment_id: commentId, ...input }),
    onSuccess: (data, variables) => {
      const message = data.flash?.trim() || "Report action submitted.";
      setFlash(message);
      notify(message);
      if (variables.action === "free_reply") {
        setReplyText("");
      }
      void reportQuery.refetch();
      onChanged();
    },
    onError: (error) => {
      const message = error instanceof Error ? error.message : "Report action failed";
      notify(message, true);
    },
  });

  const prSync = useMutation({
    mutationFn: () => refreshPrLinks(cardId),
    onSuccess: (data) => {
      const count = data.links?.length ?? 0;
      const rawError = data.pr_sync?.last_error;
      const syncError = typeof rawError === "string" ? rawError.trim() : "";
      const message =
        count > 0
          ? `Found ${count} pull request link(s).`
          : syncError
            ? `No pull request links found: ${syncError}`
            : "No pull request links found yet.";
      setFlash(message);
      notify(message);
      void queryClient.invalidateQueries({ queryKey: queryKeys.report(cardId, commentId) });
      onChanged();
    },
    onError: (error) => {
      const message = error instanceof Error ? error.message : "PR link refresh failed";
      notify(message, true);
    },
  });

  const runAction = (action: ReportAction, extra?: Omit<ReportMutationInput, "action">) => {
    if (mutation.isPending) return;
    setFlash(null);
    mutation.mutate({ action, ...extra });
  };

  const accessMutation = useMutation({
    mutationFn: (input: { action: "approve" | "deny"; items: string[] }) =>
      submitAccess({ card_id: cardId, comment_id: commentId, ...input }),
    onSuccess: (data) => {
      const message = data.flash?.trim() || "Access request updated.";
      setFlash(message);
      notify(message);
      void reportQuery.refetch();
      onChanged();
    },
    onError: (error) => {
      const message = error instanceof Error ? error.message : "Access request failed";
      notify(message, true);
    },
  });

  const runAccess = (action: "approve" | "deny", items: string[]) => {
    if (accessMutation.isPending) return;
    setFlash(null);
    accessMutation.mutate({ action, items });
  };

  const access = report?.access ?? null;
  const accessPending = accessMutation.isPending;
  const pendingItems = accessPending ? accessMutation.variables?.items ?? [] : [];
  const accessAllPending =
    accessPending &&
    accessMutation.variables?.action === "approve" &&
    pendingItems.length === (access?.items.length ?? 0);
  const approveAllLabel = accessAllPending
    ? access?.items.length === 1
      ? `Approving ${access.items[0]}…`
      : "Approving…"
    : "Approve all";

  const buildAnswers = (): Record<string, ReportAnswer> => {
    const answers: Record<string, ReportAnswer> = {};
    for (const question of questions) {
      const note = (notes[question.id] ?? "").trim();
      answers[question.id] = {
        selected: selections[question.id] ?? [],
        ...(note ? { note } : {}),
      };
    }
    return answers;
  };

  const toggleOption = (question: ReportQuestion, label: string, checked: boolean) => {
    setSelections((prev) => {
      const current = prev[question.id] ?? [];
      if (!question.multi) return { ...prev, [question.id]: checked ? [label] : [] };
      const has = current.includes(label);
      if (checked && !has) return { ...prev, [question.id]: [...current, label] };
      if (!checked && has) {
        return { ...prev, [question.id]: current.filter((value) => value !== label) };
      }
      return prev;
    });
  };

  const done = report?.status === "DONE";
  const canApprovePlan = !done && report?.phase === "plan";
  const trimmedReply = replyText.trim();
  const canSendReply = trimmedReply.length > 0;
  const badgeLabel = done ? "Ready for Review" : "Needs Your Input";
  const agentModel = [report?.agent_name, report?.model].filter(Boolean).join(" · ");
  const standalone = safeUrl(response?.url);

  return (
    <aside
      className="kb-report-panel"
      role="dialog"
      aria-modal="true"
      aria-label={report ? `${report.title} — Report` : "Report"}
    >
      <header className="kb-report-head">
        <div className="kb-report-head-main">
          <div className="kb-report-meta">
            {report ? (
              <span className={`kb-report-badge ${done ? "kb-report-badge-done" : "kb-report-badge-input"}`}>
                {badgeLabel}
              </span>
            ) : null}
            {report?.mode ? <span className="kb-report-pill">{report.mode}</span> : null}
            {agentModel ? <span className="kb-report-pill">{agentModel}</span> : null}
            {report?.git_footer ? (
              <span className="kb-report-pill kb-report-pill-mono" title={report.git_footer}>
                {report.git_footer}
              </span>
            ) : null}
          </div>
          <h2 className="kb-report-title">{report?.title ?? "Loading report…"}</h2>
        </div>
        <div className="kb-report-head-actions">
          {standalone ? (
            <a
              className="kb-report-standalone"
              href={standalone}
              target="_blank"
              rel="noopener noreferrer"
            >
              Open standalone ↗
            </a>
          ) : null}
          <button
            type="button"
            ref={closeRef}
            className="kb-btn kb-btn-ghost kb-btn-icon"
            onClick={onClose}
            aria-label="Close report"
            title="Close report (Esc)"
          >
            ✕
          </button>
        </div>
      </header>

      <div className="kb-report-body" ref={bodyRef}>
        {flash ? (
          <div className="kb-report-flash" role="status">
            {flash}
          </div>
        ) : null}

        {reportQuery.isError ? (
          <ErrorNotice error={reportQuery.error} onRetry={() => void reportQuery.refetch()} />
        ) : reportQuery.isLoading ? (
          <Skeleton lines={10} />
        ) : !report ? (
          <ErrorNotice
            error={new Error("Report not available")}
            onRetry={() => void reportQuery.refetch()}
          />
        ) : (
          <div className="kb-report-grid">
            <div className="kb-report-main">
              <OpenUiMarkdown html={report.body_html} />
              {(report.attachments ?? []).length > 0 ? (
                <section className="kb-report-attachments">
                  <h3>Attachments &amp; Visuals</h3>
                  <div className="kb-report-attachment-grid">
                    {(report.attachments ?? []).map((attachment) => (
                      <AttachmentPreview
                        key={`${attachment.name}-${attachment.url}`}
                        file={attachment}
                      />
                    ))}
                  </div>
                </section>
              ) : null}
              <section className="kb-report-attachments" aria-label="Pull requests">
                <div className="kb-report-section-head">
                  <h3>🔗 Pull requests</h3>
                  <button
                    type="button"
                    className="kb-btn kb-btn-ghost"
                    disabled={prSync.isPending}
                    onClick={() => {
                      setFlash(null);
                      prSync.mutate();
                    }}
                    title="Re-check the workspace branches for pull requests"
                  >
                    {prSync.isPending ? "Refreshing…" : "Refresh PR links"}
                  </button>
                </div>
                {(report.pr_links ?? []).length > 0 ? (
                  (() => {
                    const links = report.pr_links ?? [];
                    const primary = primaryPrLink(links);
                    const older = olderPrLinks(links);
                    if (!primary) return <p className="kb-muted">No pull requests found yet.</p>;
                    const primaryHref = safeUrl(primary.url);
                    const primaryLabel = prLinkLabel(primary);
                    const primaryState = primary.state?.trim();
                    return (
                      <>
                        <div className="kb-report-pr-primary">
                          {primaryHref ? (
                            <a
                              className="kb-report-pr-link"
                              href={primaryHref}
                              target="_blank"
                              rel="noopener noreferrer"
                              title={primaryLabel}
                            >
                              <span className="kb-report-pr-label">{primaryLabel}</span>
                              <span aria-hidden="true">↗</span>
                            </a>
                          ) : (
                            <span className="kb-report-pr-label" title={primaryLabel}>
                              {primaryLabel}
                            </span>
                          )}
                          {primaryState ? (
                            <span className="kb-report-pill">{primaryState.toLowerCase()}</span>
                          ) : null}
                          {primary.branch ? (
                            <span className="kb-report-pr-branch" title={primary.branch}>
                              {primary.branch}
                            </span>
                          ) : null}
                        </div>
                        {older.length > 0 ? (
                          <details className="kb-report-pr-older">
                            <summary>
                              {older.length} older pull request{older.length === 1 ? "" : "s"}
                            </summary>
                            <ul className="kb-report-link-list">
                              {older.map((link, index) => {
                                const href = safeUrl(link.url);
                                const label = prLinkLabel(link);
                                return (
                                  <li key={`${link.url}-${index}`}>
                                    {href ? (
                                      <a href={href} target="_blank" rel="noopener noreferrer">
                                        {label}
                                      </a>
                                    ) : (
                                      <span>{label}</span>
                                    )}
                                  </li>
                                );
                              })}
                            </ul>
                          </details>
                        ) : null}
                      </>
                    );
                  })()
                ) : (
                  <p className="kb-muted">No pull requests found yet.</p>
                )}
              </section>
              {(report.followups ?? []).length > 0 ? (
                <section className="kb-report-attachments" aria-label="Follow-ups">
                  <h3>Follow-ups</h3>
                  <ul className="kb-report-link-list">
                    {(report.followups ?? []).map((item, index) => (
                      <li key={`${index}-${item}`}>{item}</li>
                    ))}
                  </ul>
                </section>
              ) : null}
            </div>

            <aside className="kb-report-actions" aria-label="Report actions">
              {access?.still_open ? (
                <div className="kb-report-action-card kb-report-access">
                  <h3>🔐 Access requested</h3>
                  <div className="kb-report-access-items">
                    {access.items.map((item) => (
                      <code key={item}>{item}</code>
                    ))}
                  </div>
                  {access.reason ? (
                    <p className="kb-muted kb-report-access-reason">Why: {access.reason}</p>
                  ) : null}
                  <p className="kb-report-access-tip">Approves in-place — no new tab.</p>
                  {accessMutation.isError ? <ErrorNotice error={accessMutation.error} /> : null}
                  <div className="kb-report-action-row">
                    {access.items.length > 1
                      ? access.items.map((item) => {
                          const pendingThis = pendingItems.length === 1 && pendingItems[0] === item;
                          return (
                            <button
                              key={item}
                              type="button"
                              className="kb-btn"
                              disabled={accessPending}
                              onClick={() => runAccess("approve", [item])}
                            >
                              {pendingThis ? `Approving ${item}…` : `Approve ${item}`}
                            </button>
                          );
                        })
                      : null}
                    <button
                      type="button"
                      className="kb-btn kb-btn-primary"
                      disabled={accessPending}
                      onClick={() => runAccess("approve", access.items)}
                    >
                      {approveAllLabel}
                    </button>
                    <button
                      type="button"
                      className="kb-btn"
                      disabled={accessPending}
                      onClick={() => runAccess("deny", access.items)}
                    >
                      {accessPending && accessMutation.variables?.action === "deny"
                        ? "Denying…"
                        : "Deny"}
                    </button>
                  </div>
                </div>
              ) : null}

              {!report.still_open ? (
                <div className="kb-report-action-card">
                  <h3>Action status</h3>
                  <p className="kb-muted">
                    This report has already been answered or superseded by a newer comment.
                  </p>
                  <div className="kb-report-action-row">
                    <button type="button" className="kb-btn" onClick={onClose}>
                      Close
                    </button>
                  </div>
                </div>
              ) : done ? (
                <div
                  className={`kb-report-action-card${dragging ? " kb-composer-dragging" : ""}`}
                  onDragOver={onDragOver}
                  onDragLeave={onDragLeave}
                  onDrop={onDrop}
                >
                  <h3>Review Actions</h3>
                  <textarea
                    ref={textareaRef}
                    className="kb-report-textarea"
                    rows={3}
                    value={replyText}
                    placeholder="Optional feedback or follow-up instructions…"
                    disabled={mutation.isPending}
                    onChange={(event) => setReplyText(event.target.value)}
                    onPaste={onPaste}
                    onSelect={onSelect}
                    onKeyDown={(event) => {
                      if (!isModEnter(event) || mutation.isPending || busy || !canSendReply) return;
                      event.preventDefault();
                      runAction("free_reply", { reply_text: trimmedReply });
                    }}
                  />
                  <input
                    ref={fileInputRef}
                    type="file"
                    multiple
                    hidden
                    onChange={onFileInputChange}
                  />
                  <UploadChips uploads={uploads} label="Attachments uploading" />
                  {mutation.isError ? <ErrorNotice error={mutation.error} /> : null}
                  <div className="kb-report-action-row">
                    <button
                      type="button"
                      className="kb-btn kb-btn-primary"
                      disabled={mutation.isPending || busy || !canSendReply}
                      onClick={() => {
                        if (canSendReply) runAction("free_reply", { reply_text: trimmedReply });
                      }}
                    >
                      Post Follow-up
                    </button>
                    <button
                      type="button"
                      className="kb-btn kb-btn-ghost kb-btn-sm"
                      onClick={openFilePicker}
                      disabled={mutation.isPending || busy}
                      title="Attach files (paste or drop also works)"
                    >
                      Attach
                    </button>
                    <span className="kb-muted kb-small">Ctrl/Cmd+Enter to send</span>
                    <button
                      type="button"
                      className="kb-btn"
                      disabled={mutation.isPending}
                      onClick={() => runAction("audit")}
                    >
                      🔍 Run Audit
                    </button>
                    <button
                      type="button"
                      className="kb-btn"
                      disabled={mutation.isPending}
                      onClick={() => runAction("mark_done")}
                    >
                      ✅ Mark Done
                    </button>
                  </div>
                </div>
              ) : questions.length > 0 ? (
                <div className="kb-report-action-card">
                  <h3>Your Decisions</h3>
                  <p className="kb-muted">
                    Submitting answers does not approve implementation.
                  </p>
                  {questions.map((question, index) => {
                    const chosen = selections[question.id] ?? [];
                    const inputType = question.multi ? "checkbox" : "radio";
                    return (
                      <div key={question.id} className="kb-report-question">
                        <div className="kb-report-question-title">
                          <span className="kb-report-question-num">{index + 1}</span>
                          <span>{question.prompt}</span>
                        </div>
                        <div className="kb-report-options">
                          {question.options.map((option) => (
                            <label key={option.label} className="kb-report-option">
                              <input
                                type={inputType}
                                name={question.id}
                                value={option.label}
                                checked={chosen.includes(option.label)}
                                disabled={mutation.isPending}
                                onChange={(event) =>
                                  toggleOption(question, option.label, event.target.checked)
                                }
                              />
                              <span>
                                {option.label}
                                {option.recommended ? (
                                  <span className="kb-report-rec">Recommended</span>
                                ) : null}
                              </span>
                            </label>
                          ))}
                          {!question.multi && chosen.length > 0 ? (
                            <button
                              type="button"
                              className="kb-btn kb-btn-ghost kb-btn-sm"
                              disabled={mutation.isPending}
                              onClick={() => toggleOption(question, chosen[0], false)}
                            >
                              Clear selection
                            </button>
                          ) : null}
                        </div>
                        <input
                          className="kb-report-note"
                          type="text"
                          value={notes[question.id] ?? ""}
                          placeholder="Optional note or override…"
                          disabled={mutation.isPending}
                          onChange={(event) => {
                            const nextValue = event.target.value;
                            const hadNote = (notes[question.id] ?? "").trim().length > 0;
                            setNotes((prev) => ({ ...prev, [question.id]: nextValue }));
                            if (!question.multi && !hadNote && nextValue.trim().length > 0) {
                              setSelections((prev) => ({ ...prev, [question.id]: [] }));
                            }
                          }}
                        />
                      </div>
                    );
                  })}
                  {mutation.isError ? <ErrorNotice error={mutation.error} /> : null}
                  <div className="kb-report-action-row">
                    {canApprovePlan ? (
                      <button
                        type="button"
                        className="kb-btn kb-btn-primary"
                        disabled={mutation.isPending}
                        onClick={() => runAction("proceed", { answers: buildAnswers() })}
                      >
                        {mutation.isPending ? "Working…" : "Approve & Implement"}
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className={canApprovePlan ? "kb-btn" : "kb-btn kb-btn-primary"}
                      disabled={mutation.isPending}
                      onClick={() => runAction("submit", { answers: buildAnswers() })}
                    >
                      Submit Answers Only
                    </button>
                    {canApprovePlan ? (
                      <button
                        type="button"
                        className="kb-btn"
                        disabled={mutation.isPending}
                        onClick={() => runAction("proceed_defaults")}
                      >
                        Use Defaults &amp; Implement
                      </button>
                    ) : null}
                  </div>
                </div>
              ) : (
                <div
                  className={`kb-report-action-card${dragging ? " kb-composer-dragging" : ""}`}
                  onDragOver={onDragOver}
                  onDragLeave={onDragLeave}
                  onDrop={onDrop}
                >
                  <h3>Reply &amp; Resume</h3>
                  <p className="kb-muted">
                    No structured questions were found in this report, so reply below and the
                    agent will resume.
                  </p>
                  {report.phase === "plan" ? (
                    <div className="kb-report-action-row">
                      <button
                        type="button"
                        className="kb-btn kb-btn-primary"
                        disabled={mutation.isPending}
                        onClick={() => runAction("proceed")}
                      >
                        {mutation.isPending ? "Starting…" : "🚀 Approve & Implement"}
                      </button>
                    </div>
                  ) : null}
                  <textarea
                    ref={textareaRef}
                    className="kb-report-textarea"
                    rows={4}
                    value={replyText}
                    placeholder="Type your reply…"
                    disabled={mutation.isPending}
                    onChange={(event) => setReplyText(event.target.value)}
                    onPaste={onPaste}
                    onSelect={onSelect}
                    onKeyDown={(event) => {
                      if (!isModEnter(event) || mutation.isPending || busy || !canSendReply) return;
                      event.preventDefault();
                      runAction("free_reply", { reply_text: trimmedReply });
                    }}
                  />
                  <input
                    ref={fileInputRef}
                    type="file"
                    multiple
                    hidden
                    onChange={onFileInputChange}
                  />
                  <UploadChips uploads={uploads} label="Attachments uploading" />
                  {mutation.isError ? <ErrorNotice error={mutation.error} /> : null}
                  <div className="kb-report-action-row">
                    <button
                      type="button"
                      className="kb-btn kb-btn-primary"
                      disabled={mutation.isPending || busy || !canSendReply}
                      onClick={() => {
                        if (canSendReply) runAction("free_reply", { reply_text: trimmedReply });
                      }}
                    >
                      {mutation.isPending ? "Sending…" : "Send Reply & Resume"}
                    </button>
                    <button
                      type="button"
                      className="kb-btn kb-btn-ghost kb-btn-sm"
                      onClick={openFilePicker}
                      disabled={mutation.isPending || busy}
                      title="Attach files (paste or drop also works)"
                    >
                      Attach
                    </button>
                    <span className="kb-muted kb-small">Ctrl/Cmd+Enter to send</span>
                  </div>
                </div>
              )}
            </aside>
          </div>
        )}
      </div>

      {zoomTarget ? (
        <ImageLightbox target={zoomTarget} onClose={() => setZoomTarget(null)} />
      ) : null}
    </aside>
  );
}
