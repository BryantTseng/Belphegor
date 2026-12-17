//! `GET /api/prompts/preview` payload: mirrors `belphegor/prompt_build.py::preview_prompts`
//! (plus `system_prompt`, `build_task_prompt`, and `subagent_tool_hint`).

use std::path::Path;

use serde::Serialize;

use crate::config::Config;
use crate::journal::{self, Journal};
use crate::pr_links;
use crate::preview_support::{self, CommentRow, RepoCtx, TaskRow, WorkspacePreview};
use crate::prompts;
use crate::session_rotation;
use crate::tools;

const SYNTHETIC_WARNING: &str = "Synthetic example task: plan-first is off, orchestrator is on, and no card/board lookups were made.";
const NEW_SESSION_WARNING: &str = "Preview shows a new-session prompt; resume runs receive only new pending comments. Inbound attachments and container workdir mapping are not included.";
const ATTACHMENTS_DIR_NAME: &str = ".kanban-attachments";
pub(crate) const STEER_HEADER: &str = "⏹ The user interrupted the previous turn to say:";
pub(crate) const STEER_FOOTER: &str = "Treat this as the current instruction and re-validate your last step if it was cut off mid-tool-call.";
const APPROVED_PLAN_LIMIT: usize = 8000;
const PLAN_APPROVED_TRANSITION: &str = "## Phase transition: plan approved\nPLAN-FIRST / SPEC-ONLY mode is no longer active. The user approved the plan/spec; execute it directly: implement, verify, and report per the implement-mode contract. Do not re-research the codebase or restart planning; do targeted read-only lookups only if a file changed or a concrete detail is missing.";

fn strip_openui_fences(text: &str) -> String {
    let mut out: Vec<&str> = Vec::new();
    let mut in_openui = false;
    for line in text.lines() {
        let trimmed = line.trim_start();
        if in_openui {
            if trimmed.starts_with("```") {
                in_openui = false;
            }
            continue;
        }
        if trimmed.starts_with("```openui") {
            in_openui = true;
            continue;
        }
        out.push(line);
    }
    out.join("\n").trim().to_string()
}

/// Capped approved-plan markdown block, omitting ````openui`` fences.
pub(crate) fn approved_plan_block(plan: &str) -> String {
    let cleaned = strip_openui_fences(plan);
    if cleaned.is_empty() {
        return String::new();
    }
    let truncated = cleaned.chars().count() > APPROVED_PLAN_LIMIT;
    let body: String = cleaned.chars().take(APPROVED_PLAN_LIMIT).collect();
    let suffix = if truncated {
        "\n\n_(plan truncated)_"
    } else {
        ""
    };
    format!(
        "## Approved plan (implementation spec)\nThe user approved this plan. Execute it directly as the implementation spec instead of re-researching the codebase from scratch; do targeted lookups only when a concrete file changed or a detail is missing.\n\n{body}{suffix}"
    )
}

/// Render queued interrupt-with-message text as a prompt preamble.
pub(crate) fn steer_block(steer: &[String]) -> String {
    let mut lines: Vec<String> = Vec::new();
    for raw in steer {
        for line in raw.split('\n') {
            let text = line.trim();
            if !text.is_empty() {
                lines.push(format!("- {text}"));
            }
        }
    }
    if lines.is_empty() {
        return String::new();
    }
    let mut parts = vec![STEER_HEADER.to_string()];
    parts.extend(lines);
    parts.push(STEER_FOOTER.to_string());
    parts.join("\n")
}

/// Response body in Python's insertion-key order.
#[derive(Serialize)]
pub struct PreviewResponse {
    pub system_prompt: String,
    pub task_prompt: String,
    pub card_extra: String,
    pub provider: String,
    pub wrapped_prompt: String,
    pub card_id: String,
    pub card_title: String,
    pub warning: Option<String>,
}

/// `prompt_build.subagent_tool_hint` (`prompt_build.py:20-33`).
pub fn subagent_tool_hint(agent_name: &str) -> String {
    match agent_name.trim().to_lowercase().as_str() {
        "claude" => "the `Agent` tool (issue independent `Agent` calls together to run children in parallel; use the read-only `reviewer` subagent for review)".to_string(),
        "opencode" => "the `subagent` tool (issue multiple `subagent` calls in one message to run children in parallel; use the read-only `reviewer` subagent for review; `general` / `explore` for implementation and research; `subagent` calls return immediately while children run in the background — keep the turn alive with one blocking shell `sleep` call per wait round (e.g. `sleep 15`), not repeated `date`/status polling, and resume as soon as `<background-result>` arrives)".to_string(),
        "agy" => "the `invoke_subagent` tool (issue independent `invoke_subagent` calls together to run children in parallel; use `define_subagent` to define a read-only `reviewer` subagent if needed, and `research` / `self` for exploration and implementation)".to_string(),
        _ => "your provider's subagent/task tool".to_string(),
    }
}

/// Agy's `invoke_subagent` Model field accepts native tiers (`inherit`, `flash_lite`, `flash`, `pro`),
/// not exact model slugs; `flash` maps to Gemini 4 Hydrogen (high).
// shortcut: emits agy's `flash` tier for non-Neon worker/reviewer models; switch to exact slugs once agy accepts them.
fn agy_subagent_tier(model: &str) -> Option<&'static str> {
    let base = model
        .split('#')
        .next()
        .unwrap_or(model)
        .trim()
        .to_ascii_lowercase();
    if base.is_empty() || base == "inherit" || base.contains("neon") {
        return None;
    }
    if base.contains("lite") {
        return Some("flash_lite");
    }
    Some("flash")
}

fn agy_subagent_model_hint(worker: Option<&str>, reviewer: Option<&str>) -> Option<String> {
    let worker_tier = worker.and_then(agy_subagent_tier);
    let reviewer_tier = reviewer.and_then(agy_subagent_tier);
    match (worker_tier, reviewer_tier) {
        (None, None) => None,
        (Some(w), Some(r)) if w == r => Some(format!(
            "**Subagent model:** pass `Model=\"{w}\"` on every `invoke_subagent` call so worker and reviewer subagents run on agy's `{w}` tier instead of inheriting the orchestrator model."
        )),
        (worker_tier, reviewer_tier) => {
            let mut pieces = Vec::new();
            if let Some(w) = worker_tier {
                pieces.push(format!(
                    "worker/research/self subagents use `Model=\"{w}\"`"
                ));
            }
            if let Some(r) = reviewer_tier {
                pieces.push(format!("the reviewer subagent uses `Model=\"{r}\"`"));
            }
            Some(format!(
                "**Subagent model:** on `invoke_subagent` calls, {}.",
                pieces.join("; ")
            ))
        }
    }
}

/// `task_model.pending_user_comments` (`task_model.py:69-78`).
fn pending_user_comments(comments: &[CommentRow]) -> Vec<String> {
    let mut pending = Vec::new();
    for comment in comments.iter().rev() {
        if comment.is_bot {
            break;
        }
        let text = comment.body_text.trim();
        if !text.is_empty() {
            pending.push(text.to_string());
        }
    }
    pending.reverse();
    pending
}

/// `task_model.granted_access` (`task_model.py:277-278`).
fn granted_access(task: &TaskRow) -> Vec<String> {
    task.labels
        .iter()
        .filter_map(|label| label.strip_prefix("access:").map(str::to_string))
        .collect()
}

fn handoff_scalar_text(value: Option<&serde_json::Value>) -> String {
    match value {
        None | Some(serde_json::Value::Null) => String::new(),
        Some(serde_json::Value::String(text)) => text.clone(),
        Some(other) => other.to_string(),
    }
}

/// `prompt_build.handoff_block` (`prompt_build.py:61-148`): concise
/// new-session handoff after a context-budget rotation (or `""`).
pub(crate) fn handoff_block(config: &Config, task: &TaskRow) -> String {
    let Some(handoff) = session_rotation::load_handoff(&config.state_root, &task.id) else {
        return String::new();
    };
    let old_sid = handoff_scalar_text(handoff.get("old_session_id"))
        .trim()
        .to_string();
    let raw_provider = handoff_scalar_text(handoff.get("provider"))
        .trim()
        .to_string();
    let provider = if raw_provider.is_empty() {
        config.agent.trim().to_string()
    } else {
        raw_provider
    };
    let tokens_text = match handoff.get("context_tokens") {
        None | Some(serde_json::Value::Null) => "unknown".to_string(),
        Some(value) => handoff_scalar_text(Some(value)),
    };

    let mut lines: Vec<String> = Vec::new();
    let repos: Vec<String> = crate::preview_support::resolve_workdir(config, task)
        .ok()
        .flatten()
        .map(|(_, repos)| repos.into_iter().map(|(name, _)| name).collect())
        .unwrap_or_default();
    if !repos.is_empty() {
        lines.push(format!("- Repository: {}", repos.join(", ")));
    }
    let journal = Journal::new(config.state_root.clone(), config.run_timeout as f64);
    for (index, run) in journal.list_runs(&task.id).iter().take(2).enumerate() {
        let status_raw = run
            .get("status")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("")
            .trim();
        let status = if status_raw.is_empty() {
            "unknown"
        } else {
            status_raw
        };
        let kind = run
            .get("kind")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("")
            .trim();
        let summary_raw = run
            .get("summary")
            .filter(|value| !value.is_null())
            .filter(|value| !handoff_scalar_text(Some(value)).trim().is_empty())
            .or_else(|| run.get("label").filter(|value| !value.is_null()));
        let summary = journal::clean_run_label(&handoff_scalar_text(summary_raw), 120);
        let footer_raw = run
            .get("git_footer")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("")
            .trim();
        let footer: String = footer_raw.chars().take(200).collect();
        let mut bits = vec![format!(
            "- {} run: status `{status}`",
            if index == 0 { "Last" } else { "Earlier" }
        )];
        if !kind.is_empty() {
            bits.push(format!("kind `{kind}`"));
        }
        if !summary.is_empty() {
            bits.push(summary);
        }
        if !footer.is_empty() {
            bits.push(footer);
        }
        lines.push(bits.join(" · "));
    }
    let reports_dir = config.state_root.join("reports");
    let mut pr_texts: Vec<String> = Vec::new();
    for link in pr_links::load_pr_links(&reports_dir, &task.id)
        .iter()
        .take(3)
    {
        let url = link
            .get("url")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("")
            .trim();
        if url.is_empty() {
            continue;
        }
        let state = link
            .get("state")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("")
            .trim();
        pr_texts.push(if state.is_empty() {
            url.to_string()
        } else {
            format!("{url} ({state})")
        });
    }
    if !pr_texts.is_empty() {
        lines.push(format!("- Pull requests: {}", pr_texts.join("; ")));
    }
    let mut state_text = lines.join("\n");
    if !state_text.is_empty() {
        state_text.push('\n');
    }
    let transcript = if old_sid.is_empty() {
        "(unknown)".to_string()
    } else {
        config
            .logs_dir()
            .join(format!("{old_sid}.jsonl"))
            .display()
            .to_string()
    };
    let old_sid_text = if old_sid.is_empty() {
        "(unknown)"
    } else {
        old_sid.as_str()
    };
    let provider_text = if provider.is_empty() {
        "unknown"
    } else {
        provider.as_str()
    };
    let block = match prompts::render_unit(
        &config.prompts_file,
        "task.handoff",
        &[
            ("old_session_id", old_sid_text),
            ("provider", provider_text),
            ("context_tokens", tokens_text.as_str()),
            ("state_lines", state_text.as_str()),
            ("transcript_path", transcript.as_str()),
        ],
    ) {
        Ok(block) => block.trim().to_string(),
        Err(_) => return String::new(),
    };
    if block.chars().count() > 2000 {
        let truncated: String = block.chars().take(1997).collect();
        format!("{}...", truncated.trim_end())
    } else {
        block
    }
}

/// `prompt_build.build_task_prompt` (`prompt_build.py:150-180`), including
/// resume, handoff and steering-block support.
pub(crate) fn build_task_prompt(
    config: &Config,
    task: &TaskRow,
    pending: &[String],
    resume: bool,
    steer: Option<&[String]>,
    approved_plan: Option<&str>,
    plan_approved: bool,
) -> Result<String, String> {
    let prompts_file = config.prompts_file.as_path();
    let header = if resume {
        String::new()
    } else {
        prompts::render_unit(
            prompts_file,
            "task.header",
            &[
                ("title", task.title.as_str()),
                ("description", task.description.as_str()),
            ],
        )?
        .trim()
        .to_string()
    };
    let comments = if pending.is_empty() {
        String::new()
    } else {
        let joined = pending.join("\n\n");
        prompts::render_unit(
            prompts_file,
            "task.comments",
            &[("comments", joined.as_str())],
        )?
    };
    let steering = steer.map(steer_block).unwrap_or_default();
    let handoff = if resume {
        String::new()
    } else {
        handoff_block(config, task)
    };
    let plan = if resume {
        String::new()
    } else {
        approved_plan.map(approved_plan_block).unwrap_or_default()
    };
    let transition = if resume && plan_approved {
        PLAN_APPROVED_TRANSITION.to_string()
    } else {
        String::new()
    };
    let parts: Vec<&str> = if resume {
        [transition.as_str(), steering.as_str(), comments.as_str()]
            .into_iter()
            .filter(|part| !part.is_empty())
            .collect()
    } else {
        [
            header.as_str(),
            handoff.as_str(),
            plan.as_str(),
            steering.as_str(),
            comments.as_str(),
        ]
        .into_iter()
        .filter(|part| !part.is_empty())
        .collect()
    };
    Ok(parts.join("\n\n"))
}

fn location_line(ctx: &RepoCtx, view_cwd: &str, source_workdir: Option<&Path>) -> String {
    if ctx.multi_repo {
        let sub_desc = ctx
            .repos
            .iter()
            .map(|r| {
                format!(
                    "`{}` (branch `{}`, base `{}`)",
                    r.name, r.branch, r.base_ref
                )
            })
            .collect::<Vec<_>>()
            .join(", ");
        let source_note = if ctx.mode == "worktree" {
            source_workdir
                .map(|path| {
                    format!(
                        "Source repositories are read-only; only the worktrees listed above may be modified, and unselected sibling repository contents under the source workdir `{}` may be inaccessible. ",
                        path.display()
                    )
                })
                .unwrap_or_default()
        } else {
            String::new()
        };
        format!(
            "You are working inside multi-repo workspace `{}` at `{view_cwd}` containing `{}` repositories: {sub_desc}. Make commits inside each modified repository subdirectory rather than the parent folder. {source_note}",
            ctx.name,
            ctx.repos.len()
        )
    } else {
        format!(
            "You are working inside an isolated `git worktree` of repository `{}` at `{view_cwd}` on feature branch `{}` (branched from `{}`). ",
            ctx.name, ctx.branch, ctx.base_ref
        )
    }
}

/// `prompt_build.system_prompt` (`prompt_build.py:90-209`) for a new preview session.
pub(crate) fn system_prompt(
    config: &Config,
    task: &TaskRow,
    granted: &[String],
    workspace: &WorkspacePreview,
    plan_only: bool,
    _resume: bool,
    source_workdir: Option<&Path>,
) -> Result<String, String> {
    let prompts_file = config.prompts_file.as_path();
    let view_cwd = workspace.cwd.display().to_string();
    let mut parts: Vec<String> = vec![prompts::render_unit(
        prompts_file,
        "system.identity",
        &[("task_id", task.id.as_str())],
    )?];

    if let Some(repo_ctx) = &workspace.repo_ctx {
        let unselected_multi = repo_ctx.multi_repo && repo_ctx.repos.is_empty();
        let loc_line = if unselected_multi {
            let available: Vec<String> = preview_support::resolve_workdir(config, task)
                .ok()
                .flatten()
                .map(|(_, repos)| repos.into_iter().map(|(name, _)| name).collect())
                .unwrap_or_default();
            let source_note = source_workdir
                .map(|path| format!("Source workdir: `{}` (read-only). ", path.display()))
                .unwrap_or_default();
            let repos_note = if available.is_empty() {
                "Available repositories could not be determined. ".to_string()
            } else {
                format!("Available repositories: {}. ", available.join(", "))
            };
            if plan_only {
                format!(
                    "You are in a **read-only planning workspace** for multi-repo workdir `{}` at `{view_cwd}`. NO worktrees or branches have been created yet. {source_note}{repos_note}Do NOT modify any source repository. Before `STATUS:`, emit exactly one `REPOS: a, b` line listing only the repositories you plan to change; worktrees and branches will be created only for those repositories on implementation. ",
                    repo_ctx.name
                )
            } else {
                format!(
                    "You are in multi-repo workdir `{}` at `{view_cwd}`, but no repositories are selected or worked on yet (no worktrees or branches). {source_note}{repos_note}Do NOT modify any files. Reply with exactly one `REPOS: a, b` line listing the repositories to change and end with `STATUS: NEEDS_INPUT`; worktrees will be created only for those repositories on the next run. ",
                    repo_ctx.name
                )
            }
        } else {
            location_line(repo_ctx, &view_cwd, source_workdir)
        };
        if unselected_multi && !plan_only {
            // No worktrees exist yet: avoid the workspace rules that tell the agent to edit and commit.
            parts.push(loc_line);
        } else {
            let mut repo_part = prompts::render_unit(
                prompts_file,
                "system.workspace",
                &[("location", loc_line.as_str())],
            )?;
            let summary = if plan_only {
                prompts::render_unit(prompts_file, "system.plan_summary", &[])?
            } else {
                prompts::render_unit(prompts_file, "system.repo_summary", &[])?
            };
            repo_part.push('\n');
            repo_part.push_str(&summary);
            parts.push(repo_part);
        }
    } else {
        parts.push(prompts::render_unit(
            prompts_file,
            "system.standalone",
            &[("view_cwd", view_cwd.as_str())],
        )?);
    }

    let timeout_minutes = (config.run_timeout / 60).max(1);
    let timeout_text = timeout_minutes.to_string();
    let turns_note = if config.agent == "claude" {
        " and at most 100 agent turns"
    } else {
        ""
    };
    let phase_limits = if plan_only {
        "Plan investigation is time-boxed: stop once you can name the entry point, the affected files, and the verification commands — do not spend a whole run gathering context. "
    } else {
        ""
    };
    parts.push(prompts::render_unit(
        prompts_file,
        "system.limits",
        &[
            ("timeout_minutes", timeout_text.as_str()),
            ("turns_note", turns_note),
            ("phase_limits", phase_limits),
        ],
    )?);

    parts.push(prompts::render_unit(prompts_file, "system.questions", &[])?);

    if plan_only {
        parts.push(prompts::render_unit(
            prompts_file,
            "system.plan_first",
            &[],
        )?);
        parts.push(prompts::render_unit(
            prompts_file,
            "system.branch_naming",
            &[],
        )?);
    }

    let hint = subagent_tool_hint(&config.agent);
    let phase_guidance = if plan_only {
        "Plan-first is active. Decide whether to explore directly or delegate to read-only research subagents based on scope and complexity: handle focused/trivial lookups and simple questions directly, and delegate broad or multi-area research when parallel exploration or context isolation helps. Keep delegation shallow; avoid nested subagents."
    } else {
        "The plan is approved: execute it directly or delegate based on scope and complexity; only do targeted read-only lookups if a file changed or a concrete detail is missing — do not re-research the codebase or restart planning. Keep delegation shallow; avoid nested subagents."
    };
    let mut orchestrator = prompts::render_unit(
        prompts_file,
        "system.orchestrator",
        &[
            ("subagent_hint", hint.as_str()),
            ("phase_guidance", phase_guidance),
        ],
    )?;
    if config.agent.trim().eq_ignore_ascii_case("agy")
        && let Some(model_hint) = agy_subagent_model_hint(
            config.worker_model.as_deref(),
            config.reviewer_model.as_deref(),
        )
    {
        orchestrator.push_str("\n\n");
        orchestrator.push_str(&model_hint);
    }
    parts.push(orchestrator);

    parts.push(prompts::render_unit(prompts_file, "system.skills", &[])?);

    let granted_text = granted.join(", ");
    let granted_value = if granted_text.is_empty() {
        "none"
    } else {
        granted_text.as_str()
    };
    let granted_text = prompts::render_unit(
        prompts_file,
        "system.access_granted",
        &[("granted", granted_value)],
    )?;
    let tools = tools::available_access_tool_descriptions(config);
    let access_text = if tools.is_empty() {
        prompts::render_unit(prompts_file, "system.access_none", &[])?
    } else {
        let items = tools.join(", ");
        prompts::render_unit(
            prompts_file,
            "system.access_request",
            &[("access_items", items.as_str())],
        )?
    };
    parts.push(format!("{granted_text}\n{access_text}"));

    parts.push(prompts::render_unit(prompts_file, "system.checklist", &[])?);

    let attachments_dir = workspace
        .cwd
        .join(ATTACHMENTS_DIR_NAME)
        .display()
        .to_string();
    parts.push(prompts::render_unit(
        prompts_file,
        "system.attachments",
        &[("attachments_dir", attachments_dir.as_str())],
    )?);

    parts.push(prompts::render_unit(prompts_file, "system.report", &[])?);

    let extra = prompts::get_card_extra(prompts_file, &task.id)
        .trim()
        .to_string();
    if !extra.is_empty() {
        parts.push(prompts::render_unit(
            prompts_file,
            "system.card_extra",
            &[("extra", extra.as_str())],
        )?);
    }

    parts.push(prompts::render_unit(prompts_file, "system.status", &[])?);

    Ok(parts.join("\n\n"))
}

pub(crate) fn wrap_prompt(provider: &str, system: &str, task: &str) -> String {
    match provider {
        "opencode" | "agy" => {
            format!("<bridge_instructions>\n{system}\n</bridge_instructions>\n\n{task}")
        }
        "claude" => {
            format!("[claude --append-system-prompt]\n{system}\n\n[claude -p prompt]\n{task}")
        }
        _ => format!("{system}\n\n{task}"),
    }
}

/// Assemble the exact prompts a new-session run would receive (`prompt_build.py:212-285`).
pub fn preview_prompts(config: &Config, card_id: Option<&str>) -> Result<PreviewResponse, String> {
    let mut notes: Vec<String> = Vec::new();
    let (task, pending, plan_only) = match card_id.filter(|id| !id.is_empty()) {
        Some(id) => {
            let (task, comments) = preview_support::load_task_and_comments(config, id)?;
            let pending = pending_user_comments(&comments);
            let plan_only = !preview_support::has_approved_plan(&config.state_root, &task.id);
            (task, pending, plan_only)
        }
        None => {
            notes.push(SYNTHETIC_WARNING.to_string());
            let task = TaskRow {
                id: "123".to_string(),
                title: "Example task".to_string(),
                description: "Example description".to_string(),
                board_name: String::new(),
                labels: Vec::new(),
            };
            (task, Vec::new(), false)
        }
    };

    let approved_plan = if plan_only {
        None
    } else {
        crate::report_store::load_latest_plan_report(&config.state_root.join("reports"), &task.id)
    };
    let task_prompt = build_task_prompt(
        config,
        &task,
        &pending,
        false,
        None,
        approved_plan.as_deref(),
        false,
    )?;
    let workspace = preview_support::preview_workspace(config, &task);
    if let Some(warning) = workspace.warning.as_deref().filter(|w| !w.is_empty()) {
        notes.push(warning.to_string());
    }
    notes.push(NEW_SESSION_WARNING.to_string());

    let granted = granted_access(&task);
    let source_workdir = preview_support::resolve_workdir(config, &task)
        .ok()
        .flatten()
        .and_then(|(_, repos)| repos.into_iter().next())
        .map(|(_, first)| {
            first
                .parent()
                .map_or_else(|| first.clone(), Path::to_path_buf)
        });
    let system_prompt_text = system_prompt(
        config,
        &task,
        &granted,
        &workspace,
        plan_only,
        false,
        source_workdir.as_deref(),
    )?;
    let provider = config.agent.clone();
    let wrapped_prompt = wrap_prompt(&provider, &system_prompt_text, &task_prompt);
    let card_extra = prompts::get_card_extra(&config.prompts_file, &task.id);

    Ok(PreviewResponse {
        system_prompt: system_prompt_text,
        task_prompt,
        card_extra,
        provider,
        wrapped_prompt,
        card_id: task.id,
        card_title: task.title,
        warning: if notes.is_empty() {
            None
        } else {
            Some(notes.join(" "))
        },
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn subagent_hint_matches_provider_strings() {
        assert_eq!(
            subagent_tool_hint("claude"),
            "the `Agent` tool (issue independent `Agent` calls together to run children in parallel; use the read-only `reviewer` subagent for review)"
        );
        assert_eq!(
            subagent_tool_hint("  OpenCode "),
            "the `subagent` tool (issue multiple `subagent` calls in one message to run children in parallel; use the read-only `reviewer` subagent for review; `general` / `explore` for implementation and research; `subagent` calls return immediately while children run in the background — keep the turn alive with one blocking shell `sleep` call per wait round (e.g. `sleep 15`), not repeated `date`/status polling, and resume as soon as `<background-result>` arrives)"
        );
        assert_eq!(
            subagent_tool_hint("agy"),
            "the `invoke_subagent` tool (issue independent `invoke_subagent` calls together to run children in parallel; use `define_subagent` to define a read-only `reviewer` subagent if needed, and `research` / `self` for exploration and implementation)"
        );
        assert_eq!(
            subagent_tool_hint("unknown"),
            "your provider's subagent/task tool"
        );
    }

    #[test]
    fn agy_subagent_model_hint_maps_configured_models_to_native_tiers() {
        assert_eq!(
            agy_subagent_model_hint(
                Some("gemini-4-hydrogen-medium"),
                Some("gemini-4-hydrogen-medium")
            )
            .as_deref(),
            Some(
                "**Subagent model:** pass `Model=\"flash\"` on every `invoke_subagent` call so worker and reviewer subagents run on agy's `flash` tier instead of inheriting the orchestrator model."
            )
        );
        let split = agy_subagent_model_hint(
            Some("gemini-4-hydrogen-medium"),
            Some("gemini-3.5-flash-lite"),
        )
        .unwrap();
        assert!(split.contains("Model=\"flash\""));
        assert!(split.contains("Model=\"flash_lite\""));
        assert_eq!(
            agy_subagent_model_hint(Some("gemini-4-neon-medium"), Some("gemini-4-neon-medium")),
            None
        );
        assert_eq!(agy_subagent_model_hint(None, None), None);
    }

    #[test]
    fn agy_system_prompt_appends_subagent_model_hint() {
        let dir = tempfile::tempdir().unwrap();
        let mut env = std::collections::HashMap::new();
        env.insert(
            "BELPHEGOR_STATE_ROOT".to_string(),
            dir.path().join("state").display().to_string(),
        );
        env.insert(
            "BELPHEGOR_PROMPTS_FILE".to_string(),
            dir.path().join("prompts.json").display().to_string(),
        );
        env.insert("BELPHEGOR_AGENT_PROVIDER".to_string(), "agy".to_string());
        env.insert(
            "BELPHEGOR_WORKER_MODEL".to_string(),
            "gemini-4-hydrogen-medium".to_string(),
        );
        env.insert(
            "BELPHEGOR_REVIEWER_MODEL".to_string(),
            "gemini-4-hydrogen-medium".to_string(),
        );
        let config = Config::resolve(&env, &dir.path().join("absent.toml"));
        let task = TaskRow {
            id: "t1".to_string(),
            title: "Test card".to_string(),
            description: "Do the work".to_string(),
            board_name: String::new(),
            labels: Vec::new(),
        };
        let workspace = WorkspacePreview {
            cwd: dir.path().to_path_buf(),
            repo_ctx: None,
            warning: None,
        };
        let prompt = system_prompt(&config, &task, &[], &workspace, true, false, None).unwrap();
        assert!(prompt.contains("**Subagent model:** pass `Model=\"flash\"`"));
    }

    #[test]
    fn orchestrator_prompt_warns_against_busy_polling() {
        let units = prompts::list_units(Path::new("/nonexistent-prompts-store"));
        let orchestrator = units
            .iter()
            .find(|unit| unit.id == "system.orchestrator")
            .expect("system.orchestrator unit");
        assert!(orchestrator.text.contains("never busy-poll with `date`"));
        assert!(
            orchestrator
                .text
                .contains("single blocking `sleep` per wait round")
        );
        assert!(
            orchestrator
                .text
                .contains("stop waiting when results arrive")
        );
    }

    #[test]
    fn wrapping_matches_provider_framing() {
        assert_eq!(
            wrap_prompt("opencode", "S", "T"),
            "<bridge_instructions>\nS\n</bridge_instructions>\n\nT"
        );
        assert_eq!(
            wrap_prompt("agy", "S", "T"),
            "<bridge_instructions>\nS\n</bridge_instructions>\n\nT"
        );
        assert_eq!(
            wrap_prompt("claude", "S", "T"),
            "[claude --append-system-prompt]\nS\n\n[claude -p prompt]\nT"
        );
        assert_eq!(wrap_prompt("other", "S", "T"), "S\n\nT");
    }

    #[test]
    fn approved_plan_block_strips_openui_and_caps_length() {
        let plan = format!(
            "## TL;DR\nBody\n```openui\nroot = Report(\"x\", \"DONE\", [])\n```\n{}",
            "x".repeat(9000)
        );
        let block = approved_plan_block(&plan);
        assert!(block.starts_with("## Approved plan"));
        assert!(block.contains("Body"));
        assert!(!block.contains("openui"));
        assert!(!block.contains("root = Report"));
        assert!(block.ends_with("_(plan truncated)_"));
        assert!(block.chars().count() < 8500);
    }

    #[test]
    fn task_prompt_injects_approved_plan_or_resume_transition() {
        let dir = tempfile::tempdir().unwrap();
        let config = handoff_test_config(dir.path());
        let task = TaskRow {
            id: "t1".to_string(),
            title: "Test card".to_string(),
            description: "Do the work".to_string(),
            board_name: String::new(),
            labels: Vec::new(),
        };
        let fresh = build_task_prompt(
            &config,
            &task,
            &["do it".to_string()],
            false,
            None,
            Some("## Plan\nFix the widget."),
            true,
        )
        .unwrap();
        assert!(fresh.contains("## Approved plan (implementation spec)"));
        assert!(fresh.contains("Fix the widget."));
        assert!(!fresh.contains("## Phase transition"));

        let resumed = build_task_prompt(
            &config,
            &task,
            &["do it".to_string()],
            true,
            None,
            None,
            true,
        )
        .unwrap();
        assert!(resumed.starts_with("## Phase transition: plan approved"));
        assert!(resumed.contains("no longer active"));
        let followup = build_task_prompt(
            &config,
            &task,
            &["more".to_string()],
            true,
            None,
            None,
            false,
        )
        .unwrap();
        assert!(!followup.contains("## Phase transition"));
    }

    #[test]
    fn pending_comments_skip_before_bot_and_empty() {
        let comments = vec![
            CommentRow {
                body_text: "old".to_string(),
                is_bot: false,
            },
            CommentRow {
                body_text: "bot".to_string(),
                is_bot: true,
            },
            CommentRow {
                body_text: "  first  ".to_string(),
                is_bot: false,
            },
            CommentRow {
                body_text: "   ".to_string(),
                is_bot: false,
            },
            CommentRow {
                body_text: "second".to_string(),
                is_bot: false,
            },
        ];
        assert_eq!(pending_user_comments(&comments), vec!["first", "second"]);
    }

    #[test]
    fn location_line_reports_provisioned_repo_count_and_source_path() {
        let ctx = RepoCtx {
            name: "wd".to_string(),
            branch: "wip".to_string(),
            base_ref: "origin/main".to_string(),
            mode: "worktree".to_string(),
            multi_repo: true,
            repos: vec![crate::preview_support::RepoEntry {
                name: "api".to_string(),
                branch: "wip".to_string(),
                base_ref: "origin/main".to_string(),
            }],
        };
        let line = location_line(&ctx, "/tmp/wd", Some(Path::new("/src/wd")));
        assert!(line.contains("containing `1` repositories"));
        assert!(line.contains("`api`"));
        assert!(line.contains("Source repositories are read-only"));
        assert!(line.contains("only the worktrees listed above may be modified"));
        assert!(line.contains("unselected sibling repository contents"));
        assert!(line.contains("`/src/wd` may be inaccessible"));
    }

    #[test]
    fn granted_access_strips_prefix_in_order() {
        let task = TaskRow {
            id: "1".to_string(),
            title: "T".to_string(),
            description: String::new(),
            board_name: String::new(),
            labels: vec![
                "repo:x".to_string(),
                "access:gh".to_string(),
                "ai".to_string(),
                "access:deploy".to_string(),
            ],
        };
        assert_eq!(granted_access(&task), vec!["gh", "deploy"]);
    }

    fn handoff_test_config(root: &Path) -> Config {
        let mut env = std::collections::HashMap::new();
        env.insert(
            "BELPHEGOR_STATE_ROOT".to_string(),
            root.join("state").display().to_string(),
        );
        env.insert(
            "BELPHEGOR_PROMPTS_FILE".to_string(),
            root.join("state/prompt-overrides.json")
                .display()
                .to_string(),
        );
        env.insert(
            "BELPHEGOR_REPOS_ROOT".to_string(),
            root.join("repos").display().to_string(),
        );
        env.insert(
            "BELPHEGOR_TASKS_ROOT".to_string(),
            root.join("tasks").display().to_string(),
        );
        Config::resolve(&env, &root.join("absent.toml"))
    }

    #[test]
    fn new_session_prompt_includes_handoff_and_transcript_pointer() {
        let dir = tempfile::tempdir().unwrap();
        let config = handoff_test_config(dir.path());
        let task = TaskRow {
            id: "t1".to_string(),
            title: "Test card".to_string(),
            description: "Do the work".to_string(),
            board_name: String::new(),
            labels: vec!["repo:demo".to_string()],
        };
        session_rotation::record_handoff(
            &config.state_root,
            "t1",
            Some("opencode"),
            Some("ses_old"),
            Some(150000),
        );
        let journal = Journal::new(config.state_root.clone(), 3600.0);
        let run_id = journal.start_run(&crate::journal::RunStart {
            task_id: "t1",
            agent: "opencode",
            session_id: Some("ses_old"),
            kind: Some("implement"),
            ..Default::default()
        });
        journal.finish_run(
            &run_id,
            "DONE",
            None,
            Some("repo `demo` · branch `feat-x` · HEAD `abc123`"),
            Some("Finished previous work"),
        );

        let prompt = build_task_prompt(
            &config,
            &task,
            &["hello from user".to_string()],
            false,
            None,
            None,
            false,
        )
        .unwrap();
        assert!(prompt.contains("## Handoff from previous session"));
        assert!(prompt.contains("context budget"));
        assert!(prompt.contains("ses_old"));
        assert!(prompt.contains("opencode"));
        assert!(prompt.contains("150000"));
        assert!(
            prompt.contains(
                &config
                    .logs_dir()
                    .join("ses_old.jsonl")
                    .display()
                    .to_string()
            )
        );
        assert!(prompt.contains("search it selectively"));
        assert!(prompt.contains("Finished previous work"));
        assert!(prompt.contains("branch `feat-x`"));
        assert!(!prompt.contains("Repository: demo"));
        assert!(prompt.contains("hello from user"));
        assert!(
            prompt.find("## Handoff from previous session").unwrap()
                < prompt.find("Comments from the user").unwrap()
        );

        let resumed = build_task_prompt(
            &config,
            &task,
            &["new comment".to_string()],
            true,
            None,
            None,
            false,
        )
        .unwrap();
        assert!(!resumed.contains("## Handoff from previous session"));
        assert!(!resumed.contains("ses_old"));
        assert!(resumed.contains("new comment"));
        session_rotation::clear_handoff(&config.state_root, "t1");
        assert!(
            !build_task_prompt(
                &config,
                &task,
                &["hello".to_string()],
                false,
                None,
                None,
                false
            )
            .unwrap()
            .contains("## Handoff")
        );
    }

    #[test]
    fn handoff_repository_comes_from_board_metadata_not_repo_labels() {
        let dir = tempfile::tempdir().unwrap();
        let config = handoff_test_config(dir.path());
        std::fs::create_dir_all(config.repos_root.join("clerk/.git")).unwrap();
        let task = TaskRow {
            id: "t1".to_string(),
            title: "Test card".to_string(),
            description: String::new(),
            board_name: "clerk".to_string(),
            labels: vec!["repo:other".to_string()],
        };
        session_rotation::record_handoff(
            &config.state_root,
            "t1",
            Some("opencode"),
            Some("ses_old"),
            Some(150000),
        );
        let block = handoff_block(&config, &task);
        assert!(block.contains("- Repository: clerk"), "{block}");
        assert!(!block.contains("other"), "{block}");

        let scratch = TaskRow {
            board_name: "General".to_string(),
            labels: vec!["repo:clerk".to_string()],
            ..task
        };
        let block = handoff_block(&config, &scratch);
        assert!(!block.contains("- Repository:"), "{block}");
    }

    #[test]
    fn handoff_block_is_capped_at_two_thousand_chars() {
        let dir = tempfile::tempdir().unwrap();
        let config = handoff_test_config(dir.path());
        let task = TaskRow {
            id: "t1".to_string(),
            title: "Test card".to_string(),
            description: String::new(),
            board_name: String::new(),
            labels: Vec::new(),
        };
        session_rotation::record_handoff(
            &config.state_root,
            "t1",
            Some("opencode"),
            Some(&"s".repeat(500)),
            Some(999999),
        );
        let block = handoff_block(&config, &task);
        assert!(block.starts_with("## Handoff from previous session"));
        assert!(block.chars().count() <= 2000);
    }

    #[test]
    fn handoff_block_falls_back_to_label_when_summary_is_empty() {
        let dir = tempfile::tempdir().unwrap();
        let config = handoff_test_config(dir.path());
        let task = TaskRow {
            id: "t1".to_string(),
            title: "Test card".to_string(),
            description: String::new(),
            board_name: String::new(),
            labels: Vec::new(),
        };
        session_rotation::record_handoff(
            &config.state_root,
            "t1",
            Some("opencode"),
            Some("ses_old"),
            Some(150000),
        );
        let journal = Journal::new(config.state_root.clone(), 3600.0);
        let run_id = journal.start_run(&crate::journal::RunStart {
            task_id: "t1",
            agent: "opencode",
            session_id: Some("ses_old"),
            label: Some("Fallback run label"),
            kind: Some("implement"),
            ..Default::default()
        });
        journal.finish_run(&run_id, "DONE", None, None, Some("   "));
        let block = handoff_block(&config, &task);
        assert!(block.contains("Fallback run label"), "{block}");
    }
}
