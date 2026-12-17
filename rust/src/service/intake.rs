//! Pre-run intake: visibility defaults and board-target notices, mirroring
//! `belphegor/intake.py` (without duplicating `/setup` route handling).

use std::collections::HashMap;

use crate::config::Config;
use crate::preview_support::{TaskRow, discover_workdirs, resolve_workdir, workspace_mode_of};
use crate::prompts;
use crate::repository::board_ops::{Comment, Task};
use crate::runtime::Runtime;
use crate::task_model;

pub const INTAKE_HEAD: &str = "⚙️ Configure this run";
const WORKTREE_LABEL: &str = "worktree";

fn resolved_setting(
    config: &Config,
    env: &HashMap<String, String>,
    key: &str,
    default: &str,
) -> String {
    let from_file = crate::settings::read_config_values(&config.config_file);
    if let Some(value) = from_file.get(key)
        && !value.is_empty()
    {
        return value.clone();
    }
    if let Some(value) = env.get(key)
        && !value.trim().is_empty()
    {
        return value.trim().to_string();
    }
    default.to_string()
}

/// `runtime.REQUIRE_INTAKE`: resolved value equals the string `"1"`.
pub fn require_intake(config: &Config, env: &HashMap<String, String>) -> bool {
    resolved_setting(config, env, "BELPHEGOR_REQUIRE_INTAKE", "1") == "1"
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

fn label_titles(task: &Task) -> Vec<String> {
    task.labels
        .iter()
        .map(|label| label.title.clone())
        .collect()
}

/// `task_model.needs_intake` for a board task using an explicit provider.
pub(crate) fn needs_intake_for_agent(rt: &Runtime, task: &Task, agent: &str) -> bool {
    if !require_intake(&rt.config, &rt.env) || task.done {
        return false;
    }
    let labels = label_titles(task);
    if task_model::session_of(&labels, agent).is_some() {
        return false;
    }
    let row = task_row(task);
    let ws = match workspace_mode_of(&rt.config, &row) {
        Ok(mode) => mode,
        Err(_) => return true,
    };
    let Some(ws) = ws else {
        return true;
    };
    if ws == WORKTREE_LABEL {
        match resolve_workdir(&rt.config, &row) {
            Ok(Some((name, repos))) if !name.is_empty() && !repos.is_empty() => {}
            _ => return true,
        }
    }
    false
}

/// `task_model.needs_intake` for a board task.
pub fn needs_intake(rt: &Runtime, task: &Task) -> bool {
    needs_intake_for_agent(rt, task, &rt.live_agent())
}

/// `task_model.has_intake_comment`: newest bot comment carrying the sentinel.
pub fn has_intake_comment(comments: &[Comment]) -> Option<&Comment> {
    comments
        .iter()
        .rev()
        .find(|comment| comment.is_bot && comment.body_text.contains(INTAKE_HEAD))
}

pub(crate) fn should_post_intake_prompt_for_agent(
    rt: &Runtime,
    task: &Task,
    comments: &[Comment],
    agent: &str,
) -> bool {
    needs_intake_for_agent(rt, task, agent) && has_intake_comment(comments).is_none()
}

/// True when the card still needs its intake prompt posted.
pub fn should_post_intake_prompt(rt: &Runtime, task: &Task, comments: &[Comment]) -> bool {
    should_post_intake_prompt_for_agent(rt, task, comments, &rt.live_agent())
}

fn approval_base(rt: &Runtime) -> String {
    for key in ["BELPHEGOR_APPROVAL_BASE", "BELPHEGOR_PUBLIC_URL"] {
        if let Some(value) = rt.env.get(key)
            && !value.trim().is_empty()
        {
            return value.trim().to_string();
        }
    }
    if !rt.config.public_url.trim().is_empty() {
        return rt.config.public_url.trim().to_string();
    }
    format!("http://localhost:{}", rt.config.port)
}

fn webhook_secret(rt: &Runtime) -> String {
    if let Some(value) = rt.env.get("WEBHOOK_SECRET")
        && !value.is_empty()
    {
        return value.clone();
    }
    crate::settings::read_config_values(&rt.config.config_file)
        .remove("WEBHOOK_SECRET")
        .unwrap_or_default()
}

/// `intake.setup_link` for a card id using the runtime config/env snapshot.
pub fn setup_link(rt: &Runtime, task_id: &str) -> String {
    crate::approvals_format::setup_link(&approval_base(rt), &webhook_secret(rt), task_id)
}

/// `intake.intake_comment_text`: the visible prompt with `### INTAKE_HEAD`.
pub fn intake_comment_text(rt: &Runtime, task: &Task) -> String {
    intake_comment_text_for_agent(rt, task, &rt.live_agent())
}

pub(crate) fn intake_comment_text_for_agent(rt: &Runtime, task: &Task, agent: &str) -> String {
    let board_name = task.board_name.trim().to_string();
    let mut target_hint = String::new();
    if !board_name.is_empty() {
        let bkey = board_name.to_lowercase();
        let workdirs = discover_workdirs(&rt.config).unwrap_or_default();
        if let Some(subs) = workdirs.get(&bkey) {
            if subs.len() == 1 {
                target_hint =
                    format!("- **Board Target:** `{board_name}` → repo `{bkey}` (`worktree`)\n");
            } else {
                let names = subs
                    .iter()
                    .map(|(name, _)| format!("`{name}`"))
                    .collect::<Vec<_>>()
                    .join(", ");
                target_hint = format!(
                    "- **Board Target:** `{board_name}` → workdir `{bkey}` ({names}, `worktree`)\n"
                );
            }
        } else {
            target_hint =
                format!("- **Board Target:** `{board_name}` → standalone `scratch` folder\n");
        }
    }
    let link = setup_link(rt, &task.id);
    let body = prompts::render_unit(
        &rt.config.prompts_file,
        "intake.body",
        &[
            ("agent", agent),
            ("setup_link", &link),
            ("target_hint", &target_hint),
        ],
    )
    .unwrap_or_default();
    format!("### {INTAKE_HEAD}\n\n{body}")
}

/// Legacy intake replies now pass through untouched; the board owns the workspace.
pub fn apply_intake_reply(_rt: &Runtime, _task: &Task, pending: &[String]) -> Vec<String> {
    pending.to_vec()
}
