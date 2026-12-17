//! Desktop notifications (`belphegor/notifications.py`).

use std::collections::HashMap;
use std::process::{Command, Stdio};

use crate::providers::common::which;
use crate::repository::board_ops::Task;

/// `notifications_enabled`: `BELPHEGOR_NOTIFY` defaults to `auto`; only the
/// standard false-ish spellings disable notifications.
pub fn notifications_enabled(env: &HashMap<String, String>) -> bool {
    let mode = env
        .get("BELPHEGOR_NOTIFY")
        .map(|value| value.trim().to_lowercase())
        .unwrap_or_else(|| "auto".to_string());
    !matches!(mode.as_str(), "off" | "0" | "false" | "no")
}

fn truncate_chars(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}

fn task_index(task: &Task) -> String {
    let count = task.id.chars().count();
    task.id
        .chars()
        .skip(count.saturating_sub(4))
        .collect::<String>()
}

/// The exact `notify-send` argv Python would spawn, or `None` when disabled,
/// not on Linux, or when `notify-send` is not on `PATH`.
pub fn notify_command(
    env: &HashMap<String, String>,
    task: &Task,
    headline: &str,
    detail: &str,
) -> Option<Vec<String>> {
    if !notifications_enabled(env) || !cfg!(target_os = "linux") {
        return None;
    }
    which("notify-send")?;
    let index = task_index(task);
    let index = if index.is_empty() {
        task.id.as_str()
    } else {
        &index
    };
    Some(vec![
        "notify-send".to_string(),
        "-a".to_string(),
        "Kanban".to_string(),
        format!("Kanban: {}", truncate_chars(headline, 120)),
        format!("#{index} {}\n{}", task.title, truncate_chars(detail, 200)),
    ])
}

/// `notifications.notify`: fire-and-forget desktop notification.
pub fn notify(env: &HashMap<String, String>, task: &Task, headline: &str, detail: &str) {
    let Some(cmd) = notify_command(env, task, headline, detail) else {
        return;
    };
    let Some((program, args)) = cmd.split_first() else {
        return;
    };
    let _ = Command::new(program)
        .args(args)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::repository::board_ops::Task;

    fn task() -> Task {
        Task {
            id: "1700000000000001234".to_string(),
            title: "Card title".to_string(),
            description: String::new(),
            board_id: "b1".to_string(),
            board_name: "General".to_string(),
            list_id: "l1".to_string(),
            list_name: "To-Do".to_string(),
            done: false,
            labels: Vec::new(),
            session_id: None,
            comments: Vec::new(),
        }
    }

    #[test]
    fn notify_mode_auto_and_off_spellings() {
        let mut env = HashMap::new();
        assert!(notifications_enabled(&env));
        for value in ["off", " OFF ", "0", "false", "No"] {
            env.insert("BELPHEGOR_NOTIFY".to_string(), value.to_string());
            assert!(!notifications_enabled(&env), "{value}");
        }
        for value in ["auto", "on", "1", ""] {
            env.insert("BELPHEGOR_NOTIFY".to_string(), value.to_string());
            assert!(notifications_enabled(&env), "{value}");
        }
    }

    #[test]
    fn command_format_and_disable() {
        let mut env = HashMap::new();
        env.insert("BELPHEGOR_NOTIFY".to_string(), "off".to_string());
        assert!(notify_command(&env, &task(), "head", "detail").is_none());

        env.insert("BELPHEGOR_NOTIFY".to_string(), "auto".to_string());
        let Some(cmd) = notify_command(&env, &task(), &"h".repeat(200), &"d".repeat(300)) else {
            // Notify-send may be absent in a minimal CI container.
            return;
        };
        assert_eq!(&cmd[..3], ["notify-send", "-a", "Kanban"]);
        assert_eq!(cmd[3], format!("Kanban: {}", "h".repeat(120)));
        assert_eq!(cmd[4], format!("#1234 Card title\n{}", "d".repeat(200)));
    }
}
