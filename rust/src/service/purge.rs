//! Best-effort filesystem purge for card deletion and Done-workspace cleanup,
//! mirroring `kanban._purge_card_artifacts` (`kanban.py:595-648`). Each step
//! is isolated so a leftover file never turns a completed action into a failure.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use crate::config::Config;

/// Remove every bridge-side artifact stored for `card_id`. Never fails: each
/// step logs and continues.
pub fn purge_card_artifacts(config: &Config, card_id: &str) {
    let cid = crate::repository::db::py_strip(card_id);
    purge_reports(&config.state_root, cid);
    if let Err(err) = remove_verification_receipt(&config.state_root, cid) {
        tracing::warn!(card = cid, %err, "verification receipt cleanup failed");
    }
    if let Err(err) = remove_prompt_extra(&config.prompts_file, cid) {
        tracing::warn!(card = cid, %err, "prompt extra cleanup failed");
    }
    delete_card_journal(&config.state_root, cid);
    crate::session_rotation::clear_handoff(&config.state_root, cid);
    purge_task_dirs(&config.tasks_root, cid);
}

/// Remove only the card's workspace directories, leaving comments, reports,
/// journals, handoffs, receipts and session logs intact.
pub fn purge_card_workspace(config: &Config, card_id: &str) {
    let cid = crate::repository::db::py_strip(card_id);
    purge_task_dirs(&config.tasks_root, cid);
}

/// `reports_dir.glob("{cid}_*.json")` and `glob("{cid}.prs.json")`.
fn purge_reports(state_root: &Path, cid: &str) {
    let dir = state_root.join("reports");
    let entries = match fs::read_dir(&dir) {
        Ok(entries) => entries,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return,
        Err(err) => {
            tracing::warn!(path = %dir.display(), %err, "card report cleanup failed");
            return;
        }
    };
    let prefix = format!("{cid}_");
    let prs_name = format!("{cid}.prs.json");
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name) = name.to_str() else { continue };
        let matches = name == prs_name || (name.starts_with(&prefix) && name.ends_with(".json"));
        if !matches {
            continue;
        }
        match fs::remove_file(entry.path()) {
            Ok(()) => {}
            Err(err) if err.kind() == io::ErrorKind::NotFound => {}
            Err(err) => {
                tracing::warn!(path = %entry.path().display(), %err, "card report cleanup failed");
            }
        }
    }
}

/// `verification._receipt_filename` (`verification.py:372-378`).
fn receipt_filename(task_id: &str) -> String {
    let mut safe: String = task_id
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
                ch
            } else {
                '_'
            }
        })
        .collect();
    if safe.is_empty() || safe == "." || safe == ".." {
        safe = "task".to_string();
    }
    if safe.chars().count() > 128 {
        safe = safe.chars().take(128).collect();
    }
    format!("{safe}.json")
}

fn remove_verification_receipt(state_root: &Path, cid: &str) -> io::Result<bool> {
    let path = state_root.join("verification").join(receipt_filename(cid));
    match fs::remove_file(path) {
        Ok(()) => Ok(true),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(err) => Err(err),
    }
}

/// `prompts.set_card_extra(cid, "")` (`prompts.py:713-729`): drop the entry,
/// then always rewrite the store (creating it when absent).
fn remove_prompt_extra(path: &Path, card_id: &str) -> Result<(), String> {
    crate::prompts::set_card_extra(path, card_id, "")
}

/// `run_events._slug(raw, "task")` (`run_events.py:141-143`).
fn journal_slug(value: &str) -> String {
    let raw = crate::repository::db::py_strip(value);
    let mut cleaned = String::new();
    let mut in_unsafe = false;
    for ch in raw.chars() {
        if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
            cleaned.push(ch);
            in_unsafe = false;
        } else if !in_unsafe {
            cleaned.push('_');
            in_unsafe = true;
        }
    }
    let truncated: String = cleaned.chars().take(120).collect();
    let trimmed = truncated.trim_matches(|ch| ch == '.' || ch == '_');
    if trimmed.is_empty() {
        "task".to_string()
    } else {
        trimmed.to_string()
    }
}

/// `run_events.delete_card_journal` (`run_events.py:800-823`): best-effort
/// recursive removal of `STATE_ROOT/runs/<slug(task_id)>`.
fn delete_card_journal(state_root: &Path, card_id: &str) -> bool {
    let raw = crate::repository::db::py_strip(card_id);
    if raw.is_empty() {
        return false;
    }
    let target = state_root.join("runs").join(journal_slug(raw));
    let metadata = match fs::symlink_metadata(&target) {
        Ok(metadata) => metadata,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return false,
        Err(err) => {
            tracing::warn!(path = %target.display(), %err, "run journal cleanup failed");
            return false;
        }
    };
    if metadata.file_type().is_symlink() || !metadata.is_dir() {
        return false;
    }
    match fs::remove_dir_all(&target) {
        Ok(()) => true,
        Err(err) if err.kind() == io::ErrorKind::NotFound => false,
        Err(err) => {
            tracing::warn!(path = %target.display(), %err, "run journal cleanup failed");
            false
        }
    }
}

fn valid_task_dir_name(name: &str) -> bool {
    let mut chars = name.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    if !first.is_ascii_alphanumeric() {
        return false;
    }
    name.len() <= 256 && chars.all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-'))
}

/// `(?:^|-)task-<cid>(?:-|$)` (`tasks.py:199`).
fn task_dir_matches(name: &str, cid: &str) -> bool {
    let needle = format!("task-{cid}");
    for (index, _) in name.match_indices(&needle) {
        let before_ok = index == 0 || name[..index].ends_with('-');
        let after = index + needle.len();
        let after_ok = after == name.len() || name[after..].starts_with('-');
        if before_ok && after_ok {
            return true;
        }
    }
    false
}

/// `ui_backend.tasks.task_dir_names_for_card` (`tasks.py:187-213`).
fn task_dir_names_for_card(tasks_root: &Path, card_id: &str) -> Vec<String> {
    let cid = crate::repository::db::py_strip(card_id);
    if !crate::api::valid_card_id(cid) {
        return Vec::new();
    }
    let entries = match fs::read_dir(tasks_root) {
        Ok(entries) => entries,
        Err(_) => return Vec::new(),
    };
    let mut names = Vec::new();
    for entry in entries.flatten() {
        let Ok(file_type) = entry.file_type() else {
            continue;
        };
        if file_type.is_symlink() || !file_type.is_dir() {
            continue;
        }
        let Some(name) = entry.file_name().to_str().map(str::to_string) else {
            continue;
        };
        if task_dir_matches(&name, cid) {
            names.push(name);
        }
    }
    names.sort();
    names
}

/// `ui_backend.tasks._git_worktree_mainrepo` (`tasks.py:87-110`).
fn git_worktree_mainrepo(target: &Path) -> Option<PathBuf> {
    let git_file = target.join(".git");
    let metadata = fs::metadata(&git_file).ok()?;
    if !metadata.is_file() {
        return None;
    }
    let bytes = fs::read(&git_file).ok()?;
    let content = String::from_utf8_lossy(&bytes);
    let trimmed = content.trim();
    let rest = trimmed.strip_prefix("gitdir:")?;
    let raw = rest.trim();
    let mut gitdir = PathBuf::from(raw);
    if !gitdir.is_absolute() {
        let joined = target.join(&gitdir);
        gitdir = fs::canonicalize(&joined).unwrap_or(joined);
    }
    let worktrees = gitdir.parent()?;
    let dotgit = worktrees.parent()?;
    if worktrees.file_name()?.to_str()? != "worktrees" || dotgit.file_name()?.to_str()? != ".git" {
        return None;
    }
    dotgit.parent().map(Path::to_path_buf)
}

/// Best-effort `git -C <mainrepo> worktree prune`, 30 s timeout, never fails.
fn prune_git_worktree(mainrepo: &Path) {
    let Ok(mut child) = Command::new("git")
        .arg("-C")
        .arg(mainrepo)
        .args(["worktree", "prune"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    else {
        return;
    };
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(50));
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return;
            }
        }
    }
}

fn linked_worktree_mainrepos(target: &Path) -> Vec<PathBuf> {
    let mut repos = Vec::new();
    let candidates = fs::read_dir(target)
        .map(|entries| {
            entries
                .flatten()
                .filter(|entry| {
                    entry
                        .file_type()
                        .map(|file_type| file_type.is_dir())
                        .unwrap_or(false)
                })
                .map(|entry| entry.path())
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    for path in std::iter::once(target.to_path_buf()).chain(candidates) {
        if let Some(mainrepo) = git_worktree_mainrepo(&path)
            && !repos.contains(&mainrepo)
        {
            repos.push(mainrepo);
        }
    }
    repos
}

/// `ui_backend.tasks.delete_task_dir` (`tasks.py:142-153`) +
/// `_remove_child_dir` (`tasks.py:131-139`): capture linked main repos before
/// rmtree, then prune every worktree registration that pointed into it.
fn delete_task_dir(tasks_root: &Path, name: &str) -> io::Result<()> {
    let raw = crate::repository::db::py_strip(name);
    if raw.is_empty() || raw == "." || raw == ".." || !valid_task_dir_name(raw) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Invalid task directory name",
        ));
    }
    let root = fs::canonicalize(tasks_root).unwrap_or_else(|_| tasks_root.to_path_buf());
    let target = root.join(raw);
    let metadata = match fs::symlink_metadata(&target) {
        Ok(metadata) => metadata,
        Err(err) if err.kind() == io::ErrorKind::NotFound => {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                format!("Task directory not found: {raw}"),
            ));
        }
        Err(err) => return Err(err),
    };
    if metadata.file_type().is_symlink() || !metadata.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            format!("Task directory not found: {raw}"),
        ));
    }
    let mainrepos = linked_worktree_mainrepos(&target);
    fs::remove_dir_all(&target)?;
    for mainrepo in mainrepos {
        prune_git_worktree(&mainrepo);
    }
    Ok(())
}

fn purge_task_dirs(tasks_root: &Path, cid: &str) {
    for name in task_dir_names_for_card(tasks_root, cid) {
        match delete_task_dir(tasks_root, &name) {
            Ok(()) => {}
            Err(err) if err.kind() == io::ErrorKind::NotFound => {}
            Err(err) => {
                tracing::warn!(dir = name, %err, "card workspace cleanup failed");
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn test_config(dir: &Path) -> Config {
        let state_root = dir.join("state");
        let tasks_root = dir.join("tasks");
        let mut env = HashMap::new();
        env.insert(
            "BELPHEGOR_STATE_ROOT".to_string(),
            state_root.display().to_string(),
        );
        env.insert(
            "BELPHEGOR_TASKS_ROOT".to_string(),
            tasks_root.display().to_string(),
        );
        env.insert(
            "BELPHEGOR_BOARD_DB".to_string(),
            dir.join("board.sqlite3").display().to_string(),
        );
        env.insert(
            "BELPHEGOR_BOARD_ATTACHMENTS".to_string(),
            dir.join("attachments").display().to_string(),
        );
        Config::resolve(&env, &dir.join("absent.toml"))
    }

    #[test]
    fn purge_removes_reports_receipt_journal_and_keeps_session_logs() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = test_config(dir.path());
        let reports = cfg.state_root.join("reports");
        fs::create_dir_all(&reports).unwrap();
        for name in [
            "c1_a.json",
            "c1_latest.json",
            "c1.prs.json",
            "c1_a.txt",
            "c10_a.json",
            "other.json",
        ] {
            fs::write(reports.join(name), b"x").unwrap();
        }
        let verification = cfg.state_root.join("verification");
        fs::create_dir_all(&verification).unwrap();
        fs::write(verification.join("c1.json"), b"r").unwrap();
        fs::write(verification.join("c2.json"), b"r").unwrap();
        let journal = cfg.state_root.join("runs").join(journal_slug("c1"));
        fs::create_dir_all(journal.join("session")).unwrap();
        fs::write(journal.join("session/events.jsonl"), b"{}").unwrap();
        let other_journal = cfg.state_root.join("runs").join(journal_slug("c2"));
        fs::create_dir_all(&other_journal).unwrap();
        let logs = cfg.state_root.join("logs");
        fs::create_dir_all(&logs).unwrap();
        fs::write(logs.join("c1.jsonl"), b"log").unwrap();
        let handoffs = cfg.state_root.join("handoffs");
        fs::create_dir_all(&handoffs).unwrap();
        fs::write(handoffs.join("c1.json"), b"{}").unwrap();
        fs::write(handoffs.join("c2.json"), b"{}").unwrap();

        purge_card_artifacts(&cfg, "c1");

        for removed in ["c1_a.json", "c1_latest.json", "c1.prs.json"] {
            assert!(!reports.join(removed).exists(), "{removed}");
        }
        for kept in ["c1_a.txt", "c10_a.json", "other.json"] {
            assert!(reports.join(kept).exists(), "{kept}");
        }
        assert!(!verification.join("c1.json").exists());
        assert!(verification.join("c2.json").exists());
        assert!(!journal.exists());
        assert!(other_journal.is_dir());
        assert!(
            logs.join("c1.jsonl").exists(),
            "session logs are never touched"
        );
        assert!(!handoffs.join("c1.json").exists());
        assert!(handoffs.join("c2.json").exists());
    }

    #[test]
    fn workspace_cleanup_removes_only_task_dirs_and_keeps_artifacts() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = test_config(dir.path());
        let workspace = cfg.tasks_root.join("repo-task-c9-wip");
        fs::create_dir_all(&workspace).unwrap();
        fs::write(workspace.join("unchanged"), b"x").unwrap();

        let reports = cfg.state_root.join("reports");
        fs::create_dir_all(&reports).unwrap();
        fs::write(reports.join("c9_a.json"), b"{}").unwrap();
        let logs = cfg.state_root.join("logs");
        fs::create_dir_all(&logs).unwrap();
        fs::write(logs.join("c9.jsonl"), b"{}").unwrap();
        let journal = cfg.state_root.join("runs").join(journal_slug("c9"));
        fs::create_dir_all(journal.join("session")).unwrap();
        fs::write(journal.join("session/events.jsonl"), b"{}").unwrap();
        let handoffs = cfg.state_root.join("handoffs");
        fs::create_dir_all(&handoffs).unwrap();
        fs::write(handoffs.join("c9.json"), b"{}").unwrap();
        let verification = cfg.state_root.join("verification");
        fs::create_dir_all(&verification).unwrap();
        fs::write(verification.join("c9.json"), b"{}").unwrap();
        fs::write(
            &cfg.prompts_file,
            r#"{"version":1,"overrides":{},"cards":{"c9":"extra"}}"#,
        )
        .unwrap();
        fs::write(&cfg.db_path, b"comments-db").unwrap();
        fs::create_dir_all(cfg.attachments_dir.join("aa")).unwrap();
        fs::write(cfg.attachments_dir.join("aa/attached"), b"file").unwrap();

        purge_card_workspace(&cfg, "c9");

        assert!(!workspace.exists());
        assert!(reports.join("c9_a.json").exists());
        assert!(logs.join("c9.jsonl").exists());
        assert!(journal.join("session/events.jsonl").exists());
        assert!(handoffs.join("c9.json").exists());
        assert!(verification.join("c9.json").exists());
        assert!(
            fs::read_to_string(&cfg.prompts_file)
                .unwrap()
                .contains("\"c9\":\"extra\"")
        );
        assert_eq!(fs::read(&cfg.db_path).unwrap(), b"comments-db");
        assert!(cfg.attachments_dir.join("aa/attached").exists());
    }

    #[test]
    fn receipt_filename_matches_python_sanitization() {
        assert_eq!(receipt_filename("c1"), "c1.json");
        assert_eq!(receipt_filename("a/b c"), "a_b_c.json");
        assert_eq!(receipt_filename(""), "task.json");
        assert_eq!(receipt_filename("."), "task.json");
        assert_eq!(receipt_filename(".."), "task.json");
        let long = "x".repeat(200);
        assert_eq!(receipt_filename(&long), format!("{}.json", "x".repeat(128)));
    }

    #[test]
    fn prompt_store_matches_python_bytes_and_preserves_other_entries() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("prompt-overrides.json");
        let initial = r#"{
          "version": 1,
          "overrides": {"a": "override", "skip": 7, "z": "é\n\u0001"},
          "cards": {"c1": "extra", "other": "keep", "bad": 9}
        }"#;
        fs::write(&path, initial).unwrap();
        remove_prompt_extra(&path, " c1 ").unwrap();
        let got = fs::read_to_string(&path).unwrap();
        let expected = "{\n  \"cards\": {\n    \"other\": \"keep\"\n  },\n  \"overrides\": {\n    \"a\": \"override\",\n    \"z\": \"é\\n\\u0001\"\n  },\n  \"version\": 1\n}\n";
        assert_eq!(got, expected);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }
    }

    #[test]
    fn prompt_store_missing_or_corrupt_falls_back_to_empty() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("nested/prompt-overrides.json");
        let empty = "{\n  \"cards\": {},\n  \"overrides\": {},\n  \"version\": 1\n}\n";
        remove_prompt_extra(&path, "c1").unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), empty);

        fs::write(&path, "not json").unwrap();
        remove_prompt_extra(&path, "c1").unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), empty);

        fs::write(&path, "[1, 2]").unwrap();
        remove_prompt_extra(&path, "c1").unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), empty);
    }

    #[test]
    fn journal_slug_matches_python_rules() {
        for (raw, expected) in [
            ("c1_abc-1", "c1_abc-1"),
            ("  a b/c  ", "a_b_c"),
            ("a@@@b", "a_b"),
            ("a_ b", "a__b"),
            ("..foo..", "foo"),
            ("///", "task"),
            ("", "task"),
        ] {
            assert_eq!(journal_slug(raw), expected, "{raw:?}");
        }
        assert_eq!(journal_slug(&"x".repeat(200)), "x".repeat(120));
        assert_eq!(
            journal_slug(&format!("{}...", "x".repeat(130))),
            "x".repeat(120)
        );
    }

    #[test]
    fn task_dirs_match_by_card_word_boundary_and_never_follow_symlinks() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = test_config(dir.path());
        let tasks = &cfg.tasks_root;
        fs::create_dir_all(tasks).unwrap();
        let cid = "1797257047168147705";
        for name in [
            format!("task-{cid}"),
            format!("task-{cid}-wip-1234"),
            format!("myrepo-task-{cid}-wip-1234"),
            format!("repo-task-{cid}"),
            format!("task-{cid}2"),
            format!("xtask-{cid}"),
            "task-other".to_string(),
        ] {
            fs::create_dir_all(tasks.join(&name)).unwrap();
            fs::write(tasks.join(&name).join("file"), b"x").unwrap();
        }
        fs::write(tasks.join(format!("task-{cid}-file")), b"not a dir").unwrap();

        let outside = dir.path().join("outside");
        fs::create_dir_all(&outside).unwrap();
        fs::write(outside.join("keep"), b"k").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            symlink(&outside, tasks.join(format!("task-{cid}-link"))).unwrap();
        }

        purge_card_artifacts(&cfg, cid);

        for removed in [
            format!("task-{cid}"),
            format!("task-{cid}-wip-1234"),
            format!("myrepo-task-{cid}-wip-1234"),
            format!("repo-task-{cid}"),
        ] {
            assert!(!tasks.join(&removed).exists(), "{removed}");
        }
        for kept in [
            format!("task-{cid}2"),
            format!("xtask-{cid}"),
            "task-other".to_string(),
            format!("task-{cid}-file"),
        ] {
            assert!(tasks.join(&kept).exists(), "{kept}");
        }
        assert!(outside.join("keep").exists());
        #[cfg(unix)]
        assert!(
            tasks
                .join(format!("task-{cid}-link"))
                .symlink_metadata()
                .is_ok()
        );
    }

    #[test]
    fn git_worktree_mainrepo_parses_linked_worktree_gitfile() {
        let dir = tempfile::tempdir().unwrap();
        let main = dir.path().join("main");
        let worktrees = main.join(".git/worktrees/wt");
        fs::create_dir_all(&worktrees).unwrap();
        let target = dir.path().join("repo-task-c1-wip");
        fs::create_dir_all(&target).unwrap();
        fs::write(
            target.join(".git"),
            format!("gitdir: {}\n", worktrees.display()),
        )
        .unwrap();
        assert_eq!(git_worktree_mainrepo(&target), Some(main.clone()));

        fs::write(target.join(".git"), "gitdir: ../nowhere\n").unwrap();
        assert_eq!(git_worktree_mainrepo(&target), None);
        fs::write(target.join(".git"), "not a gitfile\n").unwrap();
        assert_eq!(git_worktree_mainrepo(&target), None);
    }

    #[test]
    fn deleting_a_linked_worktree_prunes_registration_after_rmtree() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = test_config(dir.path());
        fs::create_dir_all(&cfg.tasks_root).unwrap();
        let main = dir.path().join("main");
        let init = Command::new("git").args(["init", "-q"]).arg(&main).status();
        let Ok(status) = init else { return };
        if !status.success() {
            return;
        }
        let commit = Command::new("git")
            .arg("-C")
            .arg(&main)
            .args([
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "init",
            ])
            .status();
        let Ok(status) = commit else { return };
        if !status.success() {
            return;
        }
        let cid = "c1";
        let worktree = cfg.tasks_root.join(format!("repo-task-{cid}-wip"));
        let added = Command::new("git")
            .arg("-C")
            .arg(&main)
            .args(["worktree", "add", "-q", "-b", "wip-test"])
            .arg(&worktree)
            .status();
        let Ok(status) = added else { return };
        if !status.success() {
            return;
        }
        let admin = main.join(".git/worktrees");
        assert_eq!(fs::read_dir(&admin).unwrap().count(), 1);

        purge_card_artifacts(&cfg, cid);

        assert!(!worktree.exists());
        let remaining = fs::read_dir(&admin)
            .map(|entries| entries.count())
            .unwrap_or(0);
        assert_eq!(remaining, 0, "worktree registration pruned");
    }

    #[test]
    fn workspace_cleanup_prunes_child_worktrees_of_a_multi_repo_umbrella() {
        let dir = tempfile::tempdir().unwrap();
        let cfg = test_config(dir.path());
        fs::create_dir_all(&cfg.tasks_root).unwrap();
        let init_repo = |path: &Path| -> bool {
            let status = Command::new("git").args(["init", "-q"]).arg(path).status();
            if !status.is_ok_and(|status| status.success()) {
                return false;
            }
            Command::new("git")
                .arg("-C")
                .arg(path)
                .args([
                    "-c",
                    "user.name=T",
                    "-c",
                    "user.email=t@t",
                    "commit",
                    "-q",
                    "--allow-empty",
                    "-m",
                    "init",
                ])
                .status()
                .is_ok_and(|status| status.success())
        };
        let first = dir.path().join("first");
        let second = dir.path().join("second");
        if !init_repo(&first) || !init_repo(&second) {
            return;
        }
        let umbrella = cfg.tasks_root.join("suite-task-c2-wip");
        fs::create_dir_all(&umbrella).unwrap();
        for (name, repo) in [("first", &first), ("second", &second)] {
            let status = Command::new("git")
                .arg("-C")
                .arg(repo)
                .args(["worktree", "add", "-q", "-b", "wip-test"])
                .arg(umbrella.join(name))
                .status();
            if !status.is_ok_and(|status| status.success()) {
                return;
            }
        }
        assert_eq!(
            fs::read_dir(first.join(".git/worktrees")).unwrap().count(),
            1
        );
        assert_eq!(
            fs::read_dir(second.join(".git/worktrees")).unwrap().count(),
            1
        );

        purge_card_workspace(&cfg, "c2");

        assert!(!umbrella.exists());
        for repo in [&first, &second] {
            assert_eq!(
                fs::read_dir(repo.join(".git/worktrees"))
                    .map(|entries| entries.count())
                    .unwrap_or(0),
                0,
                "{} worktree registration pruned",
                repo.display()
            );
        }
    }
}
