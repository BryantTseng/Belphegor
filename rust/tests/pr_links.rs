//! PR-links parity and behavior tests (`belphegor/pr_links.py`).
//!
use std::collections::HashMap;
use std::ffi::OsString;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::Command;
use std::sync::{Mutex, MutexGuard};
use std::time::Duration;

use belphegord::{pr_links, reports};
use serde_json::{Map, Value, json};

const NOW: f64 = 1_767_268_800.0; // 2026-01-01T12:00:00Z

fn mode_of(path: &Path) -> String {
    format!(
        "{:04o}",
        path.metadata().unwrap().permissions().mode() & 0o777
    )
}

fn eval_env(value: Option<&Value>) -> Option<HashMap<String, String>> {
    let map = value?.as_object()?;
    let mut env = HashMap::new();
    for (key, item) in map {
        if let Some(text) = item.as_str() {
            env.insert(key.clone(), text.to_string());
        }
    }
    Some(env)
}

fn normalize_updated_at(raw: &str) -> String {
    let key = "\"updated_at\": \"";
    if let Some(pos) = raw.find(key) {
        let start = pos + key.len();
        if let Some(end) = raw[start..].find('"') {
            let mut out = String::new();
            out.push_str(&raw[..start]);
            out.push_str("<ts>");
            out.push_str(&raw[start + end..]);
            return out;
        }
    }
    raw.to_string()
}

// --- fake external commands -------------------------------------------------

static PATH_LOCK: Mutex<()> = Mutex::new(());

struct PathGuard {
    old: Option<OsString>,
    _lock: MutexGuard<'static, ()>,
}

impl Drop for PathGuard {
    fn drop(&mut self) {
        // SAFETY: PATH_LOCK serializes PATH mutation across this test binary.
        unsafe {
            match &self.old {
                Some(old) => std::env::set_var("PATH", old),
                None => std::env::remove_var("PATH"),
            }
        }
    }
}

fn prepend_path(dir: &Path) -> PathGuard {
    let lock = PATH_LOCK.lock().unwrap_or_else(|err| err.into_inner());
    let old = std::env::var_os("PATH");
    let base = old
        .as_ref()
        .map(|value| value.to_string_lossy().into_owned())
        .unwrap_or_default();
    let new_path = format!("{}:{base}", dir.display());
    // SAFETY: PATH_LOCK is held for the guard's lifetime.
    unsafe { std::env::set_var("PATH", new_path) };
    PathGuard { old, _lock: lock }
}

fn write_script(dir: &Path, name: &str, body: &str) {
    let path = dir.join(name);
    fs::write(&path, body).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
}

fn git(dir: &Path, args: &[&str]) {
    let status = Command::new("git")
        .arg("-C")
        .arg(dir)
        .args(args)
        .status()
        .unwrap();
    assert!(status.success(), "git {args:?} failed");
}

fn make_repo(dir: &Path, origin: &str, branch: &str) {
    fs::create_dir_all(dir).unwrap();
    git(dir, &["init", "-q"]);
    git(dir, &["config", "user.email", "test@example.test"]);
    git(dir, &["config", "user.name", "Test"]);
    git(dir, &["remote", "add", "origin", origin]);
    fs::write(dir.join("README"), "hello\n").unwrap();
    git(dir, &["add", "README"]);
    git(dir, &["commit", "-qm", "init"]);
    git(dir, &["checkout", "-qb", branch]);
}

fn script_log(path: &Path) -> String {
    fs::read_to_string(path).unwrap_or_default()
}

// --- parity fixture ---------------------------------------------------------

#[test]
fn fixture_matches_python() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"));
    let fixture_path = root.join("tests/fixtures/pr_links_parity.json");
    let fixture: Value = serde_json::from_str(&fs::read_to_string(&fixture_path).unwrap()).unwrap();

    for case in fixture["parse"].as_array().unwrap() {
        let actual =
            serde_json::to_value(pr_links::parse_pr_url(case["input"].as_str().unwrap())).unwrap();
        assert_eq!(
            serde_json::to_string(&actual).unwrap(),
            serde_json::to_string(&case["expect"]).unwrap(),
            "parse {:?}",
            case["input"]
        );
    }
    for case in fixture["normalize"].as_array().unwrap() {
        let actual = match pr_links::normalize_pr_url(case["input"].as_str().unwrap()) {
            Some(url) => Value::String(url),
            None => Value::Null,
        };
        assert_eq!(actual, case["expect"], "normalize {:?}", case["input"]);
    }
    for case in fixture["find"].as_array().unwrap() {
        let actual = json!(pr_links::find_pr_urls(case["input"].as_str().unwrap()));
        assert_eq!(actual, case["expect"], "find {:?}", case["input"]);
    }
    for case in fixture["pr_repo"].as_array().unwrap() {
        let actual = pr_links::pr_repo(case["input"].as_str().unwrap());
        assert_eq!(json!(actual), case["expect"], "pr_repo {:?}", case["input"]);
    }
    for case in fixture["canonical"].as_array().unwrap() {
        let actual = match pr_links::canonical_pr_comment_url(case["input"].as_str().unwrap()) {
            Some(url) => Value::String(url),
            None => Value::Null,
        };
        assert_eq!(actual, case["expect"], "canonical {:?}", case["input"]);
    }
    for case in fixture["merge"].as_array().unwrap() {
        let groups: Vec<Vec<Value>> = case["groups"]
            .as_array()
            .unwrap()
            .iter()
            .map(|group| group.as_array().unwrap().clone())
            .collect();
        let refs: Vec<&[Value]> = groups.iter().map(Vec::as_slice).collect();
        let actual = Value::Array(pr_links::merge_links(&refs));
        assert_eq!(
            serde_json::to_string(&actual).unwrap(),
            serde_json::to_string(&case["expect"]).unwrap(),
            "merge {:?}",
            case["name"]
        );
    }
    for case in fixture["secret_values"].as_array().unwrap() {
        let env = eval_env(case.get("env"));
        let actual = json!(pr_links::secret_values(env.as_ref()));
        assert_eq!(actual, case["expect"], "secret_values {:?}", case["name"]);
    }
    for case in fixture["redact"].as_array().unwrap() {
        let env = eval_env(case.get("env"));
        let actual = pr_links::redact(case["text"].as_str().unwrap(), env.as_ref());
        assert_eq!(json!(actual), case["expect"], "redact {:?}", case["name"]);
    }
    for case in fixture["parse_remote"].as_array().unwrap() {
        let actual =
            serde_json::to_value(pr_links::parse_remote_url(case["input"].as_str().unwrap()))
                .unwrap();
        assert_eq!(
            serde_json::to_string(&actual).unwrap(),
            serde_json::to_string(&case["expect"]).unwrap(),
            "parse_remote {:?}",
            case["input"]
        );
    }
    for case in fixture["should_sync"].as_array().unwrap() {
        let state = pr_links::PrLinkState {
            task_id: "t1".to_string(),
            links: Vec::new(),
            last_checked_at: case["last_checked_at"].as_str().map(str::to_string),
            last_error: None,
        };
        let now = pr_links::parse_iso(case["now"].as_str().unwrap());
        let interval = case["interval"].as_i64().unwrap();
        let actual = pr_links::should_sync(
            "t1",
            Path::new("/nonexistent-reports"),
            now,
            Some(interval),
            Some(&state),
        );
        assert_eq!(
            json!(actual),
            case["expect"],
            "should_sync {:?}",
            case["name"]
        );
    }
    for case in fixture["sidecar"].as_array().unwrap() {
        let task_id = case["task_id"].as_str().unwrap();
        let tmp = tempfile::tempdir().unwrap();
        let reports = tmp.path().join("reports");
        if let Some(initial) = case["initial"].as_str() {
            fs::create_dir_all(&reports).unwrap();
            fs::write(pr_links::sidecar_path(&reports, task_id), initial).unwrap();
        }
        let op = case["op"].as_str().unwrap();
        let mut path = None;
        match op {
            "load" => {}
            "save_pr_links" => {
                let links = case["links"].as_array().unwrap().clone();
                path = Some(pr_links::save_pr_links(&reports, task_id, &links).unwrap());
            }
            "save_state" => {
                let links = case["links"].as_array().unwrap().clone();
                let last_checked_at = case["last_checked_at"].as_str();
                let last_error = case["last_error"].as_str();
                path = Some(
                    pr_links::save_pr_link_state(
                        &reports,
                        task_id,
                        &links,
                        last_checked_at,
                        last_error,
                    )
                    .unwrap(),
                );
            }
            other => panic!("unknown sidecar op {other}"),
        }
        let state = pr_links::load_pr_link_state(&reports, task_id);
        assert_eq!(
            serde_json::to_string(&state.to_value()).unwrap(),
            serde_json::to_string(&case["expect_state"]).unwrap(),
            "sidecar state {:?}",
            case["name"]
        );
        if let Some(expected_bytes) = case["expect_bytes"].as_str() {
            let actual_path = path.unwrap();
            let raw = fs::read_to_string(&actual_path).unwrap();
            assert_eq!(
                normalize_updated_at(&raw),
                expected_bytes,
                "sidecar bytes {:?}",
                case["name"]
            );
            assert_eq!(mode_of(&actual_path), case["expect_mode"], "sidecar mode");
            let leftovers: Vec<String> = fs::read_dir(&reports)
                .unwrap()
                .flatten()
                .map(|entry| entry.file_name().to_string_lossy().into_owned())
                .filter(|name| name.ends_with(".tmp"))
                .collect();
            assert!(leftovers.is_empty(), "leftover tmp files: {leftovers:?}");
        }
    }
}

// --- unit tests -------------------------------------------------------------

#[test]
fn parse_merge_redaction_edges() {
    assert_eq!(
        pr_links::normalize_pr_url("(https://github.com/o/r/pull/5),").as_deref(),
        Some("https://github.com/o/r/pull/5")
    );
    assert_eq!(
        pr_links::normalize_pr_url("http://GitHub.com/o/r/pull/0005").as_deref(),
        Some("http://github.com/o/r/pull/5")
    );
    assert_eq!(pr_links::pr_repo("not a url"), "");
    assert_eq!(
        pr_links::parse_remote_url("git@ghe.example.com:org/repo.git")
            .unwrap()
            .slug,
        "org/repo"
    );
    assert!(pr_links::parse_remote_url("/local/repo").is_none());

    let merged = pr_links::merge_links(&[
        &[
            json!({"url": "https://github.com/o/r/pull/5", "repo": "o/r", "branch": "a", "first_seen_at": "2026-01-02T00:00:00+00:00", "announced": false}),
        ],
        &[
            json!({"url": "https://github.com/o/r/pull/5#c", "branch": "b", "first_seen_at": "2026-01-01T00:00:00+00:00", "announced": true}),
        ],
    ]);
    assert_eq!(merged.len(), 1);
    assert_eq!(merged[0]["branch"], "b");
    assert_eq!(merged[0]["first_seen_at"], "2026-01-01T00:00:00+00:00");
    assert_eq!(merged[0]["announced"], true);
    assert_eq!(merged[0]["source"], "gh");

    let token = format!("ghp_{}", "a".repeat(30));
    let env = HashMap::from([("GH_TOKEN".to_string(), token.clone())]);
    let redacted = pr_links::redact(&format!("failed {token}"), Some(&env));
    assert_eq!(redacted, "failed ***");
    let gh_env = pr_links::gh_env(Some(&HashMap::from([(
        "GH_TOKEN".to_string(),
        token.clone(),
    )])));
    assert_eq!(
        gh_env.get("GH_TOKEN").map(String::as_str),
        Some(token.as_str())
    );
    assert_eq!(
        pr_links::canonical_pr_comment_url(
            "see 🔗 pull request: https://github.com/o/r/pull/5 now"
        ),
        Some("https://github.com/o/r/pull/5".to_string())
    );
}

#[test]
fn sidecar_modes_legacy_and_failed_write_cleanup() {
    let tmp = tempfile::tempdir().unwrap();
    let reports = tmp.path().join("reports");
    let link = json!({
        "url": "https://github.com/o/r/pull/5",
        "repo": "o/r",
        "branch": "fix/é",
        "state": "open",
        "source": "gh",
        "first_seen_at": "2026-01-01T00:00:00+00:00",
        "announced": true
    });
    let path = pr_links::save_pr_links(&reports, "t1", &[link]).unwrap();
    assert_eq!(path, reports.join("t1.prs.json"));
    assert_eq!(mode_of(&path), "0600");
    let raw = fs::read_to_string(&path).unwrap();
    assert!(raw.contains("\"branch\": \"fix/é\""), "{raw}");
    assert!(raw.ends_with('\n'));
    let leftovers = fs::read_dir(&reports)
        .unwrap()
        .flatten()
        .filter(|entry| entry.file_name().to_string_lossy().ends_with(".tmp"))
        .count();
    assert_eq!(leftovers, 0);

    fs::write(
        reports.join("t2.prs.json"),
        r#"[{"url": "https://github.com/o/r/pull/7"}]"#,
    )
    .unwrap();
    let legacy = pr_links::load_pr_links(&reports, "t2");
    assert_eq!(legacy[0]["announced"], true);

    fs::write(reports.join("t3.prs.json"), "{not json").unwrap();
    assert!(pr_links::load_pr_links(&reports, "t3").is_empty());

    // A destination directory makes rename fail; the temp file must be removed.
    let blocked = reports.join("t4.prs.json");
    fs::create_dir_all(&blocked).unwrap();
    assert!(pr_links::save_pr_links(&reports, "t4", &[]).is_err());
    let leftovers = fs::read_dir(&reports)
        .unwrap()
        .flatten()
        .filter(|entry| entry.file_name().to_string_lossy().ends_with(".tmp"))
        .count();
    assert_eq!(leftovers, 0);
}

#[test]
fn expected_branches_worktree_marker_and_legacy_refs() {
    let tmp = tempfile::tempdir().unwrap();
    let repo = tmp.path().join("repo-task-abc123-fix");
    make_repo(&repo, "git@github.com:acme/widget.git", "main");
    let task_dir = tmp.path().join("repo-task-abc123-fix-login");
    git(
        &repo,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "fix-login",
            task_dir.to_str().unwrap(),
        ],
    );
    git(&repo, &["branch", "kanban/abc123-old"]);
    git(&repo, &["branch", "unrelated"]);
    let branches = pr_links::expected_task_branches(&repo, "abc123", None);
    assert!(branches.contains(&"fix-login".to_string()));
    assert!(branches.contains(&"kanban/abc123-old".to_string()));
    assert!(!branches.contains(&"unrelated".to_string()));
    assert_eq!(
        pr_links::current_branch(&repo, None).as_deref(),
        Some("main")
    );
}

#[test]
fn infer_cwd_uses_pattern_order() {
    let tmp = tempfile::tempdir().unwrap();
    for name in [
        "repo-task-abc123-wip",
        "repo-task-abc123",
        "task-abc123-slug",
    ] {
        fs::create_dir_all(tmp.path().join(name)).unwrap();
    }
    assert_eq!(
        pr_links::infer_cwd(tmp.path(), "abc123").unwrap(),
        tmp.path().join("repo-task-abc123-wip")
    );
}

#[test]
fn fake_gh_sync_open_merged_closed_throttle_and_errors() {
    let tmp = tempfile::tempdir().unwrap();
    let bin = tmp.path().join("bin");
    fs::create_dir_all(&bin).unwrap();
    let log = tmp.path().join("gh.log");
    let script = format!(
        r#"#!/bin/sh
printf '%s\n' "$*" >> '{log}'
if [ "$1" = "repo" ]; then
  exit 1
fi
case "$*" in
  *"--head fix-sync"*)
    printf '%s' '[{{"url":"https://github.com/acme/widget/pull/1","headRefName":"fix-sync","state":"OPEN","createdAt":"2026-01-01T00:00:00Z"}}]'
    ;;
  *"--head merged"*)
    printf '%s' '[{{"url":"https://github.com/acme/widget/pull/2","headRefName":"merged","state":"MERGED"}}]'
    ;;
  *"--head closed"*)
    printf '%s' '[{{"url":"https://github.com/acme/widget/pull/3","headRefName":"closed","state":"CLOSED"}}]'
    ;;
  *) printf '[]' ;;
esac
"#,
        log = log.display()
    );
    write_script(&bin, "gh", &script);
    let repo = tmp.path().join("repo");
    make_repo(&repo, "git@github.com:acme/widget.git", "fix-sync");
    let reports = tmp.path().join("reports");

    let _guard = prepend_path(&bin);
    let first = pr_links::sync_pr_links(
        "task1",
        &reports,
        None,
        None,
        Some(&repo),
        false,
        None,
        Some(NOW),
        Some(900),
    );
    assert_eq!(first.len(), 1);
    assert_eq!(first[0]["state"], "open");
    assert_eq!(first[0]["branch"], "fix-sync");
    let state = pr_links::load_pr_link_state(&reports, "task1");
    assert_eq!(state.last_error, None);
    assert_eq!(
        state.last_checked_at.as_deref(),
        Some("2026-01-01T12:00:00+00:00")
    );
    let calls_after_first = script_log(&log).lines().count();

    // Throttled second call does not invoke gh.
    let second = pr_links::sync_pr_links(
        "task1",
        &reports,
        None,
        None,
        Some(&repo),
        false,
        None,
        Some(NOW + 60.0),
        Some(900),
    );
    assert_eq!(second.len(), 1);
    assert_eq!(script_log(&log).lines().count(), calls_after_first);

    // Forced call bypasses throttle.
    let third = pr_links::sync_pr_links(
        "task1",
        &reports,
        None,
        None,
        Some(&repo),
        true,
        None,
        Some(NOW + 61.0),
        Some(900),
    );
    assert_eq!(third.len(), 1);
    assert_eq!(script_log(&log).lines().count(), calls_after_first + 1);

    let (merged, errors) =
        pr_links::list_branch_prs(&repo, "merged", Some("acme/widget"), 100, None);
    assert!(errors.is_empty());
    assert_eq!(merged[0]["state"], "merged");
    let (closed, errors) =
        pr_links::list_branch_prs(&repo, "closed", Some("acme/widget"), 100, None);
    assert!(errors.is_empty());
    assert_eq!(closed[0]["state"], "closed");

    // Errors: retried once, redacted, persisted in last_error, never raised.
    let token = format!("ghp_{}", "b".repeat(30));
    let fail_script = format!(
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{log}'\necho 'not logged in for token {token}' >&2\nexit 1\n",
        log = log.display()
    );
    write_script(&bin, "gh", &fail_script);
    let env = HashMap::from([("GH_TOKEN".to_string(), token.clone())]);
    let calls_before_fail = script_log(&log).lines().count();
    let failed = pr_links::sync_pr_links(
        "task2",
        &reports,
        None,
        None,
        Some(&repo),
        true,
        Some(&env),
        Some(NOW),
        Some(900),
    );
    assert!(failed.is_empty());
    let calls_after_fail = script_log(&log).lines().count();
    assert_eq!(calls_after_fail - calls_before_fail, 2);
    let state = pr_links::load_pr_link_state(&reports, "task2");
    let last_error = state.last_error.unwrap();
    assert!(last_error.contains("not logged in"), "{last_error}");
    assert!(last_error.contains("***"), "{last_error}");
    assert!(!last_error.contains(&token));
    assert!(last_error.contains("failed"), "{last_error}");

    // Reply markers are collected even when gh fails.
    let (links, errors) = pr_links::collect_pr_links(
        "abc123",
        None,
        Some(&repo),
        "Done. PR_URL: https://github.com/o/r/pull/9.",
        Some(NOW),
        Some(&env),
    );
    assert_eq!(links.len(), 1);
    assert_eq!(links[0]["source"], "reply");
    assert_eq!(links[0]["number"], 9);
    assert!(!errors.is_empty());
    std::thread::sleep(Duration::from_millis(1));
}

#[test]
fn fork_and_upstream_heads_are_queried() {
    let tmp = tempfile::tempdir().unwrap();
    let bin = tmp.path().join("bin");
    fs::create_dir_all(&bin).unwrap();
    let log = tmp.path().join("gh.log");
    let script = format!(
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{}'\nprintf '[]'\n",
        log.display()
    );
    write_script(&bin, "gh", &script);
    let repo = tmp.path().join("repo");
    make_repo(&repo, "git@github.com:alice/widget.git", "main");
    git(
        &repo,
        &["remote", "add", "upstream", "git@github.com:bob/widget.git"],
    );
    git(
        &repo,
        &["remote", "add", "fork", "git@github.com:carol/widget.git"],
    );
    let _guard = prepend_path(&bin);
    let ctx = pr_links::PrRepoCtx {
        branch: Some("kanban/x".to_string()),
        repo_path: None,
        repos: Vec::new(),
    };
    let (_links, errors) =
        pr_links::collect_pr_links("abc123", Some(&ctx), Some(&repo), "", Some(NOW), None);
    assert!(errors.is_empty(), "{errors:?}");
    let text = script_log(&log);
    assert!(text.contains("--head kanban/x"), "{text}");
    assert!(text.contains("--head carol:kanban/x"), "{text}");
    assert!(text.contains("--head alice:kanban/x"), "{text}");
    assert!(text.contains("--repo alice/widget"), "{text}");
    assert!(text.contains("--repo bob/widget"), "{text}");
}

#[test]
fn stale_helper_skips_done_and_backlog() {
    let tmp = tempfile::tempdir().unwrap();
    let reports = tmp.path().join("reports");
    let done = pr_links::StalePrTask {
        id: "done1".to_string(),
        done: true,
        ..Default::default()
    };
    let backlog = pr_links::StalePrTask {
        id: "backlog1".to_string(),
        bucket: Some("Backlog".to_string()),
        cwd: Some(tmp.path().to_path_buf()),
        ..Default::default()
    };
    // No workspace/repo for do1 => skipped without writing.
    let do1 = pr_links::StalePrTask {
        id: "do1".to_string(),
        bucket: Some("doing".to_string()),
        ..Default::default()
    };
    let result = pr_links::sync_stale_pr_links(
        &[done, backlog, do1],
        &reports,
        Some(tmp.path()),
        None,
        Some(NOW),
        Some(900),
        true,
    );
    assert!(result.is_empty());
    let map: Map<String, Value> = Map::new();
    assert!(map.is_empty());
}

#[test]
fn protected_current_branch_is_never_queried() {
    let tmp = tempfile::tempdir().unwrap();
    let bin = tmp.path().join("bin");
    fs::create_dir_all(&bin).unwrap();
    let log = tmp.path().join("gh.log");
    let script = format!(
        r#"#!/bin/sh
printf '%s\n' "$*" >> '{log}'
if [ "$1" = "repo" ]; then exit 1; fi
case "$*" in
  *"--head feat-x"*)
    printf '%s' '[{{"url":"https://github.com/acme/widget/pull/7","headRefName":"feat-x","state":"OPEN"}}]'
    ;;
  *) printf '[]' ;;
esac
"#,
        log = log.display()
    );
    write_script(&bin, "gh", &script);
    let repo = tmp.path().join("repo");
    make_repo(&repo, "git@github.com:acme/widget.git", "main");
    let _guard = prepend_path(&bin);
    let ctx = pr_links::PrRepoCtx {
        branch: Some("feat-x".to_string()),
        repo_path: None,
        repos: Vec::new(),
    };
    let (links, errors) =
        pr_links::collect_pr_links("abc123", Some(&ctx), Some(&repo), "", Some(NOW), None);
    assert!(errors.is_empty(), "{errors:?}");
    assert_eq!(links.len(), 1);
    assert_eq!(links[0]["branch"], "feat-x");
    let text = script_log(&log);
    assert!(text.contains("--head feat-x"), "{text}");
    assert!(!text.contains("--head main"), "{text}");
}

#[test]
fn protected_only_target_is_skipped() {
    let tmp = tempfile::tempdir().unwrap();
    let repo = tmp.path().join("repo");
    make_repo(&repo, "git@github.com:acme/widget.git", "main");
    let targets = pr_links::workspace_targets(None, Some(&repo), "abc123", None);
    assert!(targets.is_empty(), "{targets:?}");
    let ctx = pr_links::PrRepoCtx {
        branch: Some(" MASTER ".to_string()),
        repo_path: Some(repo.clone()),
        repos: Vec::new(),
    };
    let targets = pr_links::workspace_targets(Some(&ctx), None, "abc123", None);
    assert!(targets.is_empty(), "{targets:?}");
}

#[test]
fn sidecar_and_reports_loader_drop_gh_protected_links() {
    let tmp = tempfile::tempdir().unwrap();
    let reports_dir = tmp.path().join("reports");
    fs::create_dir_all(&reports_dir).unwrap();
    let payload = json!({
        "task_id": "taskp",
        "links": [
            {"url": "https://github.com/acme/widget/pull/1", "repo": "acme/widget", "number": 1, "branch": "main", "state": "merged", "source": "gh"},
            {"url": "https://github.com/acme/widget/pull/2", "repo": "acme/widget", "number": 2, "branch": " Trunk ", "state": "open", "source": "gh"},
            {"url": "https://github.com/acme/widget/pull/3", "repo": "acme/widget", "number": 3, "branch": "feat-x", "state": "open", "source": "gh"},
            {"url": "https://github.com/acme/widget/pull/4", "repo": "acme/widget", "number": 4, "branch": "main", "state": "open", "source": "reply"},
            {"url": "https://github.com/acme/widget/pull/5", "repo": "acme/widget", "number": 5, "branch": "main", "state": "open"}
        ]
    });
    fs::write(
        pr_links::sidecar_path(&reports_dir, "taskp"),
        serde_json::to_string(&payload).unwrap(),
    )
    .unwrap();
    let state = pr_links::load_pr_link_state(&reports_dir, "taskp");
    let urls: Vec<&str> = state
        .links
        .iter()
        .filter_map(|link| link.get("url").and_then(Value::as_str))
        .collect();
    assert_eq!(
        urls,
        vec![
            "https://github.com/acme/widget/pull/3",
            "https://github.com/acme/widget/pull/4",
            "https://github.com/acme/widget/pull/5",
        ]
    );
    let report_state = reports::load_pr_link_state(&reports_dir, "taskp");
    let report_urls: Vec<&str> = report_state["links"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|link| link.get("url").and_then(Value::as_str))
        .collect();
    assert_eq!(report_urls, urls);
}
