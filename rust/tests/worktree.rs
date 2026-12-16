//! Worktree/scratch provisioning parity with `workspace.ensure_task_workspace`.

use std::collections::HashMap;
use std::path::Path;
use std::process::Command;

use belphegord::config::Config;
use belphegord::preview_support::{TaskRow, preview_workspace};
use belphegord::task_model::branch_placeholder;
use belphegord::workspace_ops::{
    WORKSPACE_PLAN_FILE, WorkspacePlan, ensure_git_exclude, ensure_task_workspace,
    prepare_workspace, read_workspace_plan, rename_branch, save_workspace_plan,
    select_workdir_repos,
};

fn git(cwd: &Path, args: &[&str]) -> String {
    let output = Command::new("git")
        .args([
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@local",
            "-c",
            "commit.gpgsign=false",
        ])
        .args(args)
        .current_dir(cwd)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "git {:?} failed: {}",
        args,
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8_lossy(&output.stdout).trim().to_string()
}

fn init_repo(path: &Path) {
    std::fs::create_dir_all(path).unwrap();
    git(path, &["init", "-q", "-b", "main"]);
    std::fs::write(path.join("README.md"), "hi\n").unwrap();
    git(path, &["add", "README.md"]);
    git(path, &["commit", "-qm", "init"]);
}

fn branch_exists(repo: &Path, name: &str) -> bool {
    !git(repo, &["branch", "--list", name]).is_empty()
}

fn config_for(root: &Path) -> Config {
    let tasks = root.join("tasks");
    let repos = root.join("repos");
    std::fs::create_dir_all(&tasks).unwrap();
    std::fs::create_dir_all(&repos).unwrap();
    let env = HashMap::from([
        (
            "BELPHEGOR_TASKS_ROOT".to_string(),
            tasks.display().to_string(),
        ),
        (
            "BELPHEGOR_REPOS_ROOT".to_string(),
            repos.display().to_string(),
        ),
        (
            "BELPHEGOR_STATE_ROOT".to_string(),
            root.join("state").display().to_string(),
        ),
    ]);
    Config::resolve(&env, &root.join("absent.toml"))
}

fn task(id: &str, title: &str, board: &str, labels: &[&str]) -> TaskRow {
    TaskRow {
        id: id.to_string(),
        title: title.to_string(),
        description: String::new(),
        board_name: board.to_string(),
        labels: labels.iter().map(|label| label.to_string()).collect(),
    }
}

#[test]
fn single_repo_creates_worktree_branch_placeholder_and_reuses_it() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    init_repo(&cfg.repos_root.join("clerk"));
    let row = task("555", "Fix Thing!", "clerk", &[]);
    let placeholder = branch_placeholder("555");
    assert_eq!(placeholder, "wip-cfa1150f");

    let (cwd, ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    let owned = ctx.unwrap();
    assert_eq!(owned.mode, "worktree");
    assert_eq!(owned.name, "clerk");
    assert_eq!(owned.branch, placeholder);
    assert_eq!(owned.base_ref, "main");
    assert_eq!(owned.repo_path, cfg.repos_root.join("clerk"));
    assert!(cwd.starts_with(&cfg.tasks_root));
    assert_eq!(
        cwd.file_name().unwrap().to_string_lossy(),
        format!("clerk-task-555-{placeholder}")
    );
    assert_eq!(
        git(&cwd, &["rev-parse", "--abbrev-ref", "HEAD"]),
        placeholder
    );

    let preview = preview_workspace(&cfg, &row);
    assert_eq!(preview.cwd, cwd);
    assert_eq!(preview.repo_ctx.as_ref().unwrap().branch, placeholder);

    // Reuse keeps the existing worktree and its current branch.
    git(&cwd, &["checkout", "-qb", "my-feature"]);
    let (again_cwd, again_ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    assert_eq!(again_cwd, cwd);
    assert_eq!(again_ctx.unwrap().branch, "my-feature");

    let prepared = prepare_workspace(&cfg, &row, false);
    assert_eq!(prepared.cwd, cwd);
    assert!(prepared.warning.is_none());
    assert_eq!(prepared.repo_ctx.unwrap().branch, "my-feature");
}

#[test]
fn prepare_workspace_failure_falls_back_without_repo_context() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    // A `.git` directory that is not a real repo makes workdir discovery succeed
    // while provisioning fails.
    std::fs::create_dir_all(cfg.repos_root.join("clerk/.git")).unwrap();
    let row = task("555", "Broken", "clerk", &[]);
    let prepared = prepare_workspace(&cfg, &row, false);
    assert!(prepared.repo_ctx.is_none());
    assert!(prepared.repo_path.is_none());
    assert!(prepared.repo_roots.is_empty());
    assert!(
        prepared
            .warning
            .as_deref()
            .unwrap_or("")
            .contains("without repo context")
    );
    assert!(prepared.cwd.is_dir());
}

#[test]
fn taken_placeholder_gets_numeric_suffix_but_keeps_directory_placeholder() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    let repo = cfg.repos_root.join("clerk");
    init_repo(&repo);
    let placeholder = branch_placeholder("555");
    git(&repo, &["branch", &placeholder]);

    let row = task("555", "Anything", "clerk", &[]);
    let (cwd, ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    let owned = ctx.unwrap();
    assert_eq!(owned.branch, format!("{placeholder}-2"));
    assert_eq!(
        git(&cwd, &["rev-parse", "--abbrev-ref", "HEAD"]),
        format!("{placeholder}-2")
    );
    assert!(cwd.ends_with(format!("clerk-task-555-{placeholder}")));
}

#[test]
fn multi_repo_plan_only_creates_no_worktrees_or_branches() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    let api = cfg.repos_root.join("suite").join("api");
    let web = cfg.repos_root.join("suite").join("web");
    init_repo(&api);
    init_repo(&web);
    let row = task("777", "Cross fix", "suite", &[]);
    let placeholder = branch_placeholder("777");

    let (cwd, ctx) = ensure_task_workspace(&cfg, &row, true).unwrap();
    let owned = ctx.unwrap();
    assert!(owned.multi_repo);
    assert_eq!(owned.mode, "worktree");
    assert_eq!(owned.name, "suite");
    assert_eq!(owned.repo_path, cfg.repos_root.join("suite"));
    assert!(owned.repos.is_empty());
    assert_eq!(owned.branch, placeholder);
    assert!(cwd.starts_with(&cfg.tasks_root));
    assert!(!cwd.join("api").exists());
    assert!(!cwd.join("web").exists());
    assert!(!branch_exists(&api, &placeholder));
    assert!(!branch_exists(&web, &placeholder));
    assert_eq!(owned.candidate_roots, vec![api.clone(), web.clone()]);
    let prepared = prepare_workspace(&cfg, &row, true);
    assert!(prepared.repo_roots.is_empty());
    assert_eq!(prepared.readonly_roots, vec![api.clone(), web.clone()]);
}

#[test]
fn multi_repo_non_plan_creates_worktree_only_for_selected_repo() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    let api = cfg.repos_root.join("suite").join("api");
    let web = cfg.repos_root.join("suite").join("web");
    init_repo(&api);
    init_repo(&web);
    let row = task("777", "Cross fix", "suite", &[]);
    let placeholder = branch_placeholder("777");

    let (umbrella, _) = ensure_task_workspace(&cfg, &row, true).unwrap();
    let selected = select_workdir_repos(&cfg, &row, &["api".to_string()]).unwrap();
    assert_eq!(selected, vec!["api"]);
    save_workspace_plan(
        &umbrella,
        &WorkspacePlan {
            repos: selected,
            branch: Some("suite-fix".to_string()),
        },
    )
    .unwrap();

    let (cwd, ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    assert_eq!(cwd, umbrella);
    let owned = ctx.unwrap();
    assert!(owned.multi_repo);
    assert_eq!(owned.repo_path, cfg.repos_root.join("suite"));
    assert_eq!(owned.branch, placeholder);
    assert_eq!(owned.repos.len(), 1);
    assert_eq!(owned.repos[0].name, "api");
    assert_eq!(owned.repos[0].branch, placeholder);
    assert_eq!(owned.repos[0].worktree, cwd.join("api"));
    assert!(cwd.join("api").join(".git").exists());
    assert!(!cwd.join("web").exists());
    assert!(branch_exists(&api, &placeholder));
    assert!(!branch_exists(&web, &placeholder));
    assert!(!branch_exists(&web, "suite-fix"));

    let prepared = prepare_workspace(&cfg, &row, false);
    assert_eq!(prepared.cwd, cwd);
    assert!(prepared.warning.is_none());
    assert_eq!(prepared.repo_path, Some(cfg.repos_root.join("suite")));
    assert_eq!(prepared.repo_roots, vec![api.clone()]);
    assert!(prepared.readonly_roots.is_empty());
    let rctx = prepared.repo_ctx.unwrap();
    assert!(rctx.multi_repo);
    assert_eq!(rctx.branch, placeholder);
    assert_eq!(rctx.repos.len(), 1);
    assert_eq!(rctx.repos[0].name, "api");
    assert_eq!(rctx.repos[0].branch, placeholder);

    // The saved plan branch is applied through rename_branch validation later.
    let planned = read_workspace_plan(&cwd).unwrap().branch.unwrap();
    assert_eq!(planned, "suite-fix");
    let renamed = rename_branch(&cwd, &Some(rctx), "777", "Cross fix", &planned, true);
    assert!(renamed.ok);
    assert!(renamed.changed);
    assert_eq!(renamed.branch.as_deref(), Some("suite-fix"));
    assert_eq!(renamed.changed_repos, vec!["api".to_string()]);
    assert_eq!(
        git(&cwd.join("api"), &["rev-parse", "--abbrev-ref", "HEAD"]),
        "suite-fix"
    );
    assert!(!cwd.join("web").exists());
    assert!(!branch_exists(&web, "suite-fix"));
}

#[test]
fn multi_repo_non_plan_without_selection_creates_no_worktrees() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    let api = cfg.repos_root.join("suite").join("api");
    let web = cfg.repos_root.join("suite").join("web");
    init_repo(&api);
    init_repo(&web);
    let row = task("777", "Cross fix", "suite", &[]);
    let placeholder = branch_placeholder("777");

    let (cwd, ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    let owned = ctx.unwrap();
    assert!(owned.multi_repo);
    assert_eq!(owned.repo_path, cfg.repos_root.join("suite"));
    assert_eq!(owned.branch, placeholder);
    assert!(owned.repos.is_empty());
    assert!(cwd.starts_with(&cfg.tasks_root));
    assert!(!cwd.join("api").exists());
    assert!(!cwd.join("web").exists());
    assert!(!branch_exists(&api, &placeholder));
    assert!(!branch_exists(&web, &placeholder));
    let prepared = prepare_workspace(&cfg, &row, false);
    assert!(prepared.repo_roots.is_empty());
    assert_eq!(prepared.readonly_roots, vec![api.clone(), web.clone()]);
}

#[test]
fn multi_repo_existing_worktree_reused_when_plan_metadata_removed() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    let api = cfg.repos_root.join("suite").join("api");
    let web = cfg.repos_root.join("suite").join("web");
    init_repo(&api);
    init_repo(&web);
    let row = task("778", "Keep worktree", "suite", &[]);
    let placeholder = branch_placeholder("778");

    let (umbrella, _) = ensure_task_workspace(&cfg, &row, true).unwrap();
    save_workspace_plan(
        &umbrella,
        &WorkspacePlan {
            repos: vec!["api".to_string()],
            branch: Some("api-feature".to_string()),
        },
    )
    .unwrap();
    let (cwd, ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    assert_eq!(cwd, umbrella);
    let owned = ctx.unwrap();
    assert_eq!(owned.repos.len(), 1);
    assert_eq!(owned.repos[0].branch, placeholder);
    assert!(branch_exists(&api, &placeholder));

    // Apply the planned branch before removing metadata; reuse must keep it.
    let renamed = rename_branch(
        &cwd,
        &Some(owned.to_repo_ctx()),
        "778",
        "Keep worktree",
        "api-feature",
        true,
    );
    assert!(renamed.ok);
    assert!(renamed.changed);

    std::fs::remove_file(umbrella.join(WORKSPACE_PLAN_FILE)).unwrap();
    let (again_cwd, again_ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    assert_eq!(again_cwd, cwd);
    let owned = again_ctx.unwrap();
    assert_eq!(owned.repos.len(), 1);
    assert_eq!(owned.repos[0].name, "api");
    assert_eq!(owned.repos[0].branch, "api-feature");
    assert_eq!(owned.repos[0].worktree, cwd.join("api"));
    assert!(!cwd.join("web").exists());
    assert!(!branch_exists(&api, &placeholder));
    assert!(!branch_exists(&web, &placeholder));
    assert!(!branch_exists(&web, "api-feature"));
    assert_eq!(
        git(&cwd.join("api"), &["rev-parse", "--abbrev-ref", "HEAD"]),
        "api-feature"
    );
}

#[test]
fn multi_repo_selection_change_reuses_existing_worktree_and_adds_only_selected() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    let api = cfg.repos_root.join("suite").join("api");
    let web = cfg.repos_root.join("suite").join("web");
    let docs = cfg.repos_root.join("suite").join("docs");
    init_repo(&api);
    init_repo(&web);
    init_repo(&docs);
    let row = task("779", "Change selection", "suite", &[]);
    let placeholder = branch_placeholder("779");

    let (umbrella, _) = ensure_task_workspace(&cfg, &row, true).unwrap();
    save_workspace_plan(
        &umbrella,
        &WorkspacePlan {
            repos: vec!["api".to_string()],
            branch: None,
        },
    )
    .unwrap();
    let (cwd, ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    let owned = ctx.unwrap();
    assert_eq!(owned.repos.len(), 1);
    assert_eq!(owned.repos[0].name, "api");
    assert_eq!(owned.repos[0].branch, placeholder);

    save_workspace_plan(
        &umbrella,
        &WorkspacePlan {
            repos: vec!["web".to_string()],
            branch: Some("web-feature".to_string()),
        },
    )
    .unwrap();
    let (again_cwd, again_ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    assert_eq!(again_cwd, cwd);
    let owned = again_ctx.unwrap();
    assert_eq!(
        owned
            .repos
            .iter()
            .map(|entry| entry.name.as_str())
            .collect::<Vec<_>>(),
        vec!["api", "web"]
    );
    assert_eq!(owned.repos[0].branch, placeholder);
    assert_eq!(owned.repos[1].branch, placeholder);
    assert_eq!(owned.repos[0].worktree, cwd.join("api"));
    assert_eq!(owned.repos[1].worktree, cwd.join("web"));
    assert!(branch_exists(&web, &placeholder));
    assert!(!cwd.join("docs").exists());
    assert!(!branch_exists(&docs, "web-feature"));
    assert!(!branch_exists(&docs, &placeholder));
    let prepared = prepare_workspace(&cfg, &row, false);
    assert_eq!(prepared.repo_roots, vec![api.clone(), web.clone()]);
    assert!(prepared.readonly_roots.is_empty());

    let preview = preview_workspace(&cfg, &row);
    let rctx = preview.repo_ctx.unwrap();
    assert_eq!(
        rctx.repos
            .iter()
            .map(|repo| (repo.name.as_str(), repo.branch.as_str()))
            .collect::<Vec<_>>(),
        vec![("api", placeholder.as_str()), ("web", placeholder.as_str())]
    );
}

#[test]
fn legacy_in_place_label_follows_board_worktree_mode() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    let repo = cfg.repos_root.join("clerk");
    init_repo(&repo);
    let row = task("555", "T", "clerk", &["in-place"]);

    let (cwd, ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    let owned = ctx.unwrap();
    assert_eq!(owned.mode, "worktree");
    assert_eq!(owned.branch, branch_placeholder("555"));
    assert_eq!(owned.repo_path, repo);
    assert!(cwd.starts_with(&cfg.tasks_root));
    assert!(cwd.ends_with(format!("clerk-task-555-{}", branch_placeholder("555"))));
}

#[test]
fn scratch_creates_git_repo_and_shared_excludes_idempotently() {
    let dir = tempfile::tempdir().unwrap();
    let cfg = config_for(dir.path());
    let row = task("555", "Fix Thing", "General", &[]);

    let (cwd, ctx) = ensure_task_workspace(&cfg, &row, false).unwrap();
    assert!(ctx.is_none());
    assert!(cwd.starts_with(&cfg.tasks_root));
    assert!(cwd.ends_with("task-555-fix-thing"));
    assert!(cwd.join(".git").exists());
    assert_eq!(
        git(&cwd, &["log", "-1", "--pretty=%s"]),
        "start (files present before git tracking)"
    );

    ensure_git_exclude(&cwd, ".agents/");
    ensure_git_exclude(&cwd, ".agents/");
    ensure_git_exclude(&cwd, ".kanban-attachments/");
    let exclude = cwd.join(".git/info/exclude");
    let text = std::fs::read_to_string(&exclude).unwrap();
    assert_eq!(text.matches(".agents/").count(), 1);
    assert_eq!(text.matches(".kanban-attachments/").count(), 1);

    let prepared = prepare_workspace(&cfg, &row, false);
    assert_eq!(prepared.cwd, cwd);
    assert!(prepared.repo_ctx.is_none());
    assert!(prepared.repo_roots.is_empty());
    assert!(prepared.warning.is_none());
}
