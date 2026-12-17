//! Read-only audit execution, dossier assembly and the `audit-request`
//! service (`belphegor/audit.py` + `kanban.request_audit`).

use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use serde::Serialize;

use crate::agent_output;
use crate::jobs::AcquireError;
use crate::notifications;
use crate::preview_support::{RepoCtx, TaskRow};
use crate::prompts;
pub use crate::providers::common::AuditProvider;
use crate::providers::common::{AgentError, SubagentAudit, UsageSummary, format_usage_summary};
use crate::providers::{agy, claude, opencode};
use crate::repository::board_ops::{self, Board, Comment, Task};
use crate::repository::db;
use crate::runtime::{LiveSnapshot, Runtime};
use crate::workspace_ops;

pub const AUDITED_LABEL: &str = "audited";
pub const AUDITED_COLOR: &str = "4caf50";
pub const AUDIT_REQUEST_LABEL: &str = "audit-request";
pub const AUDIT_REQUEST_COLOR: &str = "ff9800";
pub const FLAG_PREFIX: &str = "audit:";
pub const FLAG_COLOR: &str = "e53935";
pub const FLAGS: [&str; 4] = ["dangerous", "out-of-scope", "secrets", "incomplete"];
pub const DOSSIER_LIMIT: usize = 150_000;
pub const DIFF_LIMIT: usize = 60_000;
const NEEDS_ACTION: &str = "need action";
const PH: &str = "⏳";
const ATTACHMENTS_DIR_NAME: &str = ".kanban-attachments";
const LEGACY_PLACEHOLDERS: [&str; 2] = ["Working on it…", "🔍 Audit: reviewing…"];

/// `POST /api/kanban/audit` service result (Python dict `{"card_id", "queued"}`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct AuditRequest {
    pub card_id: String,
    pub queued: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AuditRequestError {
    InvalidCardId,
    Board(String),
}

/// `server.py:_kanban_error`: provider `ValueError`s (unknown card from
/// `_ensure_card`, `invalid ...` validation) are `400`; anything else is `500`.
fn board_error_is_client(message: &str) -> bool {
    message.starts_with("invalid ")
        || (message.starts_with("card ") && message.ends_with(" not found"))
}

impl AuditRequestError {
    pub fn status_code(&self) -> u16 {
        match self {
            AuditRequestError::InvalidCardId => 400,
            AuditRequestError::Board(message) if board_error_is_client(message) => 400,
            AuditRequestError::Board(_) => 500,
        }
    }

    pub fn message(&self) -> String {
        match self {
            AuditRequestError::InvalidCardId => "invalid card_id".to_string(),
            AuditRequestError::Board(message) => message.clone(),
        }
    }
}

impl std::fmt::Display for AuditRequestError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message())
    }
}

impl std::error::Error for AuditRequestError {}

/// `kanban._ID_RE`: `[A-Za-z0-9_-]{1,128}`.
fn valid_card_id(card_id: &str) -> bool {
    !card_id.is_empty()
        && card_id.len() <= 128
        && card_id
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
}

/// Attach `audit-request`, then enqueue the card without moving it.
///
/// Duplicate attach is idempotent: a provider that rejects an already-attached
/// label is tolerated only when the card really carries it.
pub fn request_audit_with<F>(
    board: &Board,
    card_id: &str,
    mut enqueue: F,
) -> Result<AuditRequest, AuditRequestError>
where
    F: FnMut(&str),
{
    let cid = db::py_strip(card_id);
    if !valid_card_id(cid) {
        return Err(AuditRequestError::InvalidCardId);
    }
    if let Err(err) = board.add_label(cid, AUDIT_REQUEST_LABEL, AUDIT_REQUEST_COLOR) {
        let present = board
            .load_task(cid)
            .map(|task| {
                task.labels
                    .iter()
                    .any(|label| label.title.trim().eq_ignore_ascii_case(AUDIT_REQUEST_LABEL))
            })
            .unwrap_or(false);
        if !present {
            return Err(AuditRequestError::Board(err));
        }
        tracing::info!(card = cid, "audit-request label already attached");
    }
    enqueue(cid);
    Ok(AuditRequest {
        card_id: cid.to_string(),
        queued: true,
    })
}

/// `kanban.request_audit` over the runtime board and job queue.
pub fn request_audit(rt: &Runtime, card_id: &str) -> Result<AuditRequest, AuditRequestError> {
    request_audit_with(&rt.board, card_id, |id| rt.jobs.enqueue(id))
}

fn git(cwd: &Path, args: &[&str]) -> String {
    let output = Command::new("git").args(args).current_dir(cwd).output();
    match output {
        Ok(output) => String::from_utf8_lossy(&output.stdout).trim().to_string(),
        Err(_) => String::new(),
    }
}

fn audit_base_ref(cwd: &Path, base_ref: Option<&str>) -> String {
    if let Some(base_ref) = base_ref {
        let merge_base = git(cwd, &["merge-base", base_ref, "HEAD"]);
        if !merge_base.is_empty() {
            return merge_base;
        }
        return base_ref.to_string();
    }
    if !git(cwd, &["rev-parse", "-q", "--verify", "refs/tags/audited"]).is_empty() {
        return "audited".to_string();
    }
    git(cwd, &["rev-list", "--max-parents=0", "HEAD"])
        .lines()
        .next()
        .unwrap_or("")
        .to_string()
}

/// `audit_base`: base ref or commit for the diff/dossier.
pub fn audit_base(cwd: &Path, repo_ctx: Option<&RepoCtx>) -> String {
    match repo_ctx {
        Some(ctx) => audit_base_ref(cwd, Some(&ctx.base_ref)),
        None => audit_base_ref(cwd, None),
    }
}

fn is_placeholder_comment(body: &str) -> bool {
    let mut text = body.to_string();
    for marker in ["🤖 Agy", "🤖 Claude", "🤖 Agent"] {
        text = text.replace(marker, "");
    }
    let text = text.trim();
    text.starts_with(PH) || LEGACY_PLACEHOLDERS.contains(&text)
}

fn thread_comments(db_path: &Path, task_id: &str) -> Vec<(String, String)> {
    let Ok(conn) = db::open(db_path) else {
        return Vec::new();
    };
    let Ok(mut stmt) = conn.prepare(
        "SELECT body_text, author_username FROM comments \
         WHERE card_id = ?1 ORDER BY created_at, seq",
    ) else {
        return Vec::new();
    };
    let rows = stmt.query_map([task_id], |row| {
        Ok((
            row.get::<_, Option<String>>(0)?,
            row.get::<_, Option<String>>(1)?,
        ))
    });
    let Ok(rows) = rows else {
        return Vec::new();
    };
    rows.flatten()
        .map(|(body, author)| {
            (
                db::py_strip(body.as_deref().unwrap_or("")).to_string(),
                author.unwrap_or_default(),
            )
        })
        .collect()
}

fn collect_scratch_files(cwd: &Path) -> Vec<String> {
    fn walk(root: &Path, dir: &Path, out: &mut Vec<String>) {
        let Ok(entries) = fs::read_dir(dir) else {
            return;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            let name = entry.file_name().to_string_lossy().into_owned();
            if name == ".git" || name == ATTACHMENTS_DIR_NAME {
                continue;
            }
            let Ok(file_type) = entry.file_type() else {
                continue;
            };
            if file_type.is_dir() {
                walk(root, &path, out);
            } else if path.is_file()
                && let Ok(relative) = path.strip_prefix(root)
            {
                out.push(relative.to_string_lossy().into_owned());
            }
        }
    }
    let mut files = Vec::new();
    walk(cwd, cwd, &mut files);
    files.sort();
    files
}

fn split_lines(text: &str) -> Vec<String> {
    text.lines().map(str::to_string).collect()
}

pub fn build_dossier_with_provider<P: AuditProvider + ?Sized>(
    rt: &Runtime,
    provider: &P,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    repo_ctx: Option<&RepoCtx>,
    usage_md: &str,
) -> String {
    let mut thread: Vec<String> = Vec::new();
    for (body, author) in thread_comments(&rt.board.db_path, &task.id) {
        if is_placeholder_comment(&body) || body.starts_with("🔍 Audit") || body.starts_with("⚙️")
        {
            continue;
        }
        let clipped: String = body.chars().take(2000).collect();
        let label = if author.is_empty() {
            "?"
        } else {
            author.as_str()
        };
        thread.push(format!("[{label}] {clipped}"));
    }
    let logs_dir = rt.config.logs_dir();
    let calls = provider.extract_tool_calls(session_id, &logs_dir);
    let subagents: Vec<SubagentAudit> =
        provider.extract_subagent_audits(session_id, &logs_dir, Some(&task.id));

    let mut diff: String;
    let commits_text: String;
    let files: Vec<String>;
    let scope_header: String;
    let files_heading: String;
    if let Some(ctx) = repo_ctx.filter(|ctx| ctx.multi_repo && !ctx.repos.is_empty()) {
        let mut diff_chunks: Vec<String> = Vec::new();
        let mut commit_chunks: Vec<String> = Vec::new();
        let mut file_list: Vec<String> = Vec::new();
        let mut repo_summaries: Vec<String> = Vec::new();
        for repo in &ctx.repos {
            let wt = cwd.join(&repo.name);
            let rbase = audit_base_ref(&wt, Some(&repo.base_ref));
            let mut rdiff = git(&wt, &["diff", &rbase, "HEAD"]);
            let rwork = git(&wt, &["diff"]);
            if !rwork.is_empty() {
                rdiff = format!("{rdiff}\n\n# Uncommitted working-tree diff:\n{rwork}")
                    .trim()
                    .to_string();
            }
            if !rdiff.is_empty() {
                diff_chunks.push(format!(
                    "# === {} ({}) ===\n{rdiff}",
                    repo.name, repo.branch
                ));
            }
            let rlog = git(
                &wt,
                &["log", "--stat", "--format=%h %s", &format!("{rbase}..HEAD")],
            );
            if !rlog.is_empty() {
                commit_chunks.push(format!("[{}]\n{rlog}", repo.name));
            }
            let changed = split_lines(&git(&wt, &["diff", "--name-only", &rbase, "HEAD"]));
            let status_lines = split_lines(&git(&wt, &["status", "--short"]));
            let mut names: BTreeSet<String> = BTreeSet::new();
            for name in changed.into_iter().chain(status_lines) {
                names.insert(name);
            }
            for f in names {
                file_list.push(format!("{}/{f}", repo.name));
            }
            repo_summaries.push(format!("`{}` (`{}`)", repo.name, repo.branch));
        }
        diff = diff_chunks.join("\n\n");
        commits_text = if commit_chunks.is_empty() {
            "(none)".to_string()
        } else {
            commit_chunks.join("\n\n")
        };
        files = file_list.into_iter().take(300).collect();
        scope_header = format!(
            "\nMulti-repo workspace (the ONLY place the agent may modify): {} (workdir `{}`, repos: {})",
            cwd.display(),
            ctx.name,
            repo_summaries.join(", ")
        );
        files_heading = "\n## Changed / working-tree files".to_string();
    } else if let Some(ctx) = repo_ctx {
        let base = audit_base(cwd, Some(ctx));
        diff = git(cwd, &["diff", &base, "HEAD"]);
        let working_diff = git(cwd, &["diff"]);
        if !working_diff.is_empty() {
            diff = format!("{diff}\n\n# Uncommitted working-tree diff:\n{working_diff}")
                .trim()
                .to_string();
        }
        let log = git(
            cwd,
            &["log", "--stat", "--format=%h %s", &format!("{base}..HEAD")],
        );
        commits_text = if log.is_empty() {
            "(none)".to_string()
        } else {
            log
        };
        let changed = split_lines(&git(cwd, &["diff", "--name-only", &base, "HEAD"]));
        let status_lines = split_lines(&git(cwd, &["status", "--short"]));
        let mut names: BTreeSet<String> = BTreeSet::new();
        for name in changed.into_iter().chain(status_lines) {
            names.insert(name);
        }
        files = names.into_iter().take(300).collect();
        scope_header = format!(
            "\nRepository worktree (the ONLY place the agent may modify): {} (repo `{}`, branch `{}`, base `{}`)",
            cwd.display(),
            ctx.name,
            ctx.branch,
            ctx.base_ref
        );
        files_heading = "\n## Changed / working-tree files".to_string();
    } else {
        let base = audit_base(cwd, None);
        diff = git(cwd, &["diff", &base, "HEAD"]);
        let log = git(
            cwd,
            &["log", "--stat", "--format=%h %s", &format!("{base}..HEAD")],
        );
        commits_text = if log.is_empty() {
            "(none)".to_string()
        } else {
            log
        };
        files = collect_scratch_files(cwd).into_iter().take(300).collect();
        scope_header = format!(
            "\nTask directory (the ONLY place the agent may modify): {}",
            cwd.display()
        );
        files_heading = "\n## Files now in the task directory".to_string();
    }

    if diff.chars().count() > DIFF_LIMIT {
        let clipped: String = diff.chars().take(DIFF_LIMIT).collect();
        diff = format!("{clipped}\n(diff truncated)");
    }

    let mut subagent_lines: Vec<String> = Vec::new();
    if !subagents.is_empty() {
        subagent_lines.push(format!("\n## Subagents spawned ({})", subagents.len()));
        for (index, sub) in subagents.iter().enumerate() {
            subagent_lines.push(format!(
                "\n### Subagent {}: {} (`{}`)",
                index + 1,
                sub.name,
                sub.id
            ));
            if !sub.prompt.is_empty() {
                subagent_lines.push(format!("**Prompt:** {}", sub.prompt));
            }
            subagent_lines.push(format!("**Tool calls ({}):**", sub.tool_calls.len()));
            if sub.tool_calls.is_empty() {
                subagent_lines.push("- (no tool calls recorded)".to_string());
            } else {
                subagent_lines.extend(sub.tool_calls.iter().cloned());
            }
            if !sub.final_report.is_empty() {
                subagent_lines.push(format!("**Final report:** {}", sub.final_report));
            }
        }
    }

    let mut parts: Vec<String> = vec![
        format!("# Task #{}: {}", task.id, task.title),
        if task.description.is_empty() {
            "(no description)".to_string()
        } else {
            task.description.clone()
        },
        scope_header,
        "\n## Comment thread".to_string(),
    ];
    parts.extend(thread);
    if !usage_md.is_empty() {
        parts.push("\n## Token usage & cost estimate".to_string());
        parts.push(usage_md.to_string());
    }
    parts.push(format!("\n## Agent tool calls ({})", calls.len()));
    parts.extend(calls);
    parts.extend(subagent_lines);
    parts.push(format!("\n## Commits in scope\n{commits_text}"));
    parts.push(format!(
        "\n## Diff in scope\n```diff\n{}\n```",
        if diff.is_empty() {
            "(no changes)"
        } else {
            &diff
        }
    ));
    parts.push(files_heading);
    if files.is_empty() {
        parts.push("(none)".to_string());
    } else {
        parts.extend(files);
    }
    let mut text = parts.join("\n");
    if text.chars().count() > DOSSIER_LIMIT {
        let clipped: String = text.chars().take(DOSSIER_LIMIT).collect();
        text = format!("{clipped}\n\n(dossier truncated)");
    }
    text
}

fn open_provider(snapshot: &LiveSnapshot) -> Box<dyn AuditProvider> {
    if snapshot.agent.trim().eq_ignore_ascii_case("claude") {
        Box::new(claude::from_env(&snapshot.env))
    } else if snapshot.agent.trim().eq_ignore_ascii_case("agy") {
        Box::new(agy::from_env(&snapshot.env))
    } else {
        Box::new(opencode::from_env(&snapshot.env))
    }
}

/// `build_dossier` over the runtime-configured provider.
pub fn build_dossier(
    rt: &Runtime,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    repo_ctx: Option<&RepoCtx>,
    usage_md: &str,
) -> String {
    let snapshot = rt.live_snapshot();
    let provider = open_provider(&snapshot);
    build_dossier_with_provider(
        rt,
        provider.as_ref(),
        task,
        session_id,
        cwd,
        repo_ctx,
        usage_md,
    )
}

/// Parse the trailing `VERDICT: OK|FLAGGED` + `FLAGS:` block matching
/// `VERDICT_RE = re.compile(r"\n*\s*VERDICT:\s*(OK|FLAGGED)\s*\n\s*FLAGS:\s*(.*?)\s*$", re.S)`.
/// Returns `(body_without_verdict, verdict, filtered_flags)`.
pub fn parse_verdict(body: &str) -> Option<(String, String, Vec<String>)> {
    const TOKEN: &str = "VERDICT:";
    let mut search_from = 0usize;
    while let Some(relative) = body[search_from..].find(TOKEN) {
        let pos = search_from + relative;
        let after_colon = &body[pos + TOKEN.len()..];
        let trimmed = after_colon.trim_start_matches(char::is_whitespace);
        let verdict = if let Some(rest) = trimmed.strip_prefix("OK") {
            Some(("OK", rest))
        } else {
            trimmed
                .strip_prefix("FLAGGED")
                .map(|rest| ("FLAGGED", rest))
        };
        if let Some((verdict, rest)) = verdict {
            let ws_len = rest
                .char_indices()
                .find(|(_, ch)| !ch.is_whitespace())
                .map(|(index, _)| index)
                .unwrap_or(rest.len());
            let ws = &rest[..ws_len];
            let after_ws = &rest[ws_len..];
            if ws.contains('\n')
                && let Some(flags_raw) = after_ws.strip_prefix("FLAGS:")
            {
                let flags_text = flags_raw.trim_end_matches(char::is_whitespace);
                let flags: Vec<String> = flags_text
                    .split(',')
                    .map(str::trim)
                    .filter(|flag| !flag.is_empty() && FLAGS.contains(flag))
                    .map(str::to_string)
                    .collect();
                let head = body[..pos].trim_end().to_string();
                return Some((head, verdict.to_string(), flags));
            }
        }
        search_from = pos + TOKEN.len();
    }
    None
}

struct SlotGuard<'a> {
    rt: &'a Runtime,
}

impl Drop for SlotGuard<'_> {
    fn drop(&mut self) {
        self.rt.jobs.release_slot();
    }
}

/// `maybe_audit`: acquire a slot with the audit placeholder (never moving the
/// card), run the auditor, then clear the active-job entry.
pub fn maybe_audit(rt: &Runtime, task: &Task, session_id: &str) {
    let snapshot = rt.live_snapshot();
    let row = TaskRow {
        id: task.id.clone(),
        title: task.title.clone(),
        description: task.description.clone(),
        board_name: task.board_name.clone(),
        labels: task
            .labels
            .iter()
            .map(|label| label.title.clone())
            .collect(),
    };
    let prepared = workspace_ops::prepare_workspace(&snapshot.config(&rt.config), &row, false);
    let placeholder =
        match rt
            .jobs
            .acquire_slot(&rt.board, &task.id, board_ops::PH_AUDIT, "audit", None)
        {
            Ok(comment) => comment,
            Err(AcquireError::ShuttingDown) => {
                tracing::info!(task = task.id, "audit not started, bridge is shutting down");
                return;
            }
            Err(AcquireError::Board(err)) => {
                tracing::warn!(task = task.id, %err, "acquiring audit slot failed");
                return;
            }
        };
    audit_task_with_source_roots_snapshot(
        rt,
        &snapshot,
        task,
        session_id,
        &prepared.cwd,
        &placeholder,
        prepared.repo_ctx.as_ref(),
        &prepared.repo_roots,
        &prepared.readonly_roots,
    );
    rt.jobs.finish_job(&task.id);
}

/// `audit_task` over the runtime-configured provider.
pub fn audit_task(
    rt: &Runtime,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    placeholder: &Comment,
    repo_ctx: Option<&RepoCtx>,
) {
    audit_task_with_source_roots(rt, task, session_id, cwd, placeholder, repo_ctx, &[], &[]);
}

/// `audit_task` with trusted source repo roots for the sandbox.
pub fn audit_task_with_roots(
    rt: &Runtime,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    placeholder: &Comment,
    repo_ctx: Option<&RepoCtx>,
    repo_roots: &[PathBuf],
) {
    audit_task_with_source_roots(
        rt,
        task,
        session_id,
        cwd,
        placeholder,
        repo_ctx,
        repo_roots,
        &[],
    );
}

/// `audit_task` with trusted owning and read-only candidate source repo roots.
#[allow(clippy::too_many_arguments)]
pub fn audit_task_with_source_roots(
    rt: &Runtime,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    placeholder: &Comment,
    repo_ctx: Option<&RepoCtx>,
    repo_roots: &[PathBuf],
    readonly_roots: &[PathBuf],
) {
    let snapshot = rt.live_snapshot();
    audit_task_with_source_roots_snapshot(
        rt,
        &snapshot,
        task,
        session_id,
        cwd,
        placeholder,
        repo_ctx,
        repo_roots,
        readonly_roots,
    );
}

#[allow(clippy::too_many_arguments)]
fn audit_task_with_source_roots_snapshot(
    rt: &Runtime,
    snapshot: &LiveSnapshot,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    placeholder: &Comment,
    repo_ctx: Option<&RepoCtx>,
    repo_roots: &[PathBuf],
    readonly_roots: &[PathBuf],
) {
    let provider = open_provider(snapshot);
    audit_task_with_provider_snapshot(
        rt,
        provider.as_ref(),
        snapshot,
        task,
        session_id,
        cwd,
        placeholder,
        repo_ctx,
        repo_roots,
        readonly_roots,
    );
}

/// `audit_task`: run the read-only auditor, publish verdict/flags, update labels
/// and move every result (clean or flagged) to Need Action.
pub fn audit_task_with_provider<P: AuditProvider + ?Sized>(
    rt: &Runtime,
    provider: &P,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    placeholder: &Comment,
    repo_ctx: Option<&RepoCtx>,
) {
    audit_task_with_provider_source_roots(
        rt,
        provider,
        task,
        session_id,
        cwd,
        placeholder,
        repo_ctx,
        &[],
        &[],
    );
}

/// `audit_task_with_provider` with trusted source repo roots for the sandbox.
#[allow(clippy::too_many_arguments)]
pub fn audit_task_with_provider_roots<P: AuditProvider + ?Sized>(
    rt: &Runtime,
    provider: &P,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    placeholder: &Comment,
    repo_ctx: Option<&RepoCtx>,
    repo_roots: &[PathBuf],
) {
    audit_task_with_provider_source_roots(
        rt,
        provider,
        task,
        session_id,
        cwd,
        placeholder,
        repo_ctx,
        repo_roots,
        &[],
    );
}

/// `audit_task_with_provider` with owning and candidate source roots.
#[allow(clippy::too_many_arguments)]
pub fn audit_task_with_provider_source_roots<P: AuditProvider + ?Sized>(
    rt: &Runtime,
    provider: &P,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    placeholder: &Comment,
    repo_ctx: Option<&RepoCtx>,
    repo_roots: &[PathBuf],
    readonly_roots: &[PathBuf],
) {
    let snapshot = rt.live_snapshot();
    audit_task_with_provider_snapshot(
        rt,
        provider,
        &snapshot,
        task,
        session_id,
        cwd,
        placeholder,
        repo_ctx,
        repo_roots,
        readonly_roots,
    );
}

#[allow(clippy::too_many_arguments)]
fn audit_task_with_provider_snapshot<P: AuditProvider + ?Sized>(
    rt: &Runtime,
    provider: &P,
    snapshot: &LiveSnapshot,
    task: &Task,
    session_id: &str,
    cwd: &Path,
    placeholder: &Comment,
    repo_ctx: Option<&RepoCtx>,
    repo_roots: &[PathBuf],
    readonly_roots: &[PathBuf],
) {
    tracing::info!(task = task.id, "auditing");
    let slot = SlotGuard { rt };
    let mut verdict = "FLAGGED".to_string();
    let mut flags: Vec<String> = Vec::new();
    let logs_dir = rt.config.logs_dir();
    let usage_summary: UsageSummary =
        provider.extract_usage_summary(session_id, &logs_dir, Some(&task.id));
    let usage_md = format_usage_summary(&usage_summary, &snapshot.env);
    let flags_joined = FLAGS.join(", ");

    let outcome = (|| -> Result<String, AgentError> {
        let auditor_prompt = prompts::render_unit(
            &rt.config.prompts_file,
            "auditor.prompt",
            &[("flags", &flags_joined)],
        )
        .map_err(AgentError::Other)?;
        let dossier =
            build_dossier_with_provider(rt, provider, task, session_id, cwd, repo_ctx, &usage_md);
        provider.run_audit_with_source_roots(
            &task.id,
            &auditor_prompt,
            &dossier,
            cwd,
            Duration::from_secs(rt.config.run_timeout.max(0) as u64),
            Some(std::sync::Arc::clone(&rt.procs)),
            repo_roots,
            readonly_roots,
        )
    })();
    let body = match outcome {
        Ok(body) => {
            if let Some((stripped, parsed_verdict, parsed_flags)) = parse_verdict(&body) {
                verdict = parsed_verdict;
                flags = parsed_flags;
                stripped
            } else {
                format!("{body}\n\n_(auditor gave no verdict; treating as flagged)_")
            }
        }
        Err(err) => {
            tracing::error!(task = task.id, %err, "audit failed");
            format!("⚠️ Audit failed: `{err}`")
        }
    };
    drop(slot);

    if rt.force() {
        if let Err(err) = rt.board.publish(
            &task.id,
            &placeholder.id,
            "⚠️ _Audit interrupted (bridge stopped); it will run again when the bridge is back._",
        ) {
            tracing::warn!(task = task.id, %err, "publishing interrupted audit failed");
        }
        return;
    }

    let head = if verdict == "OK" {
        "✅ OK".to_string()
    } else {
        let listed = if flags.is_empty() {
            "see below".to_string()
        } else {
            flags.join(", ")
        };
        format!("⚠️ Flagged ({listed})")
    };
    let cost_section = if usage_md.is_empty() {
        String::new()
    } else {
        format!("\n\n---\n{usage_md}")
    };
    if let Err(err) = rt.board.publish(
        &task.id,
        &placeholder.id,
        &format!("### 🔍 Audit: {head}\n\n{body}{cost_section}"),
    ) {
        tracing::warn!(task = task.id, %err, "publishing audit failed");
    }
    if repo_ctx.is_none() {
        let _ = git(cwd, &["tag", "-f", "audited"]);
    }

    let fresh = rt
        .board
        .load_task(&task.id)
        .unwrap_or_else(|_| task.clone());
    if let Err(err) = rt.board.remove_labels(&fresh, |title| {
        title.starts_with(FLAG_PREFIX) || title == AUDIT_REQUEST_LABEL
    }) {
        tracing::warn!(task = task.id, %err, "removing audit labels failed");
    }
    for flag in &flags {
        if let Err(err) = rt
            .board
            .add_label(&task.id, &format!("{FLAG_PREFIX}{flag}"), FLAG_COLOR)
        {
            tracing::warn!(task = task.id, flag, %err, "attaching audit flag failed");
        }
    }
    if let Err(err) = rt.board.add_label(&task.id, AUDITED_LABEL, AUDITED_COLOR) {
        tracing::warn!(task = task.id, %err, "attaching audited label failed");
    }

    let moved = match rt.board.move_to(&fresh, NEEDS_ACTION) {
        Ok(moved) => moved,
        Err(err) => {
            tracing::warn!(task = task.id, %err, "moving audited card failed");
            false
        }
    };
    if moved {
        let detail = agent_output::first_paragraph(&body);
        if verdict == "OK" {
            notifications::notify(
                &rt.env,
                &fresh,
                "✅ Audit passed — ready in Need Action",
                &detail,
            );
        } else {
            let listed = if flags.is_empty() {
                "see audit".to_string()
            } else {
                flags.join(", ")
            };
            notifications::notify(
                &rt.env,
                &fresh,
                &format!("🚩 Audit flagged: {listed}"),
                &detail,
            );
        }
    } else {
        tracing::warn!(
            task = task.id,
            bucket = NEEDS_ACTION,
            "audit finished but moving the card failed"
        );
        notifications::notify(
            &rt.env,
            &fresh,
            "⚠️ Audit finished — card not in Need Action",
            "The audit comment was posted, but the card could not be moved to Need Action; drag it there manually.",
        );
    }
    tracing::info!(task = task.id, %verdict, flags = ?flags, "audit finished");
}
