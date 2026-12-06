import { useEffect, useRef, useState } from "react";
import type { ChangeEvent, ClipboardEvent, DragEvent, RefObject } from "react";
import type { UploadResponse } from "./types";
import {
  collectClipboardFiles,
  insertMarkdownAt,
  isFileDrag,
  uploadMarkdown,
} from "./utils";

/** Chip shown while a file is being uploaded. */
export interface PendingUpload {
  key: string;
  name: string;
  previewUrl?: string;
}

interface Options {
  cardId: string;
  value: string;
  setValue: (next: string) => void;
  onUpload: (cardId: string, file: File) => Promise<UploadResponse>;
  uploadPending?: boolean;
  notify: (text: string, error?: boolean) => void;
}

interface AttachmentComposer {
  textareaRef: RefObject<HTMLTextAreaElement | null>;
  fileInputRef: RefObject<HTMLInputElement | null>;
  uploads: PendingUpload[];
  dragging: boolean;
  busy: boolean;
  onSelect: () => void;
  onPaste: (event: ClipboardEvent<HTMLTextAreaElement>) => void;
  onDragOver: (event: DragEvent<HTMLElement>) => void;
  onDragLeave: (event: DragEvent<HTMLElement>) => void;
  onDrop: (event: DragEvent<HTMLElement>) => void;
  openFilePicker: () => void;
  onFileInputChange: (event: ChangeEvent<HTMLInputElement>) => void;
}

function uploadKey(file: File): string {
  return `${file.name}-${file.size}-${file.lastModified}-${Math.random().toString(36).slice(2)}`;
}

/**
 * Shared paste/drop/attach pipeline for comment and description textareas.
 * Uploads insert Markdown at the last caret, sequentially so each insertion
 * sees the previous one; a caret state drives focus/selection after React
 * commits the new controlled value.
 */
export function useAttachmentComposer(opts: Options): AttachmentComposer {
  const { cardId, value, setValue, onUpload, uploadPending = false, notify } = opts;
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const textRef = useRef(value);
  const selectionRef = useRef<{ start: number; end: number } | null>(null);
  const [caret, setCaret] = useState<number | null>(null);
  const [uploads, setUploads] = useState<PendingUpload[]>([]);
  const [dragging, setDragging] = useState(false);

  // Keep the latest controlled value in sync. The saved caret survives value
  // changes so an Attach/drop after typing mid-text still inserts at the
  // last caret even once the textarea has blurred.
  useEffect(() => {
    textRef.current = value;
  }, [value]);

  // Restore the caret after an upload inserts Markdown into the controlled textarea.
  useEffect(() => {
    if (caret == null) return;
    const el = textareaRef.current;
    if (el) {
      el.focus();
      el.setSelectionRange(caret, caret);
    }
    setCaret(null);
  }, [caret, value]);

  const busy = uploadPending || uploads.length > 0;

  const insertMarkdown = (markdown: string) => {
    const el = textareaRef.current;
    const current = textRef.current;
    const selection = selectionRef.current;
    const focused = el != null && document.activeElement === el;
    const start = selection?.start ?? (focused && el ? el.selectionStart : current.length);
    const end = selection?.end ?? (focused && el ? el.selectionEnd : current.length);
    const result = insertMarkdownAt(current, markdown, start, end);
    // Keep both refs in sync immediately: the next sequential upload runs
    // before React's effect commits the previous insertion, and it should
    // append after the markdown we just inserted.
    textRef.current = result.value;
    selectionRef.current = { start: result.caret, end: result.caret };
    setValue(result.value);
    setCaret(result.caret);
  };

  const handleFiles = async (incoming: FileList | File[] | null) => {
    const files = incoming ? Array.from(incoming) : [];
    if (files.length === 0) return;
    const entries: PendingUpload[] = files.map((file) => ({
      key: uploadKey(file),
      name: file.name,
      previewUrl: file.type.startsWith("image/") ? URL.createObjectURL(file) : undefined,
    }));
    setUploads((prev) => [...prev, ...entries]);
    // Upload sequentially so each Markdown insertion sees the previous one.
    for (let index = 0; index < files.length; index += 1) {
      const file = files[index];
      const entry = entries[index];
      try {
        const response = await onUpload(cardId, file);
        const { id, name, is_image } = response.attachment;
        insertMarkdown(uploadMarkdown({ id, name, is_image: Boolean(is_image) }));
      } catch (error) {
        notify(error instanceof Error ? error.message : `Upload failed: ${file.name}`, true);
      } finally {
        setUploads((prev) => prev.filter((upload) => upload.key !== entry.key));
        if (entry.previewUrl) URL.revokeObjectURL(entry.previewUrl);
      }
    }
  };

  const onPaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const clipboard = event.clipboardData;
    if (!clipboard) return;
    const files = collectClipboardFiles(clipboard);
    if (files.length === 0) return;
    event.preventDefault();
    // A mixed clipboard (e.g. a copied caption plus a screenshot) still has text.
    const pastedText = clipboard.getData("text/plain");
    if (pastedText) insertMarkdown(pastedText);
    void handleFiles(files);
  };

  const onSelect = () => {
    const el = textareaRef.current;
    if (!el) return;
    selectionRef.current = { start: el.selectionStart, end: el.selectionEnd };
  };

  const onDragOver = (event: DragEvent<HTMLElement>) => {
    if (!isFileDrag(event.dataTransfer?.types)) return;
    event.preventDefault();
    setDragging(true);
  };

  const onDragLeave = (event: DragEvent<HTMLElement>) => {
    if (event.currentTarget.contains(event.relatedTarget as Node | null)) return;
    setDragging(false);
  };

  const onDrop = (event: DragEvent<HTMLElement>) => {
    if (!isFileDrag(event.dataTransfer?.types)) return;
    event.preventDefault();
    setDragging(false);
    void handleFiles(event.dataTransfer?.files ?? null);
  };

  const openFilePicker = () => {
    fileInputRef.current?.click();
  };

  const onFileInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    const files = event.target.files;
    if (files && files.length > 0) void handleFiles(files);
    event.target.value = "";
  };

  return {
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
  };
}
