//! Pre-run intake: visibility defaults and target-repo replies, mirroring
//! `belphegor/intake.py` (without duplicating `/setup` route handling).

use std::collections::HashMap;
use std::path::PathBuf;

use crate::board_ops::{Comment, Task};
use crate::config::Config;
use crate::preview_support::{
    TaskRow, discover_repos, discover_workdirs, resolve_workdir, workspace_mode_of,
};
use crate::prompts;
use crate::runtime::Runtime;
use crate::task_model;

pub const INTAKE_HEAD: &str = "⚙️ Configure this run";
pub const REPO_LABEL_PREFIX: &str = "repo:";
pub const SCRATCH_LABEL: &str = "scratch";
const WORKTREE_LABEL: &str = "worktree";
const INPLACE_LABEL: &str = "in-place";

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

/// `task_model.needs_intake` for a board task.
pub fn needs_intake(rt: &Runtime, task: &Task) -> bool {
    if !require_intake(&rt.config, &rt.env) || task.done {
        return false;
    }
    let labels = label_titles(task);
    if task_model::session_of(&labels, &rt.config.agent).is_some() {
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
    if ws == WORKTREE_LABEL || ws == INPLACE_LABEL {
        match resolve_workdir(&rt.config, &row) {
            Ok(Some((name, repos))) if !name.is_empty() && !repos.is_empty() => {}
            _ => return true,
        }
    }
    false
}

/// `task_model.has_intake_comment`: newest bot comment carrying the sentinel.
pub fn has_intake_comment(comments: &[Comment]) -> Option<&Comment> {
    comments
        .iter()
        .rev()
        .find(|comment| comment.is_bot && comment.body_text.contains(INTAKE_HEAD))
}

/// True when the card still needs its intake prompt posted.
pub fn should_post_intake_prompt(rt: &Runtime, task: &Task, comments: &[Comment]) -> bool {
    needs_intake(rt, task) && has_intake_comment(comments).is_none()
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
    let mut repos: Vec<String> = discover_repos(&rt.config)
        .unwrap_or_default()
        .into_keys()
        .collect();
    repos.sort();
    let mut repo_examples = if repos.is_empty() {
        "`<repo>`".to_string()
    } else {
        repos
            .iter()
            .take(6)
            .map(|name| format!("`{name}`"))
            .collect::<Vec<_>>()
            .join(", ")
    };
    if repos.len() > 6 {
        repo_examples.push_str(&format!(" (+{} more)", repos.len() - 6));
    }
    let link = setup_link(rt, &task.id);
    let agent = rt.config.agent.clone();
    let body = prompts::render_unit(
        &rt.config.prompts_file,
        "intake.body",
        &[
            ("agent", &agent),
            ("setup_link", &link),
            ("target_hint", &target_hint),
            ("repo_examples", &repo_examples),
        ],
    )
    .unwrap_or_default();
    format!("### {INTAKE_HEAD}\n\n{body}")
}

fn resolve_repo(config: &Config, task: &Task) -> Option<String> {
    let lower: Vec<String> = task
        .labels
        .iter()
        .map(|label| crate::db::py_strip(&label.title).to_lowercase())
        .collect();
    if lower.iter().any(|label| label == SCRATCH_LABEL) {
        return None;
    }
    let repos = discover_repos(config).ok()?;
    for label in &task.labels {
        let raw = crate::db::py_strip(&label.title);
        let low = raw.to_lowercase();
        if !low.starts_with(REPO_LABEL_PREFIX) {
            continue;
        }
        let val = crate::db::py_strip(&raw[REPO_LABEL_PREFIX.len()..]);
        let key = val.to_lowercase();
        if repos.contains_key(&key) {
            return Some(key);
        }
        let path = crate::config::python_resolve_path(val);
        if path.is_dir() && path.join(".git").exists() {
            return path
                .file_name()
                .map(|name| name.to_string_lossy().to_lowercase());
        }
    }
    let board_key = task.board_name.trim().to_lowercase();
    if !board_key.is_empty() && repos.contains_key(&board_key) {
        return Some(board_key);
    }
    None
}

fn trim_token_chars(text: &str) -> &str {
    text.trim_matches(|ch: char| matches!(ch, '`' | ',' | '.' | ';' | ':' | '(' | ')' | '[' | ']'))
}

/// `intake.apply_intake_reply`: parse repo keywords and attach `repo:<name>`.
pub fn apply_intake_reply(rt: &Runtime, task: &Task, pending: &[String]) -> Vec<String> {
    let repos = discover_repos(&rt.config).unwrap_or_default();
    let mut remaining = Vec::new();
    let mut chosen_repo = resolve_repo(&rt.config, task);
    let mut changed = false;
    for text in pending {
        let tokens: Vec<String> = text
            .split_whitespace()
            .map(|token| trim_token_chars(token).to_lowercase())
            .filter(|token| !token.is_empty())
            .collect();
        let mut recognized = 0usize;
        for tok in &tokens {
            if let Some(name) = tok.strip_prefix(REPO_LABEL_PREFIX)
                && repos.contains_key(name)
            {
                chosen_repo = Some(name.to_string());
                recognized += 1;
            } else if repos.contains_key(tok.as_str()) {
                chosen_repo = Some(tok.clone());
                recognized += 1;
            }
        }
        if recognized > 0 {
            changed = true;
            if recognized < tokens.len() {
                remaining.push(text.clone());
            }
        } else {
            remaining.push(text.clone());
        }
    }
    if changed && let Some(chosen) = chosen_repo.as_deref() {
        let wanted = format!("{REPO_LABEL_PREFIX}{}", chosen.to_lowercase());
        let _ = rt.board.remove_labels(task, |title| {
            let low = crate::db::py_strip(title).to_lowercase();
            low.starts_with(REPO_LABEL_PREFIX) && low != wanted
        });
        let _ = rt.board.add_label(&task.id, &wanted, "1e88e5");
        tracing::info!(task = task.id, repo = chosen, "applied intake reply");
    }
    remaining
}

fn is_word_char(ch: char) -> bool {
    ch.is_alphanumeric() || ch == '_'
}

fn word_bounded_find(text: &str, needle: &str) -> bool {
    if needle.is_empty() {
        return false;
    }
    let mut offset = 0usize;
    while offset <= text.len() {
        let Some(found) = text[offset..].find(needle) else {
            return false;
        };
        let start = offset + found;
        let end = start + needle.len();
        let before_word = text[..start].chars().next_back().is_some_and(is_word_char);
        let after_word = text[end..].chars().next().is_some_and(is_word_char);
        if !before_word && !after_word {
            return true;
        }
        let Some(ch) = text[start..].chars().next() else {
            return false;
        };
        offset = start + ch.len_utf8();
    }
    false
}

/// `intake._guess_repo_from_text`: first sorted repo name word-bounded in text.
pub fn guess_repo_from_text(task: &Task, repos: &HashMap<String, PathBuf>) -> Option<String> {
    let haystack = format!("{}\n{}", task.title, task.description).to_lowercase();
    let mut names: Vec<&String> = repos.keys().collect();
    names.sort();
    names
        .into_iter()
        .find(|name| word_bounded_find(&haystack, name))
        .cloned()
}

/// `intake._guess_repo_from_text` over the runtime's configured repos.
pub fn guess_repo_from_text_for(rt: &Runtime, task: &Task) -> Option<String> {
    let repos = discover_repos(&rt.config).unwrap_or_default();
    guess_repo_from_text(task, &repos)
}
