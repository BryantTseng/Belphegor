//! Bakes the runtime version from `VERSION` plus git build metadata.
//!
//! Mirrors `version.py`: `<base>+build.<commit-count>.<short7>[.dirty]`. Git is
//! queried here, at build time, so the binary never spawns a process. Any git
//! failure (missing binary, not a repository, no commits) falls back to the
//! bare base and never fails the build.

use std::path::{Path, PathBuf};
use std::process::Command;

#[path = "src/version_format.rs"]
mod version_format;

fn main() {
    let root = repo_root();
    println!("cargo:rerun-if-changed={}", root.join("VERSION").display());
    // shortcut: a symref `.git/HEAD` does not move on commit, so the count/SHA
    // can lag until another rebuild trigger; upgrade to watching the resolved ref.
    println!(
        "cargo:rerun-if-changed={}",
        root.join(".git/HEAD").display()
    );
    println!("cargo:rerun-if-env-changed=BELPHEGOR_VERSION_BUILD");

    let base = read_version(&root.join("VERSION"));
    let enabled = metadata_enabled(std::env::var("BELPHEGOR_VERSION_BUILD").ok().as_deref());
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

fn read_version(path: &Path) -> String {
    let text = std::fs::read_to_string(path).unwrap_or_default();
    let trimmed = text.trim();
    if version_format::is_valid_version(trimmed) {
        trimmed.to_string()
    } else {
        version_format::FALLBACK.to_string()
    }
}

/// `off`/`0`/`false`/`no` (case-insensitive) request the plain base version.
fn metadata_enabled(value: Option<&str>) -> bool {
    !matches!(
        value
            .unwrap_or_default()
            .trim()
            .to_ascii_lowercase()
            .as_str(),
        "off" | "0" | "false" | "no"
    )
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
