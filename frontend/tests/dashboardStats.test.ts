import test from "node:test";
import assert from "node:assert/strict";

import { dashboardStats } from "../src/dashboardStats.ts";
import type { BoardColumn, Card } from "../src/types.ts";

function column(id: string, name: string, type: string | null = null): BoardColumn {
  return { id, name, type };
}

function card(id: string, listId: string, active: Card["active"] = null): Card {
  return { id, title: id, list_id: listId, list_name: listId, active };
}

const EMPTY_PER_STAGE = {
  backlog: 0,
  todo: 0,
  queue: 0,
  planning: 0,
  needs: 0,
  doing: 0,
  done: 0,
};

test("an empty board reports zero everywhere", () => {
  const stats = dashboardStats([], []);

  assert.equal(stats.total, 0);
  assert.equal(stats.inProgress, 0);
  assert.equal(stats.needs, 0);
  assert.equal(stats.done, 0);
  assert.equal(stats.queued, 0);
  assert.equal(stats.activeRuns, 0);
  assert.deepEqual(stats.perStage, EMPTY_PER_STAGE);
});

test("cards are mapped to their column's stage, including closed columns", () => {
  const columns = [
    column("l-backlog", "Backlog"),
    column("l-todo", "To-Do"),
    column("l-queue", "Queue"),
    column("l-plan", "Planning"),
    column("l-needs", "Need Action"),
    column("l-doing", "Doing"),
    column("l-done", "Done"),
    column("l-closed", "Whatever", "closed"),
  ];

  const stats = dashboardStats(columns, [
    card("c1", "l-backlog"),
    card("c2", "l-todo"),
    card("c3", "l-queue"),
    card("c4", "l-plan"),
    card("c5", "l-needs"),
    card("c6", "l-doing"),
    card("c7", "l-done"),
    card("c8", "l-closed"),
  ]);

  assert.deepEqual(stats.perStage, {
    backlog: 1,
    todo: 1,
    queue: 1,
    planning: 1,
    needs: 1,
    doing: 1,
    done: 2,
  });
  assert.equal(stats.total, 8);
  assert.equal(stats.done, 2);
  assert.equal(stats.needs, 1);
});

test("unknown and missing list ids count as backlog", () => {
  const stats = dashboardStats(
    [column("l-doing", "Doing")],
    [card("c1", "deleted-list"), card("c2", ""), card("c3", "l-doing")],
  );

  assert.equal(stats.perStage.backlog, 2);
  assert.equal(stats.perStage.doing, 1);
  assert.equal(stats.total, 3);
});

test("inProgress is doing plus planning", () => {
  const stats = dashboardStats(
    [column("l-doing", "Doing"), column("l-plan", "Planning"), column("l-todo", "To-Do")],
    [card("c1", "l-doing"), card("c2", "l-doing"), card("c3", "l-plan"), card("c4", "l-todo")],
  );

  assert.equal(stats.perStage.doing, 2);
  assert.equal(stats.perStage.planning, 1);
  assert.equal(stats.inProgress, 3);
});

test("activeRuns counts run, plan and audit but excludes queued", () => {
  const columns = [column("l-doing", "Doing")];
  const stats = dashboardStats(columns, [
    card("c1", "l-doing", "run"),
    card("c2", "l-doing", "plan"),
    card("c3", "l-doing", "audit"),
    card("c4", "l-doing", "queued"),
    card("c5", "l-doing", null),
  ]);

  assert.equal(stats.activeRuns, 3);
  assert.equal(stats.queued, 1);
});

test("queued cards are counted separately from active runs", () => {
  const columns = [column("l-todo", "To-Do"), column("l-needs", "Need Action")];
  const stats = dashboardStats(columns, [
    card("c1", "l-todo", "queued"),
    card("c2", "l-needs", "queued"),
    card("c3", "l-needs", "run"),
  ]);

  assert.equal(stats.queued, 2);
  assert.equal(stats.activeRuns, 1);
  assert.equal(stats.perStage.todo, 1);
  assert.equal(stats.perStage.needs, 2);
});
