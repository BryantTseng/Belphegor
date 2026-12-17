//! Bakes the runtime version from `VERSION` plus git build metadata.
//!
//! Mirrors `version.py`: `<base>+build.<commit-count>.<short7>[.dirty]`. Git is
//! queried here, at build time, so the binary never spawns a process. Any git
//! failure (missing binary, not a repository, no commits) falls back to the
//! bare base and never fails the build.

use std::path::{Path, PathBuf};
use std::process::Command;

#[allow(dead_code)] // the shared module also carries runtime-only helpers
#[path = "src/utils/version_format.rs"]
mod version_format;

fn main() {
    let root = repo_root();
    println!("cargo:rerun-if-changed={}", root.join("VERSION").display());
    for path in git_watch_paths(&root) {
        println!("cargo:rerun-if-changed={}", path.display());
    }
    println!("cargo:rerun-if-env-changed=BELPHEGOR_VERSION_BUILD");

    let base = read_version(&root.join("VERSION"));
    let enabled =
        version_format::metadata_enabled(std::env::var("BELPHEGOR_VERSION_BUILD").ok().as_deref());
    let metadata = if enabled { git_metadata(&root) } else { None };
    let (count, sha, dirty) = match metadata {
        Some(metadata) => (Some(metadata.0), Some(metadata.1), metadata.2),
        None => (None, None, false),
    };
    let sha = sha.as_deref();
    let version = version_format::compose_version(&base, count, sha, dirty, enabled);
    println!("cargo:rustc-env=BELPHEGOR_VERSION={version}");
}

/// Repo root: the crate lives in `rust/` at its top level.
fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .to_path_buf()
}

/// Git paths whose change can alter the baked count/SHA/clean state.
///
/// In a primary clone `HEAD` is a symref that never moves on commit, so the
/// resolved ref and the index are watched too. Resolution is best-effort:
/// anything git cannot answer falls back to `.git/HEAD`, and paths that do not
/// exist are skipped.
fn git_watch_paths(root: &Path) -> Vec<PathBuf> {
    let git_dir = git(root, &["rev-parse", "--absolute-git-dir"])
        .map(|out| PathBuf::from(out.trim()))
        .filter(|path| path.is_dir())
        .unwrap_or_else(|| root.join(".git"));
    let mut paths = vec![git_dir.join("HEAD"), git_dir.join("index")];
    // `ref: refs/heads/<name>`: commits land in that ref, not in HEAD itself.
    // `--git-path` resolves the common dir of a linked worktree, where refs live.
    if let Some(reference) = read_symref(&git_dir.join("HEAD"))
        && let Some(ref_path) = git(root, &["rev-parse", "--git-path", &reference])
    {
        let ref_path = PathBuf::from(ref_path.trim());
        paths.push(if ref_path.is_absolute() {
            ref_path
        } else {
            root.join(ref_path)
        });
    }
    paths.retain(|path| path.exists());
    if paths.is_empty() {
        paths.push(root.join(".git/HEAD"));
    }
    paths
}

/// Return the target of a symbolic ref file, or `None` for a detached HEAD.
fn read_symref(path: &Path) -> Option<String> {
    let text = std::fs::read_to_string(path).ok()?;
    text.trim().strip_prefix("ref: ").map(str::to_owned)
}

fn read_version(path: &Path) -> String {
    let text = std::fs::read_to_string(path).unwrap_or_default();
    let trimmed = text.trim();
    if version_format::is_valid_version(trimmed) {
        trimmed.to_string()
    } else {
        version_format::FALLBACK.to_string()
    }
}

/// Return `(commit_count, short_sha, dirty)`, or `None` when git cannot answer.
fn git_metadata(root: &Path) -> Option<(u32, String, bool)> {
    let count: u32 = git(root, &["rev-list", "--count", "HEAD"])?
        .trim()
        .parse()
        .ok()?;
    let sha = git(root, &["rev-parse", "--short=7", "HEAD"])?
        .trim()
        .to_string();
    if sha.is_empty() {
        return None;
    }
    let status = git(root, &["status", "--porcelain", "--untracked-files=no"])?;
    Some((count, sha, !status.trim().is_empty()))
}

/// Run one read-only git query; `None` on a spawn error or non-zero exit.
fn git(root: &Path, args: &[&str]) -> Option<String> {
    let output = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(args)
        .env("GIT_OPTIONAL_LOCKS", "0")
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    String::from_utf8(output.stdout).ok()
}
