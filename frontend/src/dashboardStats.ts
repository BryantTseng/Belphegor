/**
 * Board summary counts for the /kanban dashboard KPI strip.
 *
 * React-free and pure: `BoardPage` derives the numbers once per render from the
 * board payload, so the strip never needs a new endpoint or invented deltas.
 * Columns are mapped to pipeline stages by name; cards whose list id the board
 * no longer knows fall back to `backlog`, matching the board's neutral stage.
 */

import { stageKey } from "./stageTone.ts";
import type { StageKey } from "./stageTone.ts";
import type { BoardColumn, Card } from "./types";

export interface DashboardStats {
  total: number;
  inProgress: number;
  needs: number;
  done: number;
  queued: number;
  activeRuns: number;
  perStage: Record<StageKey, number>;
}

/** A live card is one whose run is executing, planning, or auditing. */
function isActiveRun(card: Card): boolean {
  return card.active === "run" || card.active === "plan" || card.active === "audit";
}

export function dashboardStats(columns: BoardColumn[], cards: Card[]): DashboardStats {
  const perStage: Record<StageKey, number> = {
    backlog: 0,
    todo: 0,
    queue: 0,
    planning: 0,
    needs: 0,
    doing: 0,
    done: 0,
  };

  const stageByList = new Map<string, StageKey>();
  for (const column of columns) {
    stageByList.set(column.id, stageKey(column.name, column.type));
  }

  let activeRuns = 0;
  let queued = 0;
  for (const card of cards) {
    const stage = stageByList.get(card.list_id) ?? "backlog";
    perStage[stage] += 1;
    if (isActiveRun(card)) activeRuns += 1;
    else if (card.active === "queued") queued += 1;
  }

  return {
    total: cards.length,
    inProgress: perStage.doing + perStage.planning,
    needs: perStage.needs,
    done: perStage.done,
    queued,
    activeRuns,
    perStage,
  };
}
