//! Task dispatch and the agent run loop, including stop/interrupt/delete
//! service methods.
//!
#![allow(clippy::too_many_arguments)]

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde::Serialize;

use crate::agent_output::{
    self, ATTACHMENTS_DIR_NAME, FOLLOWUPS_LIST_NAME, SUBTASK_LIST_NAME, StatusQuality,
};
use crate::approvals_format::{self, AutoPrAccessGate};
use crate::audit;
use crate::config::Config;
use crate::git_gates;
use crate::intake;
use crate::lifecycle;
use crate::notifications;
use crate::pr_links::{self, PrRepoCtx, PrRepoEntry};
use crate::preview_support::{CommentRow, TaskRow};
use crate::prompt_build;
use crate::providers::{agy, claude, opencode};
use crate::questions;
use crate::repository::board_ops::{self, Board, Comment, Task};
use crate::repository::journal::{RunStart, clean_run_label};
use crate::routing::{self, StatusQuality as RoutingQuality};
use crate::runtime::{LiveSnapshot, Runtime, SteerItem};
use crate::task_model;
use crate::workspace_ops;

const RUN_TRIGGER_MAX: usize = 160;
const STEER_TEXT_LIMIT: usize = 20000;
const STOPPED_NOTE: &str = "⏹ Stopped by user before it started.";
const STOPPED_RUN_NOTE: &str =
    "⏹ _Stopped by user — the card stays in Need Action. Comment to continue._";
const SESSION_COLOR: &str = "9e9e9e";
const INTERIM_NUDGE: &str = "Your previous message was an interim update and was **not** posted: it ended without a final report. Finish any work still in flight, run the read-only reviewer on the combined diff and the verification receipt, wait for its verdict, then post the final report ending with exactly one `STATUS:` line. Do not send a progress note or a promise.";
const INTERIM_WARNING: &str = "⚠️ The agent ended its turn before a final report.";
const REPLY_CONTRACT_RECAP: &str = "Reply contract recap: end with `STATUS: DONE` or `STATUS: NEEDS_INPUT`; a `QUESTIONS:` block goes before the status line; keep `CHECKLIST:` item text byte-identical; `ACCESS_REQUEST: <items>` on its own line, reason on the next;";
const REPLY_CONTRACT_PLAN: &str = " in the plan turn, `BRANCH: <kebab-slug>` on its own line names the card's branch, and an optional `TITLE: <card-title>` on its own line proposes a new card title (applied only after plan approval).";
const PUBLISH_ONLY_PROMPT: &str = "## Publish-only turn\nAccess for publishing was just approved. The branch is already committed, clean, and covered by a valid verification receipt for this exact tree. Overrides the normal implementation workflow for this turn: do NOT implement changes, re-run tests or verification, or re-run the reviewer. Use the newly granted access to push the branch and open the pull request, then report the PR and end with `STATUS: DONE`. If pushing or opening the PR fails, report the error and end with `STATUS: NEEDS_INPUT`.";

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct InterruptResult {
    pub card_id: String,
    pub delivery: String,
    pub comment_id: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum InterruptError {
    InvalidCardId,
    AuditCannotInterrupt,
    NoLiveRun,
    InvalidText(String),
    /// A board write failed (for example posting the steering comment).
    Board(String),
}

impl InterruptError {
    pub fn status_code(&self) -> u16 {
        match self {
            InterruptError::InvalidCardId | InterruptError::InvalidText(_) => 400,
            InterruptError::Board(message) => {
                if message.starts_with("card ") && message.ends_with(" not found")
                    || message.starts_with("invalid ")
                {
                    400
                } else {
                    500
                }
            }
            InterruptError::AuditCannotInterrupt | InterruptError::NoLiveRun => 409,
        }
    }

    pub fn message(&self) -> String {
        match self {
            InterruptError::InvalidCardId => "invalid card_id".to_string(),
            InterruptError::AuditCannotInterrupt => "an audit cannot be interrupted".to_string(),
            InterruptError::NoLiveRun => "no live run for this card".to_string(),
            InterruptError::InvalidText(message) => message.clone(),
            InterruptError::Board(message) => message.clone(),
        }
    }
}

impl std::fmt::Display for InterruptError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message())
    }
}

impl std::error::Error for InterruptError {}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ResetSessionError {
    InvalidCardId,
    Conflict(String),
    NotFound(String),
    Other(String),
}

impl ResetSessionError {
    pub fn status_code(&self) -> u16 {
        match self {
            ResetSessionError::InvalidCardId => 400,
            ResetSessionError::Conflict(_) => 409,
            ResetSessionError::NotFound(_) => 404,
            ResetSessionError::Other(_) => 500,
        }
    }

    pub fn message(&self) -> String {
        match self {
            ResetSessionError::InvalidCardId => "invalid card_id".to_string(),
            ResetSessionError::Conflict(message)
            | ResetSessionError::NotFound(message)
            | ResetSessionError::Other(message) => message.clone(),
        }
    }
}

fn valid_card_id(card_id: &str) -> bool {
    !card_id.is_empty()
        && card_id.len() <= 128
        && card_id
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

fn env_or(env: &HashMap<String, String>, key: &str, default: &str) -> String {
    env.get(key)
        .map(|value| value.trim())
        .filter(|value| !value.is_empty())
        .unwrap_or(default)
        .to_string()
}

/// Wrapper around the shared runtime; the job manager dispatches to
/// [`Runner::handle`].
pub struct Runner {
    rt: Arc<Runtime>,
}

impl Runner {
    pub fn new(
        config: Config,
        env: HashMap<String, String>,
        active_jobs: Arc<Mutex<HashMap<String, String>>>,
    ) -> Arc<Self> {
        let rt = Runtime::new(config, env, active_jobs);
        let weak = Arc::downgrade(&rt);
        rt.jobs.configure(move |task_id| {
            if let Some(rt) = weak.upgrade() {
                handle_rt(&rt, task_id);
            }
        });
        Arc::new(Self { rt })
    }

    pub fn runtime(&self) -> &Arc<Runtime> {
        &self.rt
    }

    pub fn handle(&self, task_id: &str) {
        handle_rt(&self.rt, task_id);
    }

    pub fn enqueue(&self, card_id: &str) {
        self.rt.jobs.enqueue(card_id);
    }

    pub fn enqueue_once(&self, card_id: &str) {
        let active = self.rt.active_jobs.lock().unwrap();
        if active.contains_key(card_id) || self.rt.jobs.is_busy(card_id) {
            return;
        }
        drop(active);
        if self.rt.board.unfinished_blockers(card_id) {
            if let Ok(task) = self.rt.board.load_task(card_id) {
                lifecycle::park_blocked_in_queue(&self.rt, &task);
            }
            return;
        }
        self.rt.jobs.enqueue(card_id);
    }

    pub fn enqueue_now(&self, card_id: &str) {
        self.rt.jobs.enqueue_now(card_id);
    }

    /// Attach `audit-request` and enqueue without moving the card.
    pub fn request_audit(
        &self,
        card_id: &str,
    ) -> Result<audit::AuditRequest, audit::AuditRequestError> {
        audit::request_audit(&self.rt, card_id)
    }

    pub fn cancel_queued(&self, card_id: &str) -> bool {
        self.rt.jobs.cancel_queued(card_id)
    }

    pub fn is_busy(&self, card_id: &str) -> bool {
        self.rt.jobs.is_busy(card_id)
    }

    pub fn has_pending(&self, card_id: &str) -> bool {
        self.rt.jobs.has_pending(card_id)
    }

    pub fn has_claimed(&self, card_id: &str) -> bool {
        self.rt.jobs.has_claimed(card_id)
    }

    pub fn queued_ids(&self) -> HashSet<String> {
        self.rt.jobs.queued_ids()
    }

    pub fn active_kind(&self, card_id: &str) -> Option<String> {
        self.rt.active_kind(card_id)
    }

    pub fn active_kinds(&self) -> std::collections::BTreeMap<String, String> {
        self.rt.active_kinds()
    }

    pub fn journal(&self) -> &crate::repository::journal::Journal {
        &self.rt.journal
    }

    pub fn liveness(&self) -> &crate::liveness::Liveness {
        &self.rt.liveness
    }

    pub fn jobs(&self) -> &Arc<crate::jobs::JobManager> {
        &self.rt.jobs
    }

    pub fn procs(&self) -> &Arc<crate::process::ProcRegistry> {
        &self.rt.procs
    }

    pub fn live(&self) -> &Arc<crate::live_transcript::LiveTranscriptStore> {
        &self.rt.live
    }

    pub fn board(&self) -> &Board {
        &self.rt.board
    }

    pub fn shutdown(&self) {
        self.rt.shutdown();
    }

    pub fn finish_orphan_runs(&self) -> usize {
        let active: HashSet<String> = self
            .rt
            .active_jobs
            .lock()
            .unwrap()
            .keys()
            .cloned()
            .collect();
        self.rt.journal.finish_orphan_runs(
            &active,
            "interrupted",
            Some("Bridge restarted before this run finished."),
        )
    }

    /// Busy pre-check for deleting a card.
    pub fn delete_busy_reason(&self, card_id: &str) -> Option<String> {
        if let Some(kind) = self.rt.active_kind(card_id) {
            if kind == "audit" {
                return Some("an audit is running; wait for it to finish".to_string());
            }
            return Some("stop the running turn before deleting this card".to_string());
        }
        if self.rt.jobs.has_claimed(card_id) || self.rt.has_procs(card_id) {
            return Some("stop the running turn before deleting this card".to_string());
        }
        None
    }

    /// Drain queued work and steering/cancel state before deleting a card.
    pub fn before_delete_drain(&self, card_id: &str) {
        self.rt.jobs.cancel_queued(card_id);
        self.rt.take_steer(card_id, None);
        self.rt.clear_cancel(card_id);
    }

    /// Interrupt a live turn; with `text`, post a comment and queue steering
    /// for the follow-up turn. Without `text`, stop the card.
    pub fn interrupt(
        &self,
        card_id: &str,
        text: Option<&str>,
    ) -> Result<InterruptResult, InterruptError> {
        let cid = card_id.trim();
        if !valid_card_id(cid) {
            return Err(InterruptError::InvalidCardId);
        }
        let kind = self.rt.active_kind(cid);
        if kind.as_deref() == Some("audit") && text.is_none() {
            return Err(InterruptError::AuditCannotInterrupt);
        }
        let Some(text) = text else {
            return self.stop_card(cid);
        };
        let body = text.trim();
        if body.is_empty() {
            return Err(InterruptError::InvalidText(
                "text cannot be empty".to_string(),
            ));
        }
        if body.chars().count() > STEER_TEXT_LIMIT {
            return Err(InterruptError::InvalidText("text is too long".to_string()));
        }

        let in_audit = kind.as_deref() == Some("audit");
        let journal_live = kind.is_some() && !in_audit;
        let claimed = self.rt.jobs.has_claimed(cid) && !in_audit;
        let active = self.rt.active_jobs.lock().unwrap().contains_key(cid) && !in_audit;
        let has_procs = self.rt.has_procs(cid) && !in_audit;
        let was_live = journal_live || claimed || active || has_procs;

        if let Err(err) = self.rt.board.post_user_comment(cid, body) {
            return Err(InterruptError::Board(err));
        }
        let comment_id = self.rt.board.newest_human_comment_id(cid, body);
        self.rt
            .queue_steer(cid, comment_id.as_deref().unwrap_or(""), body);

        let mut signalled = 0usize;
        if was_live {
            self.rt.cancel_card(cid, "steer");
            signalled = self.rt.kill_card_procs(cid);
        }
        let interrupted = !in_audit && (signalled > 0 || claimed || active);
        if was_live && !interrupted {
            self.rt.clear_cancel(cid);
        }
        self.rt.jobs.enqueue_once_now(cid);
        Ok(InterruptResult {
            card_id: cid.to_string(),
            delivery: if interrupted { "interrupted" } else { "queued" }.to_string(),
            comment_id,
        })
    }

    /// Clear the stored session so the next turn starts fresh; refuses while a
    /// turn/audit is live or claimed.
    pub fn reset_session(&self, card_id: &str) -> Result<String, ResetSessionError> {
        let cid = crate::repository::db::trim_whitespace(card_id);
        if !valid_card_id(cid) {
            return Err(ResetSessionError::InvalidCardId);
        }
        let busy_message = |kind: Option<String>| -> Option<ResetSessionError> {
            if kind.as_deref() == Some("audit") {
                return Some(ResetSessionError::Conflict(
                    "an audit is running; wait for it to finish".to_string(),
                ));
            }
            if kind.is_some() || self.rt.jobs.has_claimed(cid) || self.rt.has_procs(cid) {
                return Some(ResetSessionError::Conflict(
                    "stop the running turn before resetting the session".to_string(),
                ));
            }
            None
        };
        if let Some(err) = busy_message(self.rt.active_kind(cid)) {
            return Err(err);
        }
        let task = match self.rt.board.load_task(cid) {
            Ok(task) => task,
            Err(err) => {
                if err.to_lowercase().contains("not found") {
                    return Err(ResetSessionError::NotFound(format!("card {cid} not found")));
                }
                return Err(ResetSessionError::Other(err));
            }
        };
        let Some(session_id) = task.session_id.clone() else {
            return Ok(cid.to_string());
        };
        self.rt.jobs.cancel_queued(cid);
        if let Some(err) = busy_message(self.rt.active_kind(cid)) {
            return Err(err);
        }
        self.rt.take_steer(cid, None);
        self.rt.clear_cancel(cid);
        let provider = self.rt.live_agent();
        crate::session_rotation::record_handoff(
            &self.rt.config.state_root,
            cid,
            Some(&provider),
            Some(&session_id),
            None,
        );
        if let Err(err) = self.rt.board.clear_session_label(cid, Some(&provider)) {
            return Err(ResetSessionError::Other(err));
        }
        Ok(cid.to_string())
    }

    fn stop_card(&self, cid: &str) -> Result<InterruptResult, InterruptError> {
        let active = self.rt.active_jobs.lock().unwrap().contains_key(cid);
        if active && self.rt.has_procs(cid) {
            self.rt.cancel_card(cid, "stop");
            self.rt.kill_card_procs(cid);
            self.rt.jobs.cancel_queued(cid);
            self.rt.take_steer(cid, None);
            self.rt.liveness.reset_cache();
            return Ok(InterruptResult {
                card_id: cid.to_string(),
                delivery: "stopped".to_string(),
                comment_id: None,
            });
        }
        if !self.rt.jobs.has_pending(cid) && !self.rt.jobs.has_claimed(cid) {
            return Err(InterruptError::NoLiveRun);
        }
        self.rt.jobs.cancel_queued(cid);
        if self.rt.jobs.has_claimed(cid) {
            self.rt.cancel_card(cid, "stop");
        }
        self.rt.take_steer(cid, None);
        if let Err(err) = self.rt.board.post_comment(cid, STOPPED_NOTE) {
            tracing::warn!(card = cid, %err, "could not post stop note");
        }
        self.rt.board.move_to_needs_action(cid);
        self.rt.liveness.reset_cache();
        Ok(InterruptResult {
            card_id: cid.to_string(),
            delivery: "stopped".to_string(),
            comment_id: None,
        })
    }
}

fn task_row(task: &Task) -> TaskRow {
    TaskRow {
        id: task.id.clone(),
        title: task.title.clone(),
        description: task.description.clone(),
        board_name: task.board_name.clone(),
        labels: task
            .labels
            .iter()
            .map(|label| label.title.clone())
            .collect(),
    }
}

fn comment_row(comment: &Comment) -> CommentRow {
    CommentRow {
        body_text: comment.body_text.clone(),
        is_bot: comment.is_bot,
    }
}

fn label_titles(task: &Task) -> Vec<String> {
    task.labels.iter().map(|l| l.title.clone()).collect()
}

fn has_trigger(task: &Task, trigger: &str) -> bool {
    task.labels.iter().any(|label| label.title == trigger)
}

fn is_parked_backlog(rt: &Runtime, task: &Task) -> bool {
    let bucket = env_or(&rt.env, "BELPHEGOR_BACKLOG_BUCKET", "backlog").to_lowercase();
    if bucket.is_empty() {
        return false;
    }
    rt.board
        .current_bucket(task)
        .ok()
        .flatten()
        .is_some_and(|current| current == bucket)
}

fn matches_word_prefix(lower: &str, phrase: &str) -> bool {
    let Some(rest) = lower.strip_prefix(phrase) else {
        return false;
    };
    match rest.chars().next() {
        None => true,
        Some(ch) => !(ch.is_alphanumeric() || ch == '_'),
    }
}

fn can_approve_plan<F>(
    new_session: bool,
    plan_only: bool,
    intent_pending: &[String],
    has_prior_session_fallback: F,
) -> bool
where
    F: FnOnce() -> bool,
{
    plan_only
        && plan_approval_pending(intent_pending)
        && (!new_session || has_prior_session_fallback())
}

fn plan_approval_pending(pending: &[String]) -> bool {
    let notes: Vec<String> = pending
        .iter()
        .map(|p| p.trim())
        .filter(|p| !p.is_empty() && !p.starts_with(task_model::BRIDGE_NOTE_PREFIX))
        .map(str::to_string)
        .collect();
    let Some(last) = notes.last() else {
        return false;
    };
    let lower = last.trim_start().to_lowercase();
    for phrase in [
        "do it",
        "do all",
        "do everything",
        "proceed",
        "go ahead",
        "implement",
        "start implementing",
        "approve to implement",
        "approved to implement",
    ] {
        if matches_word_prefix(&lower, phrase) {
            return true;
        }
    }
    if let Some(rest) = lower.strip_prefix("lgtm") {
        let after_ok = match rest.chars().next() {
            None => true,
            Some(ch) => !(ch.is_alphanumeric() || ch == '_'),
        };
        if after_ok {
            let line = rest.split('\n').next().unwrap_or("");
            if line.contains("implement") {
                return true;
            }
        }
    }
    false
}

fn access_command(text: &str) -> bool {
    let lower = text.trim().to_lowercase();
    for keyword in ["approve", "deny"] {
        if let Some(rest) = lower.strip_prefix(keyword) {
            match rest.chars().next() {
                None => return true,
                Some(ch) => {
                    if !(ch.is_alphanumeric() || ch == '_') {
                        return true;
                    }
                }
            }
        }
    }
    false
}

fn pending_without_bridge(pending: &[String]) -> Vec<String> {
    pending
        .iter()
        .map(|p| p.trim())
        .filter(|p| !p.is_empty() && !p.starts_with(task_model::BRIDGE_NOTE_PREFIX))
        .map(str::to_string)
        .collect()
}

fn access_only_pending(pending: &[String]) -> bool {
    let notes = pending_without_bridge(pending);
    !notes.is_empty() && notes.iter().all(|note| access_command(note))
}

fn latest_trigger(pending: &[String]) -> Option<String> {
    let notes = pending_without_bridge(pending);
    let last = notes.last()?;
    let clipped = clean_run_label(last, RUN_TRIGGER_MAX);
    (!clipped.is_empty()).then_some(clipped)
}

fn normalize_steer(items: Vec<SteerItem>) -> Vec<SteerItem> {
    items
        .into_iter()
        .filter_map(|item| {
            let text = item.text.trim().to_string();
            if text.is_empty() {
                None
            } else {
                Some(SteerItem {
                    comment_id: item.comment_id,
                    text,
                })
            }
        })
        .collect()
}

fn drop_steered_pending(pending: &mut Vec<String>, steer_items: &[SteerItem]) {
    for item in steer_items {
        if !item.comment_id.is_empty() {
            continue;
        }
        let text = item.text.trim();
        if text.is_empty() {
            continue;
        }
        if let Some(index) = pending.iter().rposition(|existing| existing.trim() == text) {
            pending.remove(index);
        }
    }
}

fn map_quality(quality: StatusQuality) -> RoutingQuality {
    match quality {
        StatusQuality::Ok => RoutingQuality::Ok,
        StatusQuality::Missing => RoutingQuality::Missing,
        StatusQuality::Malformed => RoutingQuality::Malformed,
    }
}

fn slug_title(title: &str) -> String {
    let mut out = String::new();
    let mut last_dash = false;
    for ch in title.to_lowercase().chars() {
        if ch.is_ascii_lowercase() || ch.is_ascii_digit() {
            out.push(ch);
            last_dash = false;
        } else if !last_dash && !out.is_empty() {
            out.push('-');
            last_dash = true;
        }
    }
    let trimmed = out.trim_matches('-');
    let clipped: String = trimmed.chars().take(40).collect();
    let clipped = clipped.trim_matches('-').to_string();
    if clipped.is_empty() {
        "task".to_string()
    } else {
        clipped
    }
}

fn live_branch(cwd: &Path, repo_ctx: &crate::preview_support::RepoCtx) -> String {
    let output = std::process::Command::new("git")
        .args(["rev-parse", "--abbrev-ref", "HEAD"])
        .current_dir(cwd)
        .output();
    if let Ok(output) = output
        && output.status.success()
    {
        let branch = String::from_utf8_lossy(&output.stdout).trim().to_string();
        if !branch.is_empty() {
            return branch;
        }
    }
    repo_ctx.branch.clone()
}

/// Record a handoff and clear the card session once context exceeds budget.
/// Runs only after a turn returns with a session id; never mid-turn.
fn maybe_rotate_session(
    rt: &Runtime,
    task_id: &str,
    sid: &str,
    journal_run_id: Option<&str>,
    snapshot: &LiveSnapshot,
) {
    if sid.is_empty() {
        return;
    }
    let threshold = rt.config.context_rotate_tokens;
    if threshold <= 0 {
        return;
    }
    let log_dir = rt.config.logs_dir();
    let context = if snapshot.agent.trim().eq_ignore_ascii_case("claude") {
        claude::from_env(&snapshot.env).last_context_tokens(sid, Some(&log_dir), Some(task_id))
    } else if snapshot.agent.trim().eq_ignore_ascii_case("agy") {
        agy::from_env(&snapshot.env).last_context_tokens(sid, Some(&log_dir))
    } else {
        opencode::from_env(&snapshot.env).last_context_tokens(sid, Some(&log_dir))
    };
    let Some(ctx) = context else {
        return;
    };
    if ctx < threshold {
        return;
    }
    let provider = snapshot.agent.clone();
    crate::session_rotation::record_handoff(
        &rt.config.state_root,
        task_id,
        Some(&provider),
        Some(sid),
        Some(ctx),
    );
    if let Err(err) = rt.board.clear_session_label(task_id, Some(&provider)) {
        tracing::warn!(task = task_id, %err, "clearing the session label failed");
    }
    if let Some(run_id) = journal_run_id
        && !rt.journal.append(
            run_id,
            "session.rotated",
            serde_json::json!({
                "old_session_id": sid,
                "context_tokens": ctx,
                "provider": provider,
            }),
        )
    {
        tracing::warn!(
            task = task_id,
            "appending the rotation to the run journal failed"
        );
    }
}

fn handle_rt(rt: &Runtime, task_id: &str) {
    let lock = lifecycle::card_workspace_lock(task_id);
    let _guard = lock.lock().unwrap_or_else(|err| err.into_inner());
    handle_rt_locked(rt, task_id);
}

fn handle_rt_locked(rt: &Runtime, task_id: &str) {
    let snapshot = rt.live_snapshot();
    let run_config = snapshot.config(&rt.config);
    let mut task = match rt.board.load_task(task_id) {
        Ok(task) => task,
        Err(err) => {
            tracing::warn!(task = task_id, %err, "load_task failed");
            return;
        }
    };
    if !has_trigger(&task, &rt.config.trigger_label) {
        return;
    }
    if is_parked_backlog(rt, &task) {
        tracing::debug!(task = task_id, "parked in backlog; ignoring");
        return;
    }

    let mut labels = label_titles(&task);
    let session_id = task_model::session_of(&labels, &snapshot.agent).map(str::to_string);
    let comments = match rt.board.get_comments(task_id) {
        Ok(comments) => comments,
        Err(err) => {
            tracing::warn!(task = task_id, %err, "get_comments failed");
            return;
        }
    };
    let seen_comment_ids: HashSet<String> = comments.iter().map(|c| c.id.clone()).collect();

    let steer_items = normalize_steer(rt.peek_steer(task_id));
    let steer_texts: Vec<String> = steer_items.iter().map(|item| item.text.clone()).collect();
    let steer_comment_ids: HashSet<String> = steer_items
        .iter()
        .filter(|item| !item.comment_id.is_empty())
        .map(|item| item.comment_id.clone())
        .collect();
    let filtered_comments: Vec<Comment> = if steer_comment_ids.is_empty() {
        comments.clone()
    } else {
        comments
            .iter()
            .filter(|c| !steer_comment_ids.contains(&c.id))
            .cloned()
            .collect()
    };
    let rows: Vec<CommentRow> = filtered_comments.iter().map(comment_row).collect();
    let mut pending = task_model::pending_user_comments(&rows);
    if !steer_items.is_empty() {
        drop_steered_pending(&mut pending, &steer_items);
    }

    if !pending.is_empty() && pending.iter().all(|p| agent_output::is_done_command(p)) {
        if rt.board.move_to(&task, "done").unwrap_or(false) {
            let _ = rt.board.post_comment(task_id, "✅ _Moved to Done._");
            tracing::info!(task = task_id, "moved to Done by user comment command");
            lifecycle::enqueue_unblocked_dependents(rt, task_id);
        } else {
            let _ = rt
                .board
                .post_comment(task_id, "⚠️ _Could not find a `Done` list on this board._");
        }
        return;
    }

    if lifecycle::blocked(rt, task_id) {
        lifecycle::park_blocked_in_queue(rt, &task);
        tracing::info!(task = task_id, "blocked card parked before run");
        return;
    }

    let known = approvals_format::available_access_kinds_for(&rt.config.config_file);
    let decisions = approvals_format::apply_access_decisions(&rows, &pending, &known);
    let mut labels_changed = false;
    for item in &decisions.granted {
        let label = format!("{}{item}", task_model::ACCESS_PREFIX);
        if let Err(err) = rt
            .board
            .add_label(task_id, &label, approvals_format::ACCESS_COLOR)
        {
            tracing::warn!(task = task_id, %err, label = %label, "adding access label failed");
        } else {
            labels_changed = true;
        }
    }
    for note in &decisions.notes {
        pending.push(format!("{} {}", task_model::BRIDGE_NOTE_PREFIX, note));
    }
    if (labels_changed || !decisions.notes.is_empty())
        && let Ok(fresh) = rt.board.load_task(task_id)
    {
        task = fresh;
        labels = label_titles(&task);
    }

    // An audit request needs an existing agent session to inspect. Without one
    // the card would fall into the `new_session` branch below and start a
    // fresh, quota-consuming run, so drop the trigger and tell the user instead.
    if session_id.is_none() && task_model::wants_audit(&labels) {
        let _ = rt.board.post_comment(
            task_id,
            "⚠️ _Nothing to audit yet — this card has no agent session._",
        );
        let _ = rt
            .board
            .remove_labels(&task, |title| title == audit::AUDIT_REQUEST_LABEL);
        notifications::notify(
            &rt.env,
            &task,
            "⚠️ Nothing to audit yet",
            "This card has no agent session, so there is no run to audit.",
        );
        tracing::info!(
            task = task_id,
            "audit requested without an agent session; skipped"
        );
        return;
    }

    let new_session = session_id.is_none();
    if new_session && task.done {
        return;
    }

    if new_session {
        if intake::needs_intake_for_agent(rt, &task, &snapshot.agent) {
            if intake::should_post_intake_prompt_for_agent(rt, &task, &comments, &snapshot.agent) {
                let _ = rt.board.post_comment(
                    task_id,
                    &intake::intake_comment_text_for_agent(rt, &task, &snapshot.agent),
                );
                let _ = rt.board.move_to(&task, "need action");
                notifications::notify(
                    &rt.env,
                    &task,
                    "⚙️ Configure new card",
                    "Click Configure & Start when ready; the board decides the workspace.",
                );
            }
            return;
        }
        if let Ok(fresh) = rt.board.load_task(task_id) {
            task = fresh;
        }
    }

    let mut plan_only = !rt.journal.has_approved_plan(task_id);
    let mut plan_approved = false;
    let mut intent_pending = pending.clone();
    intent_pending.extend(steer_texts.iter().cloned());
    if can_approve_plan(new_session, plan_only, &intent_pending, || {
        crate::session_rotation::load_handoff(&rt.config.state_root, task_id).is_some()
            || !rt.journal.list_runs(task_id).is_empty()
    }) {
        plan_only = false;
        plan_approved = true;
        pending.push(
            "[bridge] The user approved the plan/spec. Exit plan-only mode and proceed with full implementation."
                .to_string(),
        );
        tracing::info!(task = task_id, "run unlocked by plan approval");
    }
    let publish_access_approved = access_only_pending(&intent_pending)
        && approvals_format::pr_access_tool(&rt.config.config_file)
            .is_some_and(|kind| decisions.granted.iter().any(|item| item == &kind));

    let row = task_row(&task);
    let steer_opt: Option<Vec<String>> = if steer_texts.is_empty() {
        None
    } else {
        Some(steer_texts.clone())
    };
    let approved_plan = if new_session && (plan_approved || !plan_only) {
        crate::repository::report_store::load_latest_plan_report(
            &rt.config.state_root.join("reports"),
            task_id,
        )
    } else {
        None
    };
    let (mut prompt, resume) = if new_session {
        match prompt_build::build_task_prompt(
            &run_config,
            &row,
            &pending,
            false,
            steer_opt.as_deref(),
            approved_plan.as_deref(),
            plan_approved,
        ) {
            Ok(prompt) => (prompt, false),
            Err(err) => {
                tracing::warn!(task = task_id, %err, "prompt build failed");
                return;
            }
        }
    } else if !pending.is_empty() || !steer_texts.is_empty() {
        match prompt_build::build_task_prompt(
            &run_config,
            &row,
            &pending,
            true,
            steer_opt.as_deref(),
            None,
            plan_approved,
        ) {
            Ok(prompt) => (prompt, true),
            Err(err) => {
                tracing::warn!(task = task_id, %err, "prompt build failed");
                return;
            }
        }
    } else if task_model::wants_audit(&labels) {
        if lifecycle::blocked(rt, task_id) {
            lifecycle::park_blocked_in_queue(rt, &task);
            return;
        }
        audit::maybe_audit(rt, &task, session_id.as_deref().unwrap_or(""));
        return;
    } else {
        return;
    };

    let granted = task_model::granted_access(&labels);
    let queue_bucket = lifecycle::queue_bucket(rt);
    let on_queued = || {
        if !queue_bucket.is_empty() {
            let _ = rt.board.move_to(&task, &queue_bucket);
        }
    };
    let placeholder = match rt.jobs.acquire_slot(
        &rt.board,
        task_id,
        board_ops::PH_WORKING,
        if plan_only { "plan" } else { "run" },
        Some(&on_queued),
    ) {
        Ok(comment) => comment,
        Err(crate::jobs::AcquireError::ShuttingDown) => {
            tracing::info!(task = task_id, "not started, bridge is shutting down");
            return;
        }
        Err(crate::jobs::AcquireError::Board(err)) => {
            tracing::warn!(task = task_id, %err, "acquiring slot failed");
            return;
        }
    };
    let placeholder_id = placeholder.id.clone();
    let abort_blocked = |rt: &Runtime| {
        rt.jobs.release_slot();
        rt.jobs.finish_job(task_id);
        let _ = lifecycle::delete_comment(&rt.board, task_id, &placeholder_id);
        if let Ok(fresh) = rt.board.load_task(task_id) {
            lifecycle::park_blocked_in_queue(rt, &fresh);
        }
    };
    if lifecycle::blocked(rt, task_id) {
        abort_blocked(rt);
        tracing::info!(task = task_id, "blocked card parked after slot wait");
        return;
    }

    // Absorb human comments posted between the initial read and placeholder.
    let fresh_steer = normalize_steer(rt.peek_steer(task_id));
    let fresh_steer_ids: HashSet<String> = fresh_steer
        .iter()
        .filter(|item| !item.comment_id.is_empty())
        .map(|item| item.comment_id.clone())
        .collect();
    let fresh_steer_texts: HashSet<String> = fresh_steer
        .iter()
        .map(|item| item.text.trim().to_string())
        .collect();
    if let Ok(fresh_comments) = rt.board.get_comments(task_id) {
        let mut missed: Vec<String> = Vec::new();
        for comment in &fresh_comments {
            if comment.id == placeholder_id {
                break;
            }
            if seen_comment_ids.contains(&comment.id)
                || comment.is_bot
                || comment.body_text.is_empty()
                || fresh_steer_ids.contains(&comment.id)
                || fresh_steer_texts.contains(comment.body_text.trim())
            {
                continue;
            }
            missed.push(comment.body_text.clone());
        }
        if !missed.is_empty() {
            prompt.push_str("\n\n");
            prompt.push_str(&missed.join("\n\n"));
            tracing::info!(
                task = task_id,
                count = missed.len(),
                "absorbed pre-placeholder comments"
            );
        }
    }

    let (run_kind, run_label) = task_model::describe_run_intent(
        &task.title,
        &intent_pending,
        new_session,
        plan_only,
        plan_approved,
        resume,
        access_only_pending(&intent_pending),
        64,
    );
    let run_trigger = latest_trigger(&intent_pending);

    let params = TurnParams {
        task,
        task_id: task_id.to_string(),
        snapshot,
        session_id,
        new_session,
        prompt,
        resume,
        granted,
        placeholder_id: placeholder_id.clone(),
        plan_only,
        plan_approved,
        publish_access_approved,
        run_kind: Some(run_kind),
        run_label: Some(run_label),
        run_trigger,
        consume_steer: if steer_items.is_empty() {
            None
        } else {
            Some(steer_items)
        },
    };
    if lifecycle::blocked(rt, task_id) {
        abort_blocked(rt);
        tracing::info!(task = task_id, "blocked card parked before provider start");
        return;
    }
    let _ = run_task(rt, &params);
    rt.jobs.finish_job(task_id);
}

struct TurnParams {
    task: Task,
    task_id: String,
    snapshot: LiveSnapshot,
    session_id: Option<String>,
    new_session: bool,
    prompt: String,
    resume: bool,
    granted: Vec<String>,
    placeholder_id: String,
    plan_only: bool,
    plan_approved: bool,
    publish_access_approved: bool,
    run_kind: Option<String>,
    run_label: Option<String>,
    run_trigger: Option<String>,
    consume_steer: Option<Vec<SteerItem>>,
}

struct TurnState {
    status: String,
    reply: String,
    cwd: Option<PathBuf>,
    repo_ctx: Option<crate::preview_support::RepoCtx>,
    git_footer: Option<String>,
    attached_session_id: Option<String>,
    journal_run_id: Option<String>,
    result: Option<ProviderResult>,
    status_quality: StatusQuality,
    raw_status: String,
    provider_error: bool,
    timed_out: bool,
    access_requested: bool,
    checklist_unreadable: bool,
    cancel_reason: String,
    branch_notice: String,
    proposed_title: Option<String>,
    effective_title: Option<String>,
    title_notice: String,
    dirty_worktree: bool,
    plan_heads_changed: bool,
    plan_head_before: std::collections::HashMap<String, String>,
    live_branches: Vec<String>,
    guard_notices: Vec<String>,
    requested: Vec<String>,
    access_footer: String,
    access_reason: String,
    access_errors: Vec<String>,
    cred_errors: Vec<String>,
    run_env: HashMap<String, String>,
    run_started_at: f64,
}

impl Default for TurnState {
    fn default() -> Self {
        Self {
            status: String::new(),
            reply: String::new(),
            cwd: None,
            repo_ctx: None,
            git_footer: None,
            attached_session_id: None,
            journal_run_id: None,
            result: None,
            status_quality: StatusQuality::Missing,
            raw_status: String::new(),
            provider_error: false,
            timed_out: false,
            access_requested: false,
            checklist_unreadable: false,
            cancel_reason: String::new(),
            branch_notice: String::new(),
            proposed_title: None,
            effective_title: None,
            title_notice: String::new(),
            dirty_worktree: false,
            plan_heads_changed: false,
            plan_head_before: std::collections::HashMap::new(),
            live_branches: Vec::new(),
            guard_notices: Vec::new(),
            requested: Vec::new(),
            access_footer: String::new(),
            access_reason: String::new(),
            access_errors: Vec::new(),
            cred_errors: Vec::new(),
            run_env: HashMap::new(),
            run_started_at: 0.0,
        }
    }
}

#[derive(Debug, Clone)]
struct ProviderResult {
    text: String,
    session_id: Option<String>,
    is_error: bool,
    model: Option<String>,
    timed_out: bool,
}

fn journal_start(rt: &Runtime, state: &mut TurnState, params: &TurnParams, sid: Option<&str>) {
    if state.journal_run_id.is_some() {
        return;
    }
    let spec = RunStart {
        task_id: &params.task_id,
        agent: &params.snapshot.agent,
        session_id: Some(sid.unwrap_or(&params.task_id)),
        model: None,
        cwd: state.cwd.as_ref().and_then(|p| p.to_str()),
        label: params.run_label.as_deref(),
        kind: params.run_kind.as_deref(),
        trigger: params.run_trigger.as_deref(),
        comment_id: Some(&params.placeholder_id),
    };
    let run_id = rt.journal.start_run(&spec);
    if !run_id.is_empty() {
        state.journal_run_id = Some(run_id);
    }
}

fn handle_cancel(rt: &Runtime, params: &TurnParams, state: &mut TurnState) -> bool {
    let Some(reason) = rt.cancel_reason(&params.task_id) else {
        return false;
    };
    let reason = reason.trim().to_lowercase();
    let reason = if reason.is_empty() {
        "stop".to_string()
    } else {
        reason
    };
    state.cancel_reason = reason.clone();
    state.status = "NEEDS_INPUT".to_string();
    state.reply = "⏹ Interrupted by user.".to_string()
        + if reason == "steer" {
            " Continuing with your message."
        } else {
            ""
        };
    let decision = routing::decide_target_column(&routing::RunSignals {
        status: state.status.clone(),
        status_quality: map_quality(state.status_quality),
        raw_status: state.raw_status.clone(),
        cancel_reason: reason.clone(),
        ..routing::RunSignals::default()
    });
    if reason == "stop" {
        rt.take_steer(&params.task_id, None);
        rt.jobs.cancel_queued(&params.task_id);
    }
    if state.journal_run_id.is_none() {
        let sid = state
            .attached_session_id
            .clone()
            .or_else(|| params.session_id.clone())
            .unwrap_or_else(|| params.task_id.clone());
        journal_start(rt, state, params, Some(&sid));
    }
    if let Some(run_id) = state.journal_run_id.clone() {
        rt.journal.append(
            &run_id,
            "run.interrupt",
            serde_json::json!({ "reason": reason }),
        );
    }
    let _ = rt
        .board
        .publish(&params.task_id, &params.placeholder_id, &state.reply);
    if decision.column == routing::COLUMN_NEED_ACTION {
        let _ = rt.board.move_to(&params.task, "need action");
        let _ = rt.board.post_comment(&params.task_id, STOPPED_RUN_NOTE);
        notifications::notify(
            &rt.env,
            &params.task,
            &format!("⏹ {} run stopped by user", params.snapshot.agent),
            &state.reply,
        );
    }
    tracing::info!(
        task = params.task_id,
        reason = reason,
        "run interrupted by user"
    );
    true
}

fn cleanup_one_run_access(rt: &Runtime, task_id: &str) {
    let one_run: HashSet<String> = crate::tools::declared_tool_specs(&rt.config.config_file)
        .into_iter()
        .filter(|tool| tool.one_run)
        .map(|tool| tool.kind)
        .collect();
    if one_run.is_empty() {
        return;
    }
    let task = match rt.board.load_task(task_id) {
        Ok(task) => task,
        Err(err) => {
            tracing::warn!(task = task_id, %err, "one-run access cleanup: load_task failed");
            return;
        }
    };
    if let Err(err) = rt.board.remove_labels(&task, |title| {
        title
            .strip_prefix(task_model::ACCESS_PREFIX)
            .and_then(|rest| rest.split(':').next())
            .is_some_and(|kind| one_run.contains(kind))
    }) {
        tracing::warn!(task = task_id, %err, "one-run access cleanup failed");
    }
}

struct TempRunDir {
    path: PathBuf,
}

impl TempRunDir {
    fn create() -> Option<Self> {
        use std::sync::atomic::{AtomicU64, Ordering};
        static COUNTER: AtomicU64 = AtomicU64::new(0);
        for _ in 0..100 {
            let seq = COUNTER.fetch_add(1, Ordering::Relaxed);
            let path =
                std::env::temp_dir().join(format!("belphegor-run-{}-{seq}", std::process::id()));
            if std::fs::create_dir(&path).is_ok() {
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o700));
                }
                return Some(Self { path });
            }
        }
        None
    }
}

impl Drop for TempRunDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

fn ensure_git_exclude(cwd: &Path, pattern: &str) {
    let output = std::process::Command::new("git")
        .args(["rev-parse", "--git-common-dir"])
        .current_dir(cwd)
        .output();
    let Ok(output) = output else {
        return;
    };
    if !output.status.success() {
        return;
    }
    let common = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if common.is_empty() {
        return;
    }
    let common_path = PathBuf::from(&common);
    let git_dir = if common_path.is_absolute() {
        common_path
    } else {
        cwd.join(common_path)
    };
    let exclude = git_dir.join("info").join("exclude");
    if let Some(parent) = exclude.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let existing = std::fs::read_to_string(&exclude).unwrap_or_default();
    if existing.lines().any(|line| line.trim() == pattern) {
        return;
    }
    let needs_newline = !existing.is_empty() && !existing.ends_with('\n');
    let mut append = String::new();
    if needs_newline {
        append.push('\n');
    }
    append.push_str(pattern);
    append.push('\n');
    use std::io::Write;
    if let Ok(mut file) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&exclude)
    {
        let _ = file.write_all(append.as_bytes());
    }
}

fn pr_repo_ctx(cwd: &Path, ctx: &crate::preview_support::RepoCtx) -> PrRepoCtx {
    let mut repos = Vec::new();
    if ctx.multi_repo {
        for repo in &ctx.repos {
            repos.push(PrRepoEntry {
                worktree: Some(cwd.join(&repo.name)),
                repo_path: None,
                branch: Some(repo.branch.clone()),
            });
        }
    }
    PrRepoCtx {
        branch: Some(ctx.branch.clone()),
        repo_path: None,
        repos,
    }
}

fn is_merge_followup(text: &str) -> bool {
    let lower = text.to_lowercase();
    let has_word = |needle: &str| {
        let bytes = lower.as_bytes();
        let mut from = 0usize;
        while let Some(offset) = lower[from..].find(needle) {
            let start = from + offset;
            let end = start + needle.len();
            let before = start == 0
                || !(bytes[start - 1].is_ascii_alphanumeric() || bytes[start - 1] == b'_');
            let after =
                end == bytes.len() || !(bytes[end].is_ascii_alphanumeric() || bytes[end] == b'_');
            if before && after {
                return true;
            }
            from = end;
        }
        false
    };
    has_word("merge") && (has_word("pr") || has_word("pull request"))
}

fn notification_summary(reply: &str) -> String {
    let first = agent_output::first_paragraph(reply);
    let trimmed = first.trim_start();
    let lower = trimmed.to_lowercase();
    if lower.starts_with("tl;dr") {
        let mut rest = &trimmed[5..];
        rest = rest.trim_start_matches(|c: char| c.is_whitespace() || c == ':');
        return rest.trim().to_string();
    }
    first
}

fn compute_commits_total(cwd: &Path, ctx: &crate::preview_support::RepoCtx) -> Option<i64> {
    if ctx.multi_repo {
        let known: Vec<i64> = ctx
            .repos
            .iter()
            .filter_map(|repo| {
                git_gates::commits_ahead(&cwd.join(&repo.name), Some(&repo.base_ref))
            })
            .collect();
        if known.is_empty() {
            None
        } else {
            Some(known.into_iter().sum())
        }
    } else {
        git_gates::commits_ahead(cwd, Some(&ctx.base_ref))
    }
}

fn compute_unpushed_commits(cwd: &Path, ctx: &crate::preview_support::RepoCtx) -> Option<i64> {
    if ctx.multi_repo {
        let known: Vec<i64> = ctx
            .repos
            .iter()
            .filter_map(|repo| {
                git_gates::unpushed_commits(&cwd.join(&repo.name), Some(&repo.branch))
            })
            .collect();
        if known.is_empty() {
            None
        } else {
            Some(known.into_iter().sum())
        }
    } else {
        git_gates::unpushed_commits(cwd, Some(&ctx.branch))
    }
}

fn run_task(rt: &Runtime, params: &TurnParams) -> Result<(), String> {
    let result = run_turn(rt, params);
    rt.clear_cancel(&params.task_id);
    result
}

fn run_turn(rt: &Runtime, params: &TurnParams) -> Result<(), String> {
    let mut state = TurnState {
        status: "NEEDS_INPUT".to_string(),
        reply: "⚠️ Bridge error before the run started.".to_string(),
        attached_session_id: params.session_id.clone(),
        run_started_at: pr_links::now_epoch_seconds(),
        ..TurnState::default()
    };
    let result = run_turn_inner(rt, params, &mut state);
    // finally: journal report warning + finish_run, release slot, one-run cleanup.
    finish_journal(rt, params, &mut state);
    rt.jobs.release_slot();
    cleanup_one_run_access(rt, &params.task_id);
    result?;

    if rt.force() {
        if let Some(footer) = state.git_footer.as_deref() {
            state.reply.push_str(&format!("\n\n*{footer}*"));
        }
        let _ = rt
            .board
            .publish(&params.task_id, &params.placeholder_id, &state.reply);
        let _ = rt.board.move_to(&params.task, "need action");
        tracing::info!(task = params.task_id, "interrupted by forced stop");
        return Ok(());
    }

    let mut reply = state.reply.clone();
    let mut status = state.status.clone();
    let mut access_footer = state.access_footer.clone();
    let mut access_reason = state.access_reason.clone();
    let mut access_errors = state.access_errors.clone();
    let mut requested = state.requested.clone();

    // ACCESS_REQUEST directive.
    if let Some(marker) = agent_output::find_access_request_span(&reply) {
        let raw = marker.raw.clone();
        let (items, errors) =
            approvals_format::parse_access_items_for_config(&raw, &rt.config.config_file);
        access_reason = agent_output::access_reason(&reply, Some(&marker));
        let (stripped, _) = agent_output::extract_access_request(&reply);
        reply = stripped.trim_end().to_string();
        if !items.is_empty() {
            status = "NEEDS_INPUT".to_string();
            requested = items.clone();
            state.access_requested = true;
            access_footer.push_str(&approvals_format::access_request_block_for_env(
                &rt.env,
                &rt.config.public_url,
                &params.task_id,
                &params.placeholder_id,
                &items,
                Some(&access_reason),
            ));
        }
        access_errors.extend(errors.iter().cloned());
        if !errors.is_empty() {
            access_footer.push_str(&format!(
                "\n\n_Requests the bridge can't grant: {}_",
                errors.join("; ")
            ));
        }
    }

    // Checklists.
    let (stripped_reply, checklists) = agent_output::extract_checklists(&reply);
    reply = stripped_reply;
    for (cl_name, cl_items) in &checklists {
        let replace = !agent_output::is_reserved_checklist(cl_name);
        if let Err(err) = rt
            .board
            .sync_checklist(&params.task_id, cl_name, cl_items, replace)
        {
            tracing::warn!(task = params.task_id, name = %cl_name, %err, "syncing checklist failed");
        }
    }

    // ATTACH directives: upload resolved workspace files onto the card.
    let (stripped_reply, attach_specs) = agent_output::extract_attachments(&reply);
    reply = stripped_reply;
    let mut uploaded_atts: Vec<serde_json::Value> = Vec::new();
    let mut attach_footer = String::new();
    if !attach_specs.is_empty() {
        if let Some(cwd) = state.cwd.clone() {
            let mut uploaded_names: Vec<String> = Vec::new();
            let mut attach_errors: Vec<String> = Vec::new();
            let eff_sid = state
                .attached_session_id
                .clone()
                .or_else(|| params.session_id.clone());
            for (raw_path, disp_name) in &attach_specs {
                let (resolved, err) = agent_output::resolve_attachable_path(
                    raw_path,
                    &cwd,
                    eff_sid.as_deref(),
                    Some(&cwd),
                    rt.config.max_attachment_bytes,
                );
                let Some(path) = resolved else {
                    attach_errors.push(err.unwrap_or_else(|| format!("`{raw_path}`: invalid")));
                    continue;
                };
                match rt.board.upload_attachment_file(
                    &params.task_id,
                    &rt.config.attachments_dir,
                    &path,
                    disp_name.as_deref(),
                    rt.config.max_attachment_bytes,
                ) {
                    Ok(Some((att, mime))) => {
                        uploaded_names.push(att.name.clone());
                        uploaded_atts.push(serde_json::json!({
                            "name": att.name,
                            "url": att.url,
                            "is_image": att.is_image,
                            "mime": mime,
                        }));
                    }
                    Ok(None) => {}
                    Err(err) => {
                        let name = path
                            .file_name()
                            .map(|part| part.to_string_lossy().into_owned())
                            .unwrap_or_else(|| raw_path.clone());
                        attach_errors.push(format!("`{name}`: upload failed ({err})"));
                    }
                }
            }
            if !uploaded_names.is_empty() {
                let listing: Vec<String> = uploaded_names
                    .iter()
                    .map(|name| format!("`{name}`"))
                    .collect();
                attach_footer.push_str(&format!("\n\n📎 Attached to card: {}", listing.join(", ")));
            }
            if !attach_errors.is_empty() {
                attach_footer.push_str(&format!(
                    "\n\n⚠️ Could not attach: {}",
                    attach_errors.join("; ")
                ));
            }
        } else {
            let names: Vec<String> = attach_specs
                .iter()
                .map(|(path, _)| format!("`{path}`"))
                .collect();
            attach_footer.push_str(&format!(
                "\n\n⚠️ Could not attach (no workspace directory): {}",
                names.join(", ")
            ));
        }
    }

    // PR_URL directives: strip from body while preserving URLs for pr_links discovery.
    let (stripped_reply, pr_urls) = agent_output::extract_pr_url_directive(&reply);
    reply = stripped_reply;

    // Questions.
    let (stripped_reply, questions) = questions::extract_questions(&reply);
    reply = stripped_reply;
    let question_json = question_dicts(&questions);
    let questions_parsed = !questions.is_empty();
    let notif_summary = notification_summary(&reply);

    // Retire live subagent tracking before routing.
    if status == "DONE" {
        let no_open = rt
            .board
            .open_checklist_items(&params.task_id, &[SUBTASK_LIST_NAME, FOLLOWUPS_LIST_NAME])
            .map(|items| items.is_empty())
            .unwrap_or(false);
        if no_open {
            let _ = rt
                .board
                .complete_checklists(&params.task_id, &[SUBTASK_LIST_NAME]);
        }
    }
    let mut open_items: Vec<String> = Vec::new();
    let mut checklist_unreadable = state.checklist_unreadable;
    match rt.board.open_checklist_items(&params.task_id, &[]) {
        Ok(items) => open_items = items,
        Err(err) => {
            checklist_unreadable = true;
            tracing::warn!(task = params.task_id, %err, "reading checklist items failed");
        }
    }
    let mut followups: Vec<String> = if open_items.is_empty() {
        Vec::new()
    } else {
        match rt
            .board
            .open_checklist_items(&params.task_id, &[FOLLOWUPS_LIST_NAME])
        {
            Ok(non_followup) => subtract_multiset(&open_items, non_followup),
            Err(err) => {
                checklist_unreadable = true;
                tracing::warn!(task = params.task_id, %err, "reading non-followup checklist items failed");
                Vec::new()
            }
        }
    };

    // Discover and persist PR links, then normalise Follow-ups.
    let reports_dir = rt.config.state_root.join("reports");
    let pr_ctx_opt = match (&state.repo_ctx, &state.cwd) {
        (Some(ctx), Some(cwd)) => Some(pr_repo_ctx(cwd, ctx)),
        _ => None,
    };
    let pr_scan_reply = if pr_urls.is_empty() {
        reply.clone()
    } else {
        format!("{}\n{}", reply, pr_urls.join("\n"))
    };
    let (links, pr_errors) = pr_links::collect_pr_links(
        &params.task_id,
        pr_ctx_opt.as_ref(),
        state.cwd.as_deref(),
        &pr_scan_reply,
        Some(state.run_started_at),
        Some(&state.run_env),
    );
    let checked_at = crate::verification::utc_timestamp(None);
    let joined_errors = if pr_errors.is_empty() {
        None
    } else {
        Some(pr_errors.join("; "))
    };
    let pr_sync = match pr_links::save_pr_link_state(
        &reports_dir,
        &params.task_id,
        &links,
        Some(&checked_at),
        joined_errors.as_deref(),
    ) {
        Ok(_) => serde_json::json!({
            "last_checked_at": checked_at,
            "last_error": joined_errors,
        }),
        Err(err) => {
            tracing::warn!(task = params.task_id, %err, "persisting PR links failed");
            serde_json::json!({
                "last_error": joined_errors
                    .clone()
                    .unwrap_or_else(|| "failed to persist PR link state".to_string()),
            })
        }
    };
    let persisted_links = pr_links::load_pr_links(&reports_dir, &params.task_id);
    let pr_known = pr_links::merge_links(&[&links[..], &persisted_links[..]]);
    let pr_present = !pr_known.is_empty();
    if !pr_known.is_empty() {
        let mut canonical: Vec<(String, bool)> = Vec::new();
        for link in &pr_known {
            let mut number: Option<String> = match link.get("number") {
                Some(serde_json::Value::String(text)) if !text.is_empty() => Some(text.clone()),
                Some(serde_json::Value::Number(num)) => Some(num.to_string()),
                _ => None,
            };
            if number.is_none() {
                number = link
                    .get("url")
                    .and_then(serde_json::Value::as_str)
                    .and_then(pr_links::parse_pr_url)
                    .map(|parsed| parsed.number);
            }
            let Some(number) = number else {
                continue;
            };
            let merged = link
                .get("state")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("")
                .to_lowercase()
                == "merged";
            canonical.push((format!("Merge PR #{number}"), merged));
        }
        if !canonical.is_empty() {
            let merged_items: Vec<String> = followups
                .iter()
                .filter(|name| is_merge_followup(name))
                .cloned()
                .collect();
            if !merged_items.is_empty() {
                let items: Vec<(String, bool)> =
                    merged_items.into_iter().map(|name| (name, true)).collect();
                if let Err(err) =
                    rt.board
                        .sync_checklist(&params.task_id, FOLLOWUPS_LIST_NAME, &items, false)
                {
                    tracing::warn!(task = params.task_id, %err, "normalizing merge Follow-ups failed");
                }
            }
            if let Err(err) =
                rt.board
                    .sync_checklist(&params.task_id, FOLLOWUPS_LIST_NAME, &canonical, false)
            {
                tracing::warn!(task = params.task_id, %err, "normalizing merge Follow-ups failed");
            }
            match rt.board.open_checklist_items(&params.task_id, &[]) {
                Ok(items) => open_items = items,
                Err(err) => {
                    checklist_unreadable = true;
                    tracing::warn!(task = params.task_id, %err, "re-reading checklist items failed");
                }
            }
            match rt
                .board
                .open_checklist_items(&params.task_id, &[FOLLOWUPS_LIST_NAME])
            {
                Ok(non_followup) => {
                    followups = subtract_multiset(&open_items, non_followup);
                }
                Err(err) => {
                    checklist_unreadable = true;
                    tracing::warn!(task = params.task_id, %err, "re-reading non-followup checklist items failed");
                }
            }
        }
    }

    let mut commits_total: Option<i64> = None;
    if let (Some(ctx), Some(cwd)) = (&state.repo_ctx, &state.cwd)
        && !params.plan_only
    {
        commits_total = compute_commits_total(cwd, ctx);
    }

    if !state.access_requested
        && !params.plan_only
        && status == "DONE"
        && let Some(ctx) = &state.repo_ctx
    {
        let pr_kind = approvals_format::pr_access_tool(&rt.config.config_file);
        if let Some(pr_kind) = pr_kind {
            let prior_known = rt.board.get_comments(&params.task_id);
            if let Ok(comments) = prior_known {
                let bot_bodies: Vec<String> = comments
                    .iter()
                    .filter(|comment| comment.is_bot)
                    .map(|comment| comment.body_text.clone())
                    .collect();
                let body_refs: Vec<&str> = bot_bodies.iter().map(String::as_str).collect();
                let known = approvals_format::available_access_kinds_for(&rt.config.config_file);
                let prior_request =
                    approvals_format::has_prior_access_request(&body_refs, &pr_kind, &known);
                let gate = AutoPrAccessGate {
                    status: status.clone(),
                    plan_only: params.plan_only,
                    has_repo: true,
                    commits_ahead: commits_total,
                    pr_present,
                    granted: params.granted.clone(),
                    available: true,
                    prior_request,
                    branch: ctx.branch.clone(),
                };
                if let Some(reason) = approvals_format::auto_pr_access_reason(&pr_kind, &gate) {
                    status = "NEEDS_INPUT".to_string();
                    requested = vec![pr_kind.clone()];
                    state.access_requested = true;
                    access_reason = reason.clone();
                    access_footer.push_str(&approvals_format::access_request_block_for_env(
                        &rt.env,
                        &rt.config.public_url,
                        &params.task_id,
                        &params.placeholder_id,
                        std::slice::from_ref(&pr_kind),
                        Some(&reason),
                    ));
                }
            } else {
                tracing::warn!(
                    task = params.task_id,
                    "reading comments for prior access requests failed"
                );
            }
        }
    }

    // Defer rotation while an access request is pending so the approval turn
    // can resume with the session and verification receipt intact.
    if !state.access_requested
        && let Some(result) = state.result.as_ref()
        && !state.provider_error
        && !state.timed_out
        && !rt.force()
        && !rt.is_cancelled(&params.task_id)
    {
        let sid = result
            .session_id
            .as_deref()
            .or(state.attached_session_id.as_deref());
        if let Some(sid) = sid {
            maybe_rotate_session(
                rt,
                &params.task_id,
                sid,
                state.journal_run_id.as_deref(),
                &params.snapshot,
            );
        }
    }

    let mut unpushed_commits: Option<i64> = None;
    if let (Some(ctx), Some(cwd)) = (&state.repo_ctx, &state.cwd)
        && !params.plan_only
    {
        unpushed_commits = compute_unpushed_commits(cwd, ctx);
    }
    if status == "DONE"
        && !params.plan_only
        && state.repo_ctx.is_some()
        && !state.access_requested
        && commits_total.unwrap_or(0) > 0
        && !pr_present
        && unpushed_commits.is_none()
    {
        status = "NEEDS_INPUT".to_string();
        state.guard_notices.push(format!(
            "🚧 Not finished yet: {} commit(s) not pushed and no PR; push and open the PR.",
            commits_total.unwrap_or(0)
        ));
    }
    let finish_gate_blocked = status == "DONE"
        && state.repo_ctx.is_some()
        && !params.plan_only
        && open_items.is_empty()
        && (unpushed_commits.unwrap_or(0) > 0 || state.dirty_worktree);

    if !state.provider_error && !state.timed_out && !rt.force() {
        if params.plan_only && (state.dirty_worktree || state.plan_heads_changed) {
            status = "NEEDS_INPUT".to_string();
            state.guard_notices.push(
                "🚧 Plan turn changed tracked files; review before implementing.".to_string(),
            );
        }
        let mut protected: Vec<String> = state
            .live_branches
            .iter()
            .filter(|branch| workspace_ops::is_protected_branch(branch))
            .cloned()
            .collect();
        protected.sort();
        protected.dedup();
        if !protected.is_empty() {
            status = "NEEDS_INPUT".to_string();
            let labels: Vec<String> = protected.iter().map(|b| format!("`{b}`")).collect();
            state.guard_notices.push(format!(
                "🚧 Worktree is on protected branch {}; refusing to publish.",
                labels.join(", ")
            ));
        }
    }

    let decision = routing::decide_target_column(&routing::RunSignals {
        status: status.clone(),
        status_quality: map_quality(state.status_quality),
        raw_status: state.raw_status.clone(),
        provider_error: state.provider_error,
        timed_out: state.timed_out,
        forced_stop: rt.force(),
        access_requested: state.access_requested,
        questions_parsed,
        checklist_unreadable,
        open_checklist_items: open_items.clone(),
        followup_items: followups.clone(),
        pr_present,
        cancel_reason: String::new(),
        unpushed_commits,
        dirty_worktree: state.dirty_worktree,
    });

    let phase = if params.plan_only {
        "plan"
    } else if params.plan_approved {
        "implement"
    } else {
        "follow-up"
    };
    let report_url = save_report_for(
        rt,
        params,
        &state,
        &reply,
        &status,
        phase,
        &question_json,
        &uploaded_atts,
        &pr_known,
        &pr_sync,
        &followups,
        &requested,
        &access_reason,
        &access_errors,
    );

    let mut board_reply = if !report_url.is_empty() {
        crate::report_summary::format_board_summary(
            &reply,
            &question_json,
            &report_url,
            &status,
            &pr_known,
            &followups,
        )
    } else {
        let mut fallback = reply.clone();
        let extras = crate::report_summary::format_extras_block(&pr_known, &followups);
        if !extras.is_empty() {
            if !fallback.trim().is_empty() {
                fallback = format!("{}\n\n{}", fallback.trim_end(), extras);
            } else {
                fallback = extras;
            }
        }
        fallback
    };
    if !access_footer.is_empty() {
        board_reply.push_str(&access_footer);
    }
    if params.plan_only
        && status != "DONE"
        && state.guard_notices.is_empty()
        && !reply.starts_with("⚠️")
    {
        board_reply.push_str(&approvals_format::proceed_block_for_env(
            &rt.env,
            &rt.config.public_url,
            &params.task_id,
            &params.placeholder_id,
        ));
    }
    if !attach_footer.is_empty() {
        board_reply.push_str(&attach_footer);
    }
    if !state.title_notice.is_empty() {
        board_reply.push_str(&format!("\n\n{}", state.title_notice));
    }
    if !state.branch_notice.is_empty() {
        board_reply.push_str(&format!("\n\n{}", state.branch_notice));
    }
    if let Some(footer) = state.git_footer.as_deref() {
        board_reply.push_str(&format!("\n\n*{footer}*"));
    }
    board_reply = crate::report_summary::ensure_balanced_fences(&board_reply);

    let followup_set: HashSet<String> = followups.iter().cloned().collect();
    let mut notices: Vec<String> = Vec::new();
    if decision.column != routing::COLUMN_PENDING && status == "DONE" && !open_items.is_empty() {
        let listing: Vec<String> = open_items
            .iter()
            .map(|name| {
                format!(
                    "- [ ] {name}{}",
                    if followup_set.contains(name) {
                        " _(Follow-ups)_"
                    } else {
                        ""
                    }
                )
            })
            .collect();
        notices.push(format!(
            "⏸️ Card stays in Need Action: {} checklist item(s) still open:\n{}\n\nFinish them (or check them off) and comment to resume.",
            open_items.len(),
            listing.join("\n")
        ));
    }
    if decision.column != routing::COLUMN_PENDING && checklist_unreadable {
        notices.push(
            "⚠️ Checklist items could not be read; keeping this card in Need Action so Follow-ups are not missed."
                .to_string(),
        );
    }
    if finish_gate_blocked {
        notices.push(format!("🚧 Not finished yet: {}.", decision.reason));
    }
    notices.extend(state.guard_notices.iter().cloned());
    if !notices.is_empty() {
        let combined = format!("{}\n\n{}", board_reply.trim_end(), notices.join("\n\n"));
        board_reply = crate::report_summary::ensure_balanced_fences(&combined);
    }
    let _ = rt
        .board
        .publish(&params.task_id, &params.placeholder_id, &board_reply);

    if !links.is_empty() {
        let announced: Vec<serde_json::Value> = links
            .iter()
            .map(|link| {
                let mut item = link.clone();
                if let Some(map) = item.as_object_mut() {
                    map.insert("announced".to_string(), serde_json::Value::Bool(true));
                }
                item
            })
            .collect();
        if let Err(err) = pr_links::save_pr_links(&reports_dir, &params.task_id, &announced) {
            tracing::warn!(task = params.task_id, %err, "marking PR links announced failed");
        }
    }

    let _ = rt.board.move_to(&params.task, "need action");
    let mut effective_task = params.task.clone();
    if let Some(title) = state.effective_title.clone() {
        effective_task.title = title;
    }
    let agent = &params.snapshot.agent;
    if decision.column == routing::COLUMN_PENDING {
        notifications::notify(
            &rt.env,
            &effective_task,
            &format!("✅ {agent} ready in Need Action"),
            &notif_summary,
        );
    } else if status == "DONE" && !open_items.is_empty() {
        notifications::notify(
            &rt.env,
            &effective_task,
            &format!(
                "⏸️ {agent} reported DONE with {} open checklist item(s)",
                open_items.len()
            ),
            &notif_summary,
        );
    } else if !requested.is_empty() {
        notifications::notify(
            &rt.env,
            &effective_task,
            &format!("🔐 {agent} needs access: {}", requested.join(", ")),
            &notif_summary,
        );
    } else if board_reply.starts_with("⚠️") {
        notifications::notify(
            &rt.env,
            &effective_task,
            &format!("⚠️ {agent} run failed"),
            &notif_summary,
        );
    } else if finish_gate_blocked {
        notifications::notify(
            &rt.env,
            &effective_task,
            &format!("⏳ {agent} reported DONE with work still unpushed"),
            &notif_summary,
        );
    } else {
        notifications::notify(
            &rt.env,
            &effective_task,
            &format!("❓ {agent} needs your input"),
            &notif_summary,
        );
    }
    tracing::info!(
        task = params.task_id,
        status = status.as_str(),
        column = decision.column,
        reason = decision.reason.as_str(),
        "finished run"
    );
    Ok(())
}

fn question_dicts(questions: &[questions::Question]) -> Vec<serde_json::Value> {
    questions
        .iter()
        .map(|q| {
            serde_json::json!({
                "id": q.id,
                "prompt": q.prompt,
                "multi": q.multi,
                "options": q.options.iter().map(|o| serde_json::json!({
                    "label": o.label,
                    "recommended": o.recommended,
                })).collect::<Vec<_>>(),
            })
        })
        .collect()
}

fn subtract_multiset(all: &[String], subtract: Vec<String>) -> Vec<String> {
    let mut counts: HashMap<String, usize> = HashMap::new();
    for item in subtract {
        *counts.entry(item).or_insert(0) += 1;
    }
    let mut out = Vec::new();
    for item in all {
        if let Some(count) = counts.get_mut(item)
            && *count > 0
        {
            *count -= 1;
            continue;
        }
        out.push(item.clone());
    }
    out
}

fn strip_directives_for_status(text: &str) -> String {
    let (s, _) = agent_output::extract_title_directive(text);
    let (s, _) = agent_output::extract_repos_directive(&s);
    let (s, _) = agent_output::extract_branch_directive(&s);
    let (s, _) = agent_output::extract_access_request(&s);
    let (s, _) = agent_output::extract_checklists(&s);
    let (s, _) = agent_output::extract_attachments(&s);
    let (s, _) = agent_output::extract_pr_url_directive(&s);
    let s = crate::verification::strip_verification_lines(&s);
    let (s, _) = questions::extract_questions(&s);
    s
}

fn save_report_for(
    rt: &Runtime,
    params: &TurnParams,
    state: &TurnState,
    reply: &str,
    status: &str,
    phase: &str,
    questions: &[serde_json::Value],
    attachments: &[serde_json::Value],
    pr_links_value: &[serde_json::Value],
    pr_sync: &serde_json::Value,
    followups: &[String],
    requested: &[String],
    access_reason: &str,
    access_errors: &[String],
) -> String {
    let mut payload = serde_json::Map::new();
    payload.insert("task_id".into(), serde_json::json!(params.task_id));
    payload.insert(
        "comment_id".into(),
        serde_json::json!(params.placeholder_id),
    );
    let effective_title = state
        .effective_title
        .as_deref()
        .unwrap_or(&params.task.title);
    payload.insert("title".into(), serde_json::json!(effective_title));
    if phase == "plan" {
        let reports_dir = rt.config.state_root.join("reports");
        let proposed = state.proposed_title.clone().or_else(|| {
            crate::repository::report_store::load_report(&reports_dir, &params.task_id, "")
                .and_then(|report| {
                    report
                        .get("proposed_title")
                        .and_then(|value| value.as_str())
                        .map(str::to_string)
                })
        });
        if let Some(proposed) = proposed.filter(|value| !value.trim().is_empty()) {
            payload.insert("proposed_title".into(), serde_json::json!(proposed));
        }
    }
    payload.insert("status".into(), serde_json::json!(status));
    payload.insert("report_format".into(), serde_json::json!(2));
    payload.insert("mode".into(), serde_json::json!("plan-first"));
    payload.insert("phase".into(), serde_json::json!(phase));
    payload.insert(
        "agent_name".into(),
        serde_json::json!(params.snapshot.agent),
    );
    payload.insert(
        "model".into(),
        serde_json::json!(
            state
                .result
                .as_ref()
                .and_then(|r| r.model.clone())
                .unwrap_or_default()
        ),
    );
    payload.insert("git_footer".into(), serde_json::json!(state.git_footer));
    payload.insert("raw_markdown".into(), serde_json::json!(reply));
    payload.insert("questions".into(), serde_json::json!(questions));
    payload.insert("attachments".into(), serde_json::json!(attachments));
    payload.insert("pr_links".into(), serde_json::json!(pr_links_value));
    payload.insert("pr_sync".into(), pr_sync.clone());
    payload.insert("followups".into(), serde_json::json!(followups));
    payload.insert("requested_access".into(), serde_json::json!(requested));
    payload.insert("access_reason".into(), serde_json::json!(access_reason));
    if !access_errors.is_empty() {
        payload.insert("access_errors".into(), serde_json::json!(access_errors));
    }
    let payload = serde_json::Value::Object(payload);
    let reports_dir = rt.config.state_root.join("reports");
    if let Err(err) = crate::repository::report_store::save_report(&reports_dir, &payload) {
        tracing::warn!(task = params.task_id, %err, "saving report failed");
        return String::new();
    }
    let base_url = rt
        .env
        .get("BELPHEGOR_PUBLIC_URL")
        .cloned()
        .unwrap_or_else(|| rt.config.public_url.clone());
    let base = rt
        .env
        .get("BELPHEGOR_APPROVAL_BASE")
        .cloned()
        .unwrap_or(base_url);
    let secret = {
        let from_env = rt.env.get("WEBHOOK_SECRET").cloned().unwrap_or_default();
        if !from_env.is_empty() {
            from_env
        } else {
            crate::settings::read_config_values(&rt.config.config_file)
                .remove("WEBHOOK_SECRET")
                .unwrap_or_default()
        }
    };
    crate::repository::report_store::report_link(
        &base,
        &secret,
        &params.task_id,
        &params.placeholder_id,
    )
}

fn finish_journal(rt: &Runtime, params: &TurnParams, state: &mut TurnState) {
    if state.journal_run_id.is_none() {
        let sid = state
            .attached_session_id
            .clone()
            .unwrap_or_else(|| params.task_id.clone());
        journal_start(rt, state, params, Some(&sid));
    }
    if let Some(run_id) = state.journal_run_id.clone() {
        if !state.reply.is_empty() && crate::report_summary::contains_mermaid_fence(&state.reply) {
            tracing::warn!(
                task = params.task_id,
                "report contains a mermaid fence; inline SVG is required"
            );
            rt.journal.append(
                &run_id,
                "report_warning",
                serde_json::json!({ "message": "report contains a mermaid fence; inline SVG is required" }),
            );
        }
        let model = state.result.as_ref().and_then(|r| r.model.as_deref());
        let summary = if state.reply.is_empty() {
            None
        } else {
            let cleaned = clean_run_label(&agent_output::first_paragraph(&state.reply), 160);
            (!cleaned.is_empty()).then_some(cleaned)
        };
        rt.journal.finish_run(
            &run_id,
            &state.status,
            model,
            state.git_footer.as_deref(),
            summary.as_deref(),
        );
    }
}

fn is_interim_turn(text: &str) -> bool {
    let parsed = agent_output::parse_status_detail(text);
    if parsed.quality == StatusQuality::Malformed {
        return false;
    }
    if parsed.quality == StatusQuality::Missing {
        return true;
    }
    let last_paragraph = parsed.body.rsplit("\n\n").next().unwrap_or("");
    let lower = last_paragraph.to_lowercase();
    if lower.contains("waiting for the reviewer")
        || lower.contains("waiting on the reviewer")
        || lower.contains("reviewer is still running")
    {
        return true;
    }
    for verb in ["sending", "handing", "passing"] {
        if let Some(pos) = lower.find(verb) {
            let rest = &lower[pos + verb.len()..];
            let segment = rest.split('.').next().unwrap_or("");
            if segment.contains("reviewer") || segment.contains("subagent") {
                return true;
            }
        }
    }
    false
}

fn run_turn_inner(rt: &Runtime, params: &TurnParams, state: &mut TurnState) -> Result<(), String> {
    // A stale steer flag from the previous turn must not abort the turn that
    // carries its message; a stop still aborts this turn.
    if params.consume_steer.is_some()
        && rt.cancel_reason(&params.task_id).as_deref() == Some("steer")
    {
        tracing::info!(
            task = params.task_id,
            "ignoring a stale steer flag from the previous turn"
        );
        rt.clear_cancel(&params.task_id);
    }
    if handle_cancel(rt, params, state) {
        return Ok(());
    }

    let active_bucket = if params.plan_only {
        "planning"
    } else {
        "doing"
    };
    if let Err(err) = rt.board.move_to(&params.task, active_bucket) {
        tracing::warn!(task = params.task_id, %err, "early active move failed");
    }

    if params.plan_approved {
        let reports_dir = rt.config.state_root.join("reports");
        let proposed =
            crate::repository::report_store::load_report(&reports_dir, &params.task_id, "")
                .and_then(|report| {
                    report
                        .get("proposed_title")
                        .and_then(|value| value.as_str())
                        .map(|value| value.trim().to_string())
                })
                .filter(|value| !value.is_empty() && value.chars().count() <= 120);
        if let Some(proposed) = proposed {
            match rt
                .board
                .rename_card_title(&params.task_id, &params.task.title, &proposed)
            {
                Ok(true) => {
                    tracing::info!(
                        task = params.task_id,
                        title = proposed.as_str(),
                        "card title renamed after plan approval"
                    );
                    state.effective_title = Some(proposed.clone());
                    state.title_notice = format!("🏷️ Card renamed to `{proposed}`.");
                }
                Ok(false) => {
                    tracing::info!(
                        task = params.task_id,
                        "card title not renamed (already set or changed manually)"
                    );
                }
                Err(err) => {
                    tracing::warn!(task = params.task_id, %err, "renaming card title failed");
                }
            }
        }
    }

    let row = task_row(&params.task);
    let run_config = params.snapshot.config(&rt.config);
    let prepared = workspace_ops::prepare_workspace(&run_config, &row, params.plan_only);
    if let Ok(exists) = std::fs::metadata(&prepared.cwd) {
        let _ = exists;
    } else {
        let _ = std::fs::create_dir_all(&prepared.cwd);
    }
    state.cwd = Some(prepared.cwd.clone());
    state.repo_ctx = prepared.repo_ctx.clone();
    if params.plan_only {
        state.plan_head_before = workspace_ops::workspace_heads(&prepared.cwd, &prepared.repo_ctx);
    }
    ensure_git_exclude(&prepared.cwd, &format!("{ATTACHMENTS_DIR_NAME}/"));
    ensure_git_exclude(&prepared.cwd, ".agents/");
    let inbound = rt
        .board
        .sync_attachments_in(
            &params.task_id,
            &prepared.cwd.join(ATTACHMENTS_DIR_NAME),
            &rt.config.attachments_dir,
            rt.config.max_attachment_bytes,
        )
        .unwrap_or_else(|err| {
            tracing::warn!(task = params.task_id, %err, "syncing inbound attachments failed");
            Vec::new()
        });
    let mut run_prompt = params.prompt.clone();
    if !inbound.is_empty() {
        let intro =
            crate::prompts::render_unit(&rt.config.prompts_file, "task.attachments_intro", &[])
                .unwrap_or_default();
        let block = agent_output::format_inbound_attachments(
            &inbound,
            Some(&prepared.cwd),
            Some(&prepared.cwd),
            &intro,
        );
        if !block.is_empty() {
            run_prompt = format!("{run_prompt}\n\n{block}");
        }
    }
    let secret = approvals_format::webhook_secret_for(&rt.env);
    let receipt = crate::verification::load(
        &rt.config.state_root.join("verification"),
        &params.task_id,
        &prepared.cwd,
        Some(&secret),
    );
    let block = crate::verification::prompt_block(receipt.as_ref());
    if !block.is_empty() {
        run_prompt = format!("{run_prompt}\n\n{block}");
    }
    // Publish-only fast path: approval of the PR tool on an already clean,
    // committed, verified tree just needs push + PR, not another full cycle.
    let publish_only = params.publish_access_approved
        && !params.plan_only
        && receipt.as_ref().is_some_and(|receipt| receipt.clean)
        && prepared
            .repo_ctx
            .as_ref()
            .is_some_and(|ctx| compute_commits_total(&prepared.cwd, ctx).unwrap_or(0) > 0)
        && pr_links::load_pr_links(&rt.config.state_root.join("reports"), &params.task_id)
            .is_empty();
    if publish_only {
        run_prompt = format!("{run_prompt}\n\n{PUBLISH_ONLY_PROMPT}");
    }
    run_prompt = format!("{run_prompt}\n\n{REPLY_CONTRACT_RECAP}");
    if params.plan_only {
        run_prompt.push_str(REPLY_CONTRACT_PLAN);
    }
    let _ = rt
        .board
        .remove_labels(&params.task, |title| title == audit::AUDITED_LABEL);
    let _temp_dir = TempRunDir::create();
    let tmp_path = _temp_dir
        .as_ref()
        .map(|dir| dir.path.clone())
        .unwrap_or_else(|| rt.config.state_root.clone());
    let (creds_env, cred_errors) =
        approvals_format::credentials_for(&params.granted, &tmp_path, &rt.config.config_file);
    let fence_env =
        approvals_format::gh_fence_env(&params.granted, &tmp_path, &rt.config.config_file);
    let mut extra_env = fence_env;
    extra_env.extend(creds_env);
    state.cred_errors = cred_errors;
    state.run_env = extra_env.clone();
    let workspace = crate::preview_support::WorkspacePreview {
        cwd: prepared.cwd.clone(),
        repo_ctx: prepared.repo_ctx.clone(),
        warning: prepared.warning.clone(),
    };
    let system_instructions = prompt_build::system_prompt(
        &run_config,
        &row,
        &params.granted,
        &workspace,
        params.plan_only,
        params.resume,
        prepared.repo_path.as_deref(),
    )?;
    if !params.new_session {
        let sid = state
            .attached_session_id
            .clone()
            .or_else(|| params.session_id.clone());
        journal_start(rt, state, params, sid.as_deref());
    }

    let canonical_sid = state
        .attached_session_id
        .clone()
        .or_else(|| params.session_id.clone());
    if handle_cancel(rt, params, state) {
        return Ok(());
    }

    let mut outcome = call_provider(
        rt,
        params,
        state,
        &row,
        &prepared.cwd,
        &prepared.repo_roots,
        &prepared.readonly_roots,
        &system_instructions,
        &run_prompt,
        canonical_sid.as_deref(),
        params.resume,
        params.new_session,
        &extra_env,
    );
    if outcome.is_ok()
        && let Some(items) = params.consume_steer.as_deref()
    {
        rt.take_steer(&params.task_id, Some(items));
    }
    if let Ok(result) = &outcome {
        let sid_for_nudge = result.session_id.clone().or_else(|| canonical_sid.clone());
        let interim_ok = !params.plan_only
            && !result.is_error
            && !rt.is_cancelled(&params.task_id)
            && !rt.force()
            && sid_for_nudge.is_some()
            && is_interim_turn(&result.text);
        if interim_ok {
            tracing::info!(
                task = params.task_id,
                "interim turn without a final report; nudging once"
            );
            outcome = call_provider(
                rt,
                params,
                state,
                &row,
                &prepared.cwd,
                &prepared.repo_roots,
                &prepared.readonly_roots,
                &system_instructions,
                INTERIM_NUDGE,
                sid_for_nudge.as_deref(),
                true,
                false,
                &extra_env,
            );
        }
    }

    match outcome {
        Ok(result) => {
            let completed_ok = !result.is_error
                && !result.timed_out
                && !rt.is_cancelled(&params.task_id)
                && !rt.force();
            let new_sid = result
                .session_id
                .clone()
                .or_else(|| state.attached_session_id.clone());
            if params.new_session
                && completed_ok
                && let Some(sid) = new_sid.as_deref()
            {
                let _ = rt.board.attach_session_label(
                    &params.task_id,
                    sid,
                    task_model::SESSION_PREFIX,
                    SESSION_COLOR,
                    &params.snapshot.agent,
                );
                state.attached_session_id = Some(sid.to_string());
                journal_start(rt, state, params, Some(sid));
                crate::session_rotation::clear_handoff(&rt.config.state_root, &params.task_id);
            }
            journal_start(rt, state, params, new_sid.as_deref());
            let interim_input = if result.is_error || result.timed_out {
                let parsed = agent_output::parse_status_detail(&result.text);
                state.reply = parsed.body;
                state.status = parsed.status;
                state.status_quality = parsed.quality;
                state.raw_status = parsed.raw_status;
                None
            } else {
                let status_input = strip_directives_for_status(&result.text);
                let parsed = agent_output::parse_status_detail(&status_input);
                let raw_parsed = agent_output::parse_status_detail(&result.text);
                state.reply = if raw_parsed.quality == StatusQuality::Malformed
                    && parsed.quality != StatusQuality::Malformed
                {
                    agent_output::strip_status_line(&result.text)
                } else {
                    raw_parsed.body
                };
                state.status = parsed.status;
                state.status_quality = parsed.quality;
                state.raw_status = parsed.raw_status;
                Some(status_input)
            };
            if params.plan_only && state.status != "DONE" {
                state.status = "NEEDS_INPUT".to_string();
            }
            if result.is_error {
                state.provider_error = true;
                state.status = "NEEDS_INPUT".to_string();
            }
            if result.timed_out {
                state.timed_out = true;
                state.reply = format!(
                    "⚠️ Timed out after {} minutes. Comment again to continue.",
                    rt.config.run_timeout / 60
                );
                state.status = "NEEDS_INPUT".to_string();
            }
            if !params.plan_only
                && !state.provider_error
                && !state.timed_out
                && is_interim_turn(interim_input.as_deref().unwrap_or(&result.text))
            {
                state.status = "NEEDS_INPUT".to_string();
                state.reply.push_str(&format!("\n\n{INTERIM_WARNING}"));
            }
            if !state.cred_errors.is_empty() {
                state
                    .reply
                    .push_str("\n\n⚠️ Some granted access could not be provided:\n");
                for error in &state.cred_errors {
                    state.reply.push_str(&format!("- {error}\n"));
                }
            }
            state.result = Some(result);
        }
        Err(err) => {
            if err.starts_with("TIMEOUT:") {
                state.timed_out = true;
                state.reply = format!(
                    "⚠️ Timed out after {} minutes. Comment again to continue.",
                    rt.config.run_timeout / 60
                );
            } else {
                tracing::error!(task = params.task_id, %err, "run failed");
                state.reply = format!("⚠️ Bridge error: `{err}`");
            }
            state.status = "NEEDS_INPUT".to_string();
        }
    }

    if handle_cancel(rt, params, state) {
        return Ok(());
    }
    if rt.force() {
        state.status = "NEEDS_INPUT".to_string();
        state.reply = "⚠️ _Interrupted: the bridge was stopped during this run. Work in the workspace was preserved. Comment to continue._"
            .to_string();
    }

    if params.plan_only && !state.provider_error && !state.timed_out && !rt.force() {
        let (stripped, title) = agent_output::extract_title_directive(&state.reply);
        state.reply = stripped;
        if title.is_some() {
            state.proposed_title = title;
        }
    }

    if let Some(cwd) = state.cwd.clone()
        && !state.provider_error
        && !state.timed_out
        && !rt.force()
    {
        let secret = approvals_format::webhook_secret_for(&rt.env);
        if let Some(receipt) = crate::verification::capture(&state.reply, &cwd)
            && let Err(err) = crate::verification::save(
                &rt.config.state_root.join("verification"),
                &params.task_id,
                &receipt,
                Some(&secret),
            )
        {
            tracing::warn!(task = params.task_id, %err, "saving verification receipt failed");
        }
    }
    if !state.provider_error && !state.timed_out && !rt.force() {
        state.reply = crate::verification::strip_verification_lines(&state.reply);
    }

    if state.cwd.is_some() && !state.provider_error && !state.timed_out {
        let (stripped, repos_directive) = agent_output::extract_repos_directive(&state.reply);
        state.reply = stripped;
        let multi_repo_workdir = state.repo_ctx.as_ref().is_some_and(|ctx| ctx.multi_repo)
            || matches!(
                crate::preview_support::resolve_workdir(&rt.config, &row),
                Ok(Some((_, repos))) if repos.len() > 1
            );
        let multi_repo_empty = state
            .repo_ctx
            .as_ref()
            .is_some_and(|ctx| ctx.multi_repo && ctx.repos.is_empty());
        if let (Some(names), Some(cwd)) = (repos_directive, state.cwd.clone())
            && multi_repo_workdir
        {
            match workspace_ops::select_workdir_repos(&rt.config, &row, &names) {
                Ok(validated) => {
                    let existing = workspace_ops::read_workspace_plan(&cwd);
                    let plan = workspace_ops::WorkspacePlan {
                        repos: validated,
                        branch: existing.and_then(|plan| plan.branch),
                    };
                    if let Err(err) = workspace_ops::save_workspace_plan(&cwd, &plan) {
                        state
                            .guard_notices
                            .push(format!("⚠️ Could not save REPOS selection: {err}"));
                    }
                }
                Err(err) => {
                    state
                        .guard_notices
                        .push(format!("⚠️ REPOS directive rejected: {err}"));
                }
            }
        }
        if params.plan_only
            && multi_repo_empty
            && let Some(cwd) = state.cwd.clone()
        {
            let selection_saved =
                workspace_ops::read_workspace_plan(&cwd).is_some_and(|plan| !plan.repos.is_empty());
            if !selection_saved {
                state.status = "NEEDS_INPUT".to_string();
                state.guard_notices.push(
                    "⚠️ Multi-repo plan needs a `REPOS: a, b` line naming the repositories to change before `STATUS:`; no worktrees or branches were created.".to_string(),
                );
            }
        }

        let (stripped, branch_slug) = agent_output::extract_branch_directive(&state.reply);
        state.reply = stripped;
        let explicit = branch_slug.is_some();
        let mut slug = branch_slug;
        let worktree_ctx = state
            .repo_ctx
            .as_ref()
            .is_some_and(|ctx| ctx.mode == "worktree");
        if worktree_ctx && multi_repo_empty {
            if params.plan_only
                && let (Some(slug_value), Some(cwd)) = (slug.as_deref(), state.cwd.clone())
            {
                let mut plan = workspace_ops::read_workspace_plan(&cwd).unwrap_or(
                    workspace_ops::WorkspacePlan {
                        repos: Vec::new(),
                        branch: None,
                    },
                );
                plan.branch = Some(slug_value.to_string());
                if let Err(err) = workspace_ops::save_workspace_plan(&cwd, &plan) {
                    state
                        .guard_notices
                        .push(format!("⚠️ Could not save planned branch: {err}"));
                }
            }
        } else if worktree_ctx {
            if slug.is_none() && params.plan_approved {
                let cwd = state.cwd.clone().unwrap();
                let repo_ctx = state.repo_ctx.clone().unwrap();
                let branch = live_branch(&cwd, &repo_ctx);
                if task_model::is_placeholder_branch(Some(&branch), &params.task.id) {
                    let title = state
                        .effective_title
                        .as_deref()
                        .unwrap_or(&params.task.title);
                    slug = workspace_ops::read_workspace_plan(&cwd)
                        .and_then(|plan| plan.branch)
                        .or_else(|| Some(slug_title(title)));
                }
            }
            if let Some(slug_value) = slug {
                let cwd = state.cwd.clone().unwrap();
                let repo_ctx = state.repo_ctx.clone();
                let rename = workspace_ops::rename_branch(
                    &cwd,
                    &repo_ctx,
                    &params.task_id,
                    &params.task.title,
                    &slug_value,
                    params.plan_approved,
                );
                if rename.ok {
                    if rename.changed {
                        let new_branch =
                            rename.branch.clone().unwrap_or_else(|| slug_value.clone());
                        let changed_repos = rename.changed_repos.clone();
                        if let Some(run_id) = state.journal_run_id.clone() {
                            rt.journal.append(
                                &run_id,
                                "branch.renamed",
                                serde_json::json!({
                                    "old": rename.old,
                                    "new": new_branch,
                                    "repos": changed_repos,
                                }),
                            );
                        }
                        if repo_ctx.as_ref().is_some_and(|ctx| ctx.multi_repo)
                            && changed_repos.len() > 1
                        {
                            state.branch_notice = format!(
                                "🌿 Branch renamed to `{new_branch}` in {} repos.",
                                changed_repos.len()
                            );
                        } else {
                            state.branch_notice = format!("🌿 Branch renamed to `{new_branch}`.");
                        }
                        let _ = &new_branch;
                    } else {
                        tracing::info!(
                            task = params.task_id,
                            branch = rename.branch.as_deref().unwrap_or(&slug_value),
                            "branch already named"
                        );
                    }
                } else if explicit {
                    let reason = rename
                        .reason
                        .clone()
                        .filter(|r| !r.trim().is_empty())
                        .unwrap_or_else(|| "unknown error".to_string());
                    state.branch_notice = format!("⚠️ Branch not renamed: {}.", reason.trim());
                }
            }
        }
    }

    if let Some(cwd) = state.cwd.clone() {
        match state.repo_ctx.clone() {
            Some(ctx) if !ctx.multi_repo => {
                let branch = live_branch(&cwd, &ctx);
                if !branch.is_empty() {
                    state.live_branches.push(branch.clone());
                }
                state.dirty_worktree =
                    workspace_ops::tracked_dirty_lines(&workspace_ops::status_porcelain(&cwd));
                if params.plan_only {
                    let head = workspace_ops::head_full(&cwd);
                    let key = if ctx.name.is_empty() {
                        cwd.file_name()
                            .map(|part| part.to_string_lossy().into_owned())
                            .unwrap_or_default()
                    } else {
                        ctx.name.clone()
                    };
                    if !head.is_empty() && state.plan_head_before.get(&key) != Some(&head) {
                        state.plan_heads_changed = true;
                    }
                }
                state.git_footer = workspace_ops::git_footer(&cwd, &state.repo_ctx);
            }
            Some(ctx) => {
                for repo in &ctx.repos {
                    let wt = cwd.join(&repo.name);
                    let branch = workspace_ops::current_branch(&wt);
                    if !branch.is_empty() {
                        state.live_branches.push(branch);
                    }
                    let dirty =
                        workspace_ops::tracked_dirty_lines(&workspace_ops::status_porcelain(&wt));
                    state.dirty_worktree = state.dirty_worktree || dirty;
                    if params.plan_only {
                        let head = workspace_ops::head_full(&wt);
                        if !head.is_empty() && state.plan_head_before.get(&repo.name) != Some(&head)
                        {
                            state.plan_heads_changed = true;
                        }
                    }
                }
                state.git_footer = workspace_ops::git_footer(&cwd, &state.repo_ctx);
            }
            None => {
                state.dirty_worktree =
                    workspace_ops::tracked_dirty_lines(&workspace_ops::status_porcelain(&cwd));
                if params.plan_only {
                    let head = workspace_ops::head_full(&cwd);
                    let key = cwd
                        .file_name()
                        .map(|part| part.to_string_lossy().into_owned())
                        .unwrap_or_default();
                    if !head.is_empty() && state.plan_head_before.get(&key) != Some(&head) {
                        state.plan_heads_changed = true;
                    }
                } else {
                    let first_line = params.prompt.lines().next().unwrap_or("").trim();
                    let message =
                        format!("run: {}", first_line.chars().take(72).collect::<String>());
                    if let Some(commit) = workspace_ops::commit_run(&cwd, &message) {
                        state.dirty_worktree = false;
                        state.git_footer = Some(format!("commit `{commit}`"));
                    }
                }
            }
        }
    }

    Ok(())
}

/// Call the configured provider (`claude` / `opencode`) with the run hooks.
#[allow(clippy::too_many_arguments)]
fn orchestrator_model_override(env: &HashMap<String, String>) -> Option<&str> {
    env.get("BELPHEGOR_ORCHESTRATOR_MODEL")
        .map(String::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
}

fn call_provider(
    rt: &Runtime,
    params: &TurnParams,
    state: &mut TurnState,
    _row: &TaskRow,
    cwd: &Path,
    source_roots: &[PathBuf],
    readonly_roots: &[PathBuf],
    system_instructions: &str,
    prompt: &str,
    session_id: Option<&str>,
    resume: bool,
    new_session: bool,
    env_extra: &HashMap<String, String>,
) -> Result<ProviderResult, String> {
    use crate::providers::common::{AgentError, RunHooks, RunTaskRequest};

    let attached_slot = Arc::new(Mutex::new(state.attached_session_id.clone()));
    let journal_slot = Arc::new(Mutex::new(state.journal_run_id.clone()));
    let board = rt.board.clone();
    let journal = rt.journal.clone();
    let agent_name = params.snapshot.agent.clone();
    let task_id_cb = params.task_id.clone();
    let placeholder_id = params.placeholder_id.clone();
    let run_label = params.run_label.clone();
    let run_kind = params.run_kind.clone();
    let run_trigger = params.run_trigger.clone();
    let cwd_cb = cwd.to_path_buf();

    let on_session_cb = {
        let attached_slot = Arc::clone(&attached_slot);
        let journal_slot = Arc::clone(&journal_slot);
        let journal = journal.clone();
        let agent_name = agent_name.clone();
        let task_id_cb = task_id_cb.clone();
        let placeholder_id = placeholder_id.clone();
        let run_label = run_label.clone();
        let run_kind = run_kind.clone();
        let run_trigger = run_trigger.clone();
        let cwd_cb = cwd_cb.clone();
        Arc::new(move |sid: &str| {
            if !new_session {
                return;
            }
            {
                let mut attached = attached_slot.lock().unwrap();
                if attached.is_some() {
                    return;
                }
                *attached = Some(sid.to_string());
            }
            let mut journal_id = journal_slot.lock().unwrap();
            if journal_id.is_none() {
                let cwd_str = cwd_cb.to_str();
                let spec = RunStart {
                    task_id: &task_id_cb,
                    agent: &agent_name,
                    session_id: Some(sid),
                    model: None,
                    cwd: cwd_str,
                    label: run_label.as_deref(),
                    kind: run_kind.as_deref(),
                    trigger: run_trigger.as_deref(),
                    comment_id: Some(&placeholder_id),
                };
                let run_id = journal.start_run(&spec);
                if !run_id.is_empty() {
                    *journal_id = Some(run_id);
                }
            }
        }) as crate::providers::common::SessionIdCallback
    };

    let on_progress_cb = {
        let board = board.clone();
        let task_id_cb = task_id_cb.clone();
        let placeholder_id = placeholder_id.clone();
        let start = std::time::Instant::now();
        Arc::new(move |_elapsed: u64, steps: u64, last_step: &str| {
            let elapsed = start.elapsed().as_secs();
            let text = format!(
                "⏳ _Working… {}m{:02}s, {steps} steps._  \nLast: `{last_step}`",
                elapsed / 60,
                elapsed % 60
            );
            let _ = board.edit_comment(&task_id_cb, &placeholder_id, &text);
        }) as crate::providers::common::ProgressCallback
    };

    let on_subtask_cb = {
        let board = board.clone();
        let task_id_cb = task_id_cb.clone();
        Arc::new(move |name: &str, text: &str, done: bool| {
            let _ = board.sync_checklist(&task_id_cb, name, &[(text.to_string(), done)], false);
        }) as crate::providers::common::SubtaskCallback
    };

    let cancelled_cb = {
        let cancel = rt.cancel_handle();
        let task_id_cb = task_id_cb.clone();
        Arc::new(move || cancel.lock().unwrap().contains_key(&task_id_cb))
            as crate::providers::common::CancelledCallback
    };

    let hooks = RunHooks {
        on_progress: Some(on_progress_cb),
        on_session_id: Some(on_session_cb),
        on_subtask: Some(on_subtask_cb),
        cancelled: Some(cancelled_cb),
    };

    let phase = if params.plan_only {
        "plan"
    } else {
        "implement"
    };
    let request = RunTaskRequest {
        task_id: &params.task_id,
        session_id,
        prompt,
        system_instructions,
        resume,
        cwd,
        source_roots,
        readonly_roots,
        env_extra: Some(env_extra),
        log_dir: &rt.config.logs_dir(),
        timeout: Duration::from_secs(rt.config.run_timeout.max(0) as u64),
        model_override: orchestrator_model_override(&params.snapshot.env),
        phase: Some(phase),
        procs: Some(Arc::clone(&rt.procs)),
        live_store: Some(Arc::clone(&rt.live)),
        hooks,
    };
    let outcome = if agent_name.trim().eq_ignore_ascii_case("claude") {
        let agent = claude::from_env(&params.snapshot.env);
        agent.run_task(request)
    } else if agent_name.trim().eq_ignore_ascii_case("agy") {
        let agent = agy::from_env(&params.snapshot.env);
        agent.run_task(request)
    } else {
        let agent = opencode::from_env(&params.snapshot.env);
        agent.run_task(request)
    };

    state.attached_session_id = attached_slot.lock().unwrap().clone();
    state.journal_run_id = journal_slot.lock().unwrap().clone();

    match outcome {
        Ok(result) => Ok(ProviderResult {
            text: result.text,
            session_id: result.session_id,
            is_error: result.is_error,
            model: result.model,
            timed_out: false,
        }),
        Err(AgentError::Timeout { .. }) => Ok(ProviderResult {
            text: String::new(),
            session_id: state
                .attached_session_id
                .clone()
                .or_else(|| session_id.map(str::to_string)),
            is_error: false,
            model: None,
            timed_out: true,
        }),
        Err(err) => Err(err.to_string()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plan_approval_allows_rotated_or_prior_session() {
        let approve = vec!["do it".to_string()];
        // Brand-new card with no prior session cannot skip planning.
        assert!(!can_approve_plan(true, true, &approve, || false));
        // Normal existing session unlocks planning.
        assert!(can_approve_plan(false, true, &approve, || false));
        // Rotated/reset session (new_session = true, but handoff/prior runs exist) unlocks planning.
        assert!(can_approve_plan(true, true, &approve, || true));
        // Already approved (plan_only = false) does not re-trigger.
        assert!(!can_approve_plan(false, false, &approve, || true));
    }

    #[test]
    fn plan_approval_matches_expected_phrases() {
        assert!(plan_approval_pending(&["do it".into()]));
        assert!(plan_approval_pending(&["  Proceed with the plan".into()]));
        assert!(plan_approval_pending(&["LGTM, implement it".into()]));
        assert!(plan_approval_pending(&["approved to implement".into()]));
        assert!(!plan_approval_pending(&["implement".into(), "wait".into()]));
        assert!(!plan_approval_pending(&["ok".into()]));
        assert!(!plan_approval_pending(&["[bridge] note".into()]));
    }

    #[test]
    fn steered_pending_drops_newest_matching_text_only_without_id() {
        let mut pending = vec!["old".into(), "goal".into(), "goal".into()];
        let items = vec![SteerItem {
            comment_id: String::new(),
            text: "goal".into(),
        }];
        drop_steered_pending(&mut pending, &items);
        assert_eq!(pending, vec!["old".to_string(), "goal".to_string()]);

        let mut pending = vec!["goal".into()];
        let items = vec![SteerItem {
            comment_id: "m1".into(),
            text: "goal".into(),
        }];
        drop_steered_pending(&mut pending, &items);
        assert_eq!(pending, vec!["goal".to_string()]);
    }

    #[test]
    fn slug_and_interim_helpers() {
        assert_eq!(slug_title("Fix Login Bug!"), "fix-login-bug");
        assert_eq!(slug_title("!!!"), "task");
        assert!(is_interim_turn("working on it"));
        assert!(!is_interim_turn("done\nSTATUS: DONE"));
        assert!(is_interim_turn("Sending the diff to the reviewer now."));
    }

    #[test]
    fn orchestrator_model_override_trims_and_ignores_empty() {
        let mut env = HashMap::new();
        assert_eq!(orchestrator_model_override(&env), None);
        env.insert("BELPHEGOR_ORCHESTRATOR_MODEL".to_string(), "  ".to_string());
        assert_eq!(orchestrator_model_override(&env), None);
        env.insert(
            "BELPHEGOR_ORCHESTRATOR_MODEL".to_string(),
            " model-a, model-b ".to_string(),
        );
        assert_eq!(orchestrator_model_override(&env), Some("model-a, model-b"));
    }

    #[test]
    fn card_id_validation_matches_kanban_regex() {
        assert!(valid_card_id("card_1-A"));
        assert!(!valid_card_id(""));
        assert!(!valid_card_id("has space"));
        assert!(!valid_card_id(&"a".repeat(129)));
    }
}
