"""Pure, deterministic post-run routing decisions.

The runner collects the facts about a finished run (status line quality,
provider failures, pending questions/access, open checklist items) and calls
:func:`decide_target_column`. This module performs no board I/O and has no
mutable state, so the policy can be unit-tested in isolation.

Policy summary
--------------
* Provider error, timeout, forced stop, access request, parsed questions, an
  unreadable checklist, and a missing/malformed ``STATUS:`` line all require the
  user -> Need Action.
* A user interrupt is not a failure: ``cancel_reason == "steer"`` keeps the card
  where it is (the follow-up turn is already queued), any other cancel reason
  surfaces it in Need Action as "stopped by user".
* Any status other than a clean ``DONE`` -> Need Action. Any open checklist item
  (including ``Follow-ups``) -> Need Action. Open ``Follow-ups`` items are
  attached to the decision for messaging.
* Only a clean ``DONE`` with a readable, fully checked-off checklist goes to
  Pending.
* A clean ``DONE`` that still has unpushed commits (local-only merges, fixups)
  or uncommitted edits to tracked files keeps the card in Need Action: work the
  bridge cannot see on the remote must not look finished. Untracked artifacts
  (screenshots, generated output) are deliverables and never block.
* A pull request existing never changes the destination.
"""

from __future__ import annotations

from dataclasses import dataclass

from belphegor.agent_output import StatusQuality

# Logical destinations. ``COLUMN_NEED_ACTION`` matches the runtime's
# ``BUCKET_NEEDS_ACTION`` bucket. ``COLUMN_PENDING`` is the routing-only name
# for a clean finish; the runner maps it to ``runtime.BUCKET_PENDING``, which
# aliases the "need action" bucket so finished runs are reviewed there.
COLUMN_NEED_ACTION = "need action"
COLUMN_PENDING = "pending"
# Interrupt-with-message: the next turn is already queued, so the card keeps the
# column it is in (no move at all).
COLUMN_UNCHANGED = "unchanged"


@dataclass(frozen=True)
class RunSignals:
    """Facts about one finished run that influence routing.

    ``followup_items`` is the subset of open items that live under the reserved
    ``Follow-ups`` checklist. Callers that only know a flat list of open item
    names can leave it empty; routing still sends any open item to Need Action.
    """

    status: str = "NEEDS_INPUT"
    status_quality: StatusQuality = StatusQuality.MISSING
    raw_status: str = ""
    provider_error: bool = False
    timed_out: bool = False
    forced_stop: bool = False
    access_requested: bool = False
    questions_parsed: bool = False
    checklist_unreadable: bool = False
    open_checklist_items: tuple[str, ...] = ()
    followup_items: tuple[str, ...] = ()
    pr_present: bool = False
    # User interrupt: "" (not cancelled), "steer" (interrupt with a message) or
    # "stop" (plain stop). Never a failure signal.
    cancel_reason: str = ""
    # Commits on HEAD that are not on the branch's upstream/remote ref; ``None``
    # means unknown (no upstream, no ``origin/<branch>``, or a git failure).
    unpushed_commits: int | None = None
    # Tracked files modified but not committed; untracked artifacts (screenshots,
    # generated output) are deliverables and never dirty the gate.
    dirty_worktree: bool = False


@dataclass(frozen=True)
class RoutingDecision:
    """Destination plus a human-readable reason and any manual follow-ups."""

    column: str
    reason: str
    manual_followups: tuple[str, ...] = ()


def _quality(value: StatusQuality | str) -> StatusQuality:
    """Coerce a deserialized quality value, treating junk as malformed."""
    try:
        return StatusQuality(value)
    except ValueError:
        return StatusQuality.MALFORMED


def _clean_items(items: tuple[str, ...]) -> tuple[str, ...]:
    """Strip blanks and de-duplicate while preserving order."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in items:
        item = (raw or "").strip()
        if item and item not in seen:
            seen.add(item)
            cleaned.append(item)
    return tuple(cleaned)


def decide_target_column(signals: RunSignals) -> RoutingDecision:
    """Return the deterministic target column for ``signals``."""
    quality = _quality(signals.status_quality)
    status = (signals.status or "").strip().upper()
    raw_status = (signals.raw_status or "").strip().upper()
    if status == "BLOCKED":
        # Defensive: callers that skip parse_status still get the mapping.
        raw_status = raw_status or "BLOCKED"
        status = "NEEDS_INPUT"
    open_items = _clean_items(tuple(signals.open_checklist_items or ()))
    manual_followups = _clean_items(tuple(signals.followup_items or ()))

    def need_action(reason: str) -> RoutingDecision:
        return RoutingDecision(COLUMN_NEED_ACTION, reason, manual_followups)

    # A user interrupt outranks every other signal: it is deliberate, not a
    # failure, and either queues a follow-up turn (steer) or parks the card for
    # review (plain stop / any other reason).
    cancel = (signals.cancel_reason or "").strip().lower()
    if cancel == "steer":
        return RoutingDecision(
            COLUMN_UNCHANGED, "interrupted by user; follow-up turn queued"
        )
    if cancel:
        return need_action(f"stopped by user ({cancel})")

    # Hard failures first: these are always visible and never infer DONE.
    if signals.forced_stop:
        return need_action("forced stop interrupted the run")
    if signals.timed_out:
        return need_action("run timed out")
    if signals.provider_error:
        return need_action("provider error")
    if signals.checklist_unreadable:
        return need_action("checklist items could not be read")
    if quality is StatusQuality.MISSING:
        return need_action("missing STATUS line")
    if quality is StatusQuality.MALFORMED:
        return need_action("malformed STATUS line")

    # NEEDS_INPUT is honoured even when a PR exists (no override).
    if signals.access_requested:
        return need_action("access request pending")
    if signals.questions_parsed:
        return need_action("questions need answers")
    if status != "DONE":
        if raw_status in {"NEEDS_INPUT", "BLOCKED"}:
            return need_action(f"STATUS: {raw_status}")
        return need_action(f"STATUS: {status or 'unknown'} is not DONE")

    # A clean DONE still waits in Need Action while any checklist item is open.
    if open_items:
        return need_action(
            f"{len(open_items)} open checklist item(s) remaining"
        )

    # Bridge-side DONE gate: an agent that merged ``origin/main`` locally (or
    # left fixups uncommitted) and reported DONE has not actually delivered the
    # work. Only a truly clean, pushed finish goes to Pending.
    try:
        unpushed = int(signals.unpushed_commits or 0)
    except (TypeError, ValueError):
        unpushed = 0
    if unpushed > 0:
        return need_action(f"{unpushed} unpushed commit(s); push before finishing")
    if signals.dirty_worktree:
        return need_action(
            "uncommitted changes present; commit and push before finishing"
        )

    return RoutingDecision(COLUMN_PENDING, "clean DONE")
