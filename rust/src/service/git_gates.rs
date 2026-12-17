//! Bridge-side DONE gate git queries (`belphegor/workspace.py:755-826`).
//!
//! `commits_ahead` counts commits on HEAD not on an explicit base ref;
//! `unpushed_commits` counts commits not yet on the branch's own remote ref.
//! Both return `None` when git cannot answer (never as zero).

use std::path::Path;
use std::process::{Command, Stdio};

fn git(cwd: &Path, args: &[&str]) -> String {
    let output = match Command::new("git")
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .output()
    {
        Ok(output) => output,
        Err(_) => return String::new(),
    };
    String::from_utf8_lossy(&output.stdout).trim().to_string()
}

/// Number of commits on `HEAD` not on `base_ref`, else `None`
/// (`workspace.commits_ahead`).
pub fn commits_ahead(path: &Path, base_ref: Option<&str>) -> Option<i64> {
    let base_ref = base_ref.map(str::trim).filter(|value| !value.is_empty())?;
    let out = git(path, &["rev-list", "--count", &format!("{base_ref}..HEAD")]);
    let count = out.trim().parse::<i64>().ok()?;
    (count >= 0).then_some(count)
}

/// Number of commits on `HEAD` not yet on the branch's own remote
/// (`workspace.unpushed_commits`). Returns `None` for a never-pushed branch or
/// any git failure.
pub fn unpushed_commits(path: &Path, branch: Option<&str>) -> Option<i64> {
    let name = branch.map(str::trim).unwrap_or("");
    let upstream = git(
        path,
        &[
            "rev-parse",
            "--abbrev-ref",
            "--symbolic-full-name",
            "@{upstream}",
        ],
    );
    let mut remote_ref = String::new();
    if !name.is_empty()
        && !upstream.is_empty()
        && upstream
            .split_once('/')
            .map(|(_, b)| b)
            .unwrap_or(&upstream)
            == name
    {
        remote_ref = upstream;
    }
    if remote_ref.is_empty() && !name.is_empty() {
        let candidate = format!("origin/{name}");
        if !git(path, &["rev-parse", "--verify", "--quiet", &candidate]).is_empty() {
            remote_ref = candidate;
        }
    }
    if remote_ref.is_empty() {
        return None;
    }
    let out = git(
        path,
        &["rev-list", "--count", &format!("{remote_ref}..HEAD")],
    );
    let count = out.trim().parse::<i64>().ok()?;
    (count >= 0).then_some(count)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Command;

    fn run(repo: &Path, args: &[&str]) {
        assert!(
            Command::new("git")
                .args(["-c", "user.name=T", "-c", "user.email=t@e.test"])
                .args(args)
                .current_dir(repo)
                .status()
                .unwrap()
                .success()
        );
    }

    #[test]
    fn commits_ahead_and_unpushed_semantics() {
        let dir = tempfile::tempdir().unwrap();
        let repo = dir.path().join("repo");
        std::fs::create_dir_all(&repo).unwrap();
        run(&repo, &["init", "-q", "-b", "main"]);
        run(&repo, &["commit", "-q", "--allow-empty", "-m", "base"]);
        let base = git(&repo, &["rev-parse", "HEAD"]);
        assert_eq!(commits_ahead(&repo, Some("HEAD")), Some(0));
        assert_eq!(commits_ahead(&repo, None), None);
        assert_eq!(commits_ahead(&repo, Some("")), None);
        assert_eq!(commits_ahead(&repo, Some("missing-ref")), None);
        run(&repo, &["checkout", "-q", "-b", "feature"]);
        run(&repo, &["commit", "-q", "--allow-empty", "-m", "next"]);
        assert_eq!(commits_ahead(&repo, Some(&base)), Some(1));
        // Never pushed: no upstream and no origin/<branch>.
        assert_eq!(unpushed_commits(&repo, Some("feature")), None);

        let remote = dir.path().join("remote.git");
        std::fs::create_dir_all(&remote).unwrap();
        run(&remote, &["init", "-q", "--bare"]);
        run(
            &repo,
            &["remote", "add", "origin", remote.to_str().unwrap()],
        );
        run(&repo, &["push", "-q", "-u", "origin", "feature"]);
        assert_eq!(unpushed_commits(&repo, Some("feature")), Some(0));
        run(&repo, &["commit", "-q", "--allow-empty", "-m", "local"]);
        assert_eq!(unpushed_commits(&repo, Some("feature")), Some(1));
    }
}
