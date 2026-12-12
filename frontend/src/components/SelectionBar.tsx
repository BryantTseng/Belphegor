import type { BoardColumn } from "../types";
import { SelectMenu } from "./SelectMenu";

interface Props {
  count: number;
  allSelected: boolean;
  columns: BoardColumn[];
  /** A bulk move or delete is running; every action waits for it. */
  busy: boolean;
  onSelectAll: () => void;
  onClear: () => void;
  onMove: (listId: string) => void;
  onDelete: () => void;
}

/** Bulk-action bar shown above the board while any card is selected. */
export function SelectionBar({
  count,
  allSelected,
  columns,
  busy,
  onSelectAll,
  onClear,
  onMove,
  onDelete,
}: Props) {
  return (
    <div className="kb-selection-bar" role="toolbar" aria-label="Selected cards">
      <span className="kb-selection-count">{count} selected</span>
      <button
        type="button"
        className="kb-btn kb-btn-sm"
        onClick={onSelectAll}
        disabled={allSelected || busy}
      >
        Select all
      </button>
      <SelectMenu
        value="Move to..."
        options={columns.map((column) => ({ id: column.id, label: column.name }))}
        onChange={onMove}
        ariaLabel="Move selected cards to column"
        disabled={busy}
      />
      <button
        type="button"
        className="kb-btn kb-btn-sm kb-btn-danger"
        onClick={onDelete}
        disabled={busy}
      >
        Delete
      </button>
      <button type="button" className="kb-btn kb-btn-sm" onClick={onClear} disabled={busy}>
        Clear
      </button>
    </div>
  );
}
