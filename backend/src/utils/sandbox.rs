//! Daemon-level OS sandbox for agent runs.
//!
//! Linux uses Landlock (`landlock_create_ruleset`/`landlock_add_rule`/
//! `landlock_restrict_self`) installed in `pre_exec`; macOS wraps the command
//! with `/usr/bin/sandbox-exec` and a generated Seatbelt profile. Everywhere
//! else, and when a required OS feature is unavailable, `build_command` fails
//! closed with an `io::Error`.

use std::collections::HashMap;
use std::io;
use std::path::{Path, PathBuf};
use std::process::Command;

pub struct SandboxSpec<'a> {
    pub cmd: &'a [String],
    pub cwd: &'a Path,
    pub env: &'a HashMap<String, String>,
    /// Trusted daemon-supplied source repo roots for this workspace. Only
    /// these roots (read-only) and their own `.git` dirs (read-write) widen
    /// access; `.git` files inside the agent-writable cwd are never parsed.
    pub source_roots: &'a [PathBuf],
    /// Trusted read-only candidate source repo roots (fresh multi-repo
    /// plan/unselected turns): source files and `.git` readable, never writable.
    pub readonly_roots: &'a [PathBuf],
}

#[derive(Debug, Clone)]
pub struct SandboxConfig {
    pub enabled: bool,
    pub extra_paths: Vec<PathBuf>,
}

impl SandboxConfig {
    /// Reads `BELPHEGOR_SANDBOX_ENABLED` ("1"/"0"; default true when absent)
    /// and `BELPHEGOR_SANDBOX_EXTRA_PATHS` (JSON array of paths; default empty).
    pub fn from_env(env: &HashMap<String, String>) -> Self {
        let enabled = match env
            .get("BELPHEGOR_SANDBOX_ENABLED")
            .map(|raw| raw.trim().to_ascii_lowercase())
            .as_deref()
        {
            None | Some("") => true,
            Some("0" | "false" | "no" | "off") => false,
            Some(_) => true,
        };
        let extra_paths = env
            .get("BELPHEGOR_SANDBOX_EXTRA_PATHS")
            .and_then(|raw| serde_json::from_str::<Vec<String>>(raw).ok())
            .unwrap_or_default()
            .into_iter()
            .filter(|path| !path.trim().is_empty())
            .map(PathBuf::from)
            .collect();
        Self {
            enabled,
            extra_paths,
        }
    }
}

/// Platform-independent allowlist: `read_write` roots get full read/write
/// access, `read_only` roots are readable (and executable) only.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
struct SandboxPolicy {
    read_write: Vec<PathBuf>,
    read_only: Vec<PathBuf>,
    read_dir_only: Vec<PathBuf>,
    /// Non-canonical symlink hops on the way to allowed paths (e.g. `/var`,
    /// `/tmp`, `~/.local/bin/claude`). Seatbelt checks each hop as written,
    /// so they get a literal metadata-only rule; Landlock ignores them.
    symlinks: Vec<PathBuf>,
}

/// Record every symlink met while resolving `path` (following chains, bounded),
/// as the literal non-canonical link path Seatbelt sees during lookup.
fn collect_symlink_hops(path: &Path, out: &mut Vec<PathBuf>) {
    fn walk(path: &Path, out: &mut Vec<PathBuf>, depth: u8) {
        if depth == 0 || !path.is_absolute() {
            return;
        }
        let components: Vec<_> = path.components().collect();
        let mut prefix = PathBuf::new();
        for (index, component) in components.iter().enumerate() {
            match component {
                std::path::Component::ParentDir => {
                    prefix.pop();
                    continue;
                }
                std::path::Component::CurDir => continue,
                other => prefix.push(other.as_os_str()),
            }
            let is_link = std::fs::symlink_metadata(&prefix)
                .map(|meta| meta.file_type().is_symlink())
                .unwrap_or(false);
            if !is_link {
                continue;
            }
            if !out.contains(&prefix) {
                out.push(prefix.clone());
            }
            let Ok(target) = std::fs::read_link(&prefix) else {
                return;
            };
            let mut next = if target.is_absolute() {
                target
            } else {
                prefix.parent().unwrap_or(Path::new("/")).join(target)
            };
            for rest in &components[index + 1..] {
                next.push(rest.as_os_str());
            }
            walk(&next, out, depth - 1);
            return;
        }
    }
    walk(path, out, 40);
}

/// Env vars naming CA bundle *files* (corporate TLS-inspecting proxies put a
/// custom bundle in `$HOME`); without them every HTTPS client fails.
const CA_FILE_VARS: &[&str] = &[
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "AWS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "GIT_SSL_CAINFO",
    "PIP_CERT",
];

/// Env vars naming CA certificate *directories*.
const CA_DIR_VARS: &[&str] = &["SSL_CERT_DIR", "GIT_SSL_CAPATH"];

/// Allow the CA bundles named by the run env, read-only. Files only for the
/// bundle vars; a directory var is ignored when it is `/`, `HOME`, or an
/// ancestor of `HOME`, so a misconfigured var can never open up the home tree.
fn add_ca_bundle_paths(
    env: &HashMap<String, String>,
    read_only: &mut Vec<PathBuf>,
    symlinks: &mut Vec<PathBuf>,
) {
    let home = env_home(env).and_then(|home| std::fs::canonicalize(home).ok());
    for key in CA_FILE_VARS {
        let Some(raw) = env.get(*key).filter(|raw| !raw.trim().is_empty()) else {
            continue;
        };
        let path = expand_tilde(raw.trim(), env);
        if path.is_file() {
            push_existing(read_only, &path);
            collect_symlink_hops(&path, symlinks);
        }
    }
    for key in CA_DIR_VARS {
        let Some(raw) = env.get(*key).filter(|raw| !raw.trim().is_empty()) else {
            continue;
        };
        for part in raw.split(':').filter(|part| !part.trim().is_empty()) {
            let path = expand_tilde(part.trim(), env);
            let Ok(canonical) = std::fs::canonicalize(&path) else {
                continue;
            };
            let too_broad = canonical == Path::new("/")
                || home
                    .as_ref()
                    .is_some_and(|home| home.starts_with(&canonical));
            if canonical.is_dir() && !too_broad {
                push_existing(read_only, &canonical);
                collect_symlink_hops(&path, symlinks);
            }
        }
    }
}

/// Build a `Command` configured for the sandbox. On Linux this installs
/// `pre_exec` Landlock setup; on macOS it wraps `cmd` with
/// `/usr/bin/sandbox-exec -p <profile> -- ...`. The caller still sets cwd,
/// env, stdio and process group.
pub fn build_command(spec: &SandboxSpec<'_>) -> io::Result<Command> {
    let program = spec.cmd.first().ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "sandbox command must not be empty",
        )
    })?;
    let config = SandboxConfig::from_env(spec.env);
    if !config.enabled {
        let mut command = Command::new(program);
        command.args(&spec.cmd[1..]);
        return Ok(command);
    }

    #[cfg(target_os = "linux")]
    {
        build_linux_command(spec, &config)
    }
    #[cfg(target_os = "macos")]
    {
        build_macos_command(spec, &config)
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    {
        let _ = (spec, &config);
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "OS sandbox is not supported on this platform",
        ))
    }
}

fn env_home(env: &HashMap<String, String>) -> Option<PathBuf> {
    env.get("HOME")
        .map(|raw| raw.trim())
        .filter(|raw| !raw.is_empty())
        .map(PathBuf::from)
}

fn env_path(env: &HashMap<String, String>, key: &str) -> Option<PathBuf> {
    let raw = env.get(key)?.trim();
    if raw.is_empty() {
        return None;
    }
    Some(expand_tilde(raw, env))
}

fn expand_tilde(raw: &str, env: &HashMap<String, String>) -> PathBuf {
    let text = raw.trim();
    if text == "~"
        && let Some(home) = env_home(env)
    {
        return home;
    }
    if let Some(rest) = text.strip_prefix("~/")
        && let Some(home) = env_home(env)
    {
        return home.join(rest);
    }
    PathBuf::from(text)
}

fn push_existing(list: &mut Vec<PathBuf>, path: &Path) {
    if let Ok(canonical) = std::fs::canonicalize(path)
        && !list.contains(&canonical)
    {
        list.push(canonical);
    }
}

fn ensure_dir(path: &Path) {
    if path.is_dir() {
        return;
    }
    if std::fs::create_dir_all(path).is_ok() {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o700));
        }
    }
}

fn push_created_dir(list: &mut Vec<PathBuf>, path: &Path) {
    ensure_dir(path);
    push_existing(list, path);
}

/// Trusted source repo roots come only from daemon workspace provisioning:
/// allow each source root read-only and its canonical `<repo>/.git` dir
/// read-write for owning/selected roots or read-only for candidate roots,
/// only when `.git` is a real directory beneath the canonical repo root.
fn add_trusted_source_roots(
    source_roots: &[PathBuf],
    git_writable: bool,
    read_write: &mut Vec<PathBuf>,
    read_only: &mut Vec<PathBuf>,
) {
    for repo_root in source_roots {
        let Ok(canonical_root) = std::fs::canonicalize(repo_root) else {
            continue;
        };
        if !canonical_root.is_dir() {
            continue;
        }
        push_existing(read_only, &canonical_root);
        let git = canonical_root.join(".git");
        let Ok(meta) = std::fs::symlink_metadata(&git) else {
            continue;
        };
        if !meta.file_type().is_dir() {
            continue;
        }
        let Ok(canonical_git) = std::fs::canonicalize(&git) else {
            continue;
        };
        if canonical_git.starts_with(&canonical_root) {
            if git_writable {
                push_existing(read_write, &canonical_git);
            } else {
                push_existing(read_only, &canonical_git);
            }
        }
    }
}

/// Allow directory listing on the shared source workdir parent of the
/// read-only candidate repos (no file-read or write access beneath it).
fn add_readonly_parent_dir(readonly_roots: &[PathBuf], read_dir_only: &mut Vec<PathBuf>) {
    let mut canonical = Vec::new();
    for root in readonly_roots {
        if let Ok(path) = std::fs::canonicalize(root)
            && path.is_dir()
        {
            canonical.push(path);
        }
    }
    let Some(first) = canonical.first() else {
        return;
    };
    let Some(parent) = first.parent() else {
        return;
    };
    if parent.as_os_str().is_empty() || parent == Path::new("/") {
        return;
    }
    if canonical.iter().all(|path| path.parent() == Some(parent)) {
        push_existing(read_dir_only, parent);
    }
}

fn add_git_path_read_only(repo_dir: &Path, root: &Path, read_only: &mut Vec<PathBuf>) {
    let git = repo_dir.join(".git");
    let Ok(meta) = std::fs::symlink_metadata(&git) else {
        return;
    };
    if !meta.file_type().is_dir() {
        return;
    }
    let Ok(canonical) = std::fs::canonicalize(&git) else {
        return;
    };
    if canonical.starts_with(root) {
        push_existing(read_only, &canonical);
    }
}

/// Under `repos_root`, repositories sit either directly under the root or
/// inside one level of group directories. Only their `.git` metadata is
/// readable; source files stay denied.
fn add_repos_root_policy(repos_root: &Path, read_only: &mut Vec<PathBuf>) {
    let Ok(root) = std::fs::canonicalize(repos_root) else {
        return;
    };
    let Ok(entries) = std::fs::read_dir(&root) else {
        return;
    };
    for entry in entries.flatten() {
        let Ok(child) = std::fs::canonicalize(entry.path()) else {
            continue;
        };
        if !child.is_dir() || !child.starts_with(&root) {
            continue;
        }
        if child.join(".git").exists() {
            add_git_path_read_only(&child, &root, read_only);
            continue;
        }
        if let Ok(inner) = std::fs::read_dir(&child) {
            for inner_entry in inner.flatten() {
                let Ok(repo) = std::fs::canonicalize(inner_entry.path()) else {
                    continue;
                };
                if repo.is_dir() && repo.starts_with(&root) {
                    add_git_path_read_only(&repo, &root, read_only);
                }
            }
        }
    }
}

/// Allow a resolved PATH executable (following symlinks) and, when it is
/// npm's CLI script, its own npm package directory for runtime requires.
fn add_resolved_executable(
    candidate: &Path,
    read_only: &mut Vec<PathBuf>,
    symlinks: &mut Vec<PathBuf>,
) {
    push_existing(read_only, candidate);
    collect_symlink_hops(candidate, symlinks);
    let Ok(canonical) = std::fs::canonicalize(candidate) else {
        return;
    };
    for dir in canonical.ancestors() {
        let is_npm_pkg = dir.file_name().is_some_and(|name| name == "npm")
            && dir
                .parent()
                .and_then(|parent| parent.file_name())
                .is_some_and(|name| name == "node_modules");
        if is_npm_pkg {
            push_existing(read_only, dir);
            break;
        }
    }
}

fn add_path_dirs_and_executable(
    spec: &SandboxSpec<'_>,
    cwd: &Path,
    read_only: &mut Vec<PathBuf>,
    symlinks: &mut Vec<PathBuf>,
) {
    if let Some(path_env) = spec.env.get("PATH") {
        for dir in path_env.split(':').filter(|dir| !dir.is_empty()) {
            push_existing(read_only, Path::new(dir));
            collect_symlink_hops(Path::new(dir), symlinks);
        }
    }
    if let Some(path_env) = spec.env.get("PATH") {
        // Conventional Node tools may live behind PATH symlinks (e.g.
        // `~/.local/bin/npx -> .../node/bin/npx -> .../npm/bin/npx-cli.js`).
        for tool in ["node", "npm", "npx"] {
            for dir in path_env.split(':').filter(|dir| !dir.is_empty()) {
                let candidate = Path::new(dir).join(tool);
                if candidate.is_file() {
                    add_resolved_executable(&candidate, read_only, symlinks);
                    break;
                }
            }
        }
    }
    let Some(program) = spec.cmd.first() else {
        return;
    };
    if program.contains('/') {
        let path = PathBuf::from(program);
        let candidate = if path.is_absolute() {
            path
        } else {
            cwd.join(path)
        };
        push_existing(read_only, &candidate);
        collect_symlink_hops(&candidate, symlinks);
    } else if let Some(path_env) = spec.env.get("PATH") {
        for dir in path_env.split(':').filter(|dir| !dir.is_empty()) {
            let candidate = Path::new(dir).join(program);
            if candidate.is_file() {
                add_resolved_executable(&candidate, read_only, symlinks);
                break;
            }
        }
    }
}

// System paths agents need read-only. `/System`, `/Library` and
// `/private/var/db` are macOS runtime/dyld/framework requirements; the rest
// are no-ops there or on Linux when absent.
const READ_ONLY_SYSTEM_DIRS: &[&str] = &[
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/etc",
    "/opt",
    "/proc",
    "/sys",
    "/run",
    "/System",
    "/Library",
    "/private/var/db",
    // macOS `/bin/sh` reads `/private/var/select/sh` to pick its shell.
    "/private/var/select",
];

// Runtime config files often symlinked out of `/etc` (e.g. systemd-resolved,
// container bind mounts); canonical targets must be allowed explicitly.
const READ_ONLY_SYSTEM_FILES: &[&str] = &[
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nsswitch.conf",
    "/etc/localtime",
    "/etc/gai.conf",
    "/etc/host.conf",
];

fn add_existing_read_only(list: &mut Vec<PathBuf>, paths: &[&str]) {
    for path in paths {
        push_existing(list, Path::new(path));
    }
}

fn build_policy(spec: &SandboxSpec<'_>, extra_paths: &[PathBuf]) -> io::Result<SandboxPolicy> {
    let mut read_write = Vec::new();
    let mut read_only = Vec::new();
    let mut read_dir_only = Vec::new();
    let mut symlinks = Vec::new();

    let cwd = std::fs::canonicalize(spec.cwd).map_err(|err| {
        io::Error::new(
            err.kind(),
            format!("cannot resolve sandbox cwd {}: {err}", spec.cwd.display()),
        )
    })?;
    push_existing(&mut read_write, &cwd);

    // Temp dirs: TMPDIR/TMP/TEMP from the run env, else process temp dir, plus /tmp.
    let temp_dir = ["TMPDIR", "TMP", "TEMP"]
        .iter()
        .find_map(|key| env_path(spec.env, key))
        .unwrap_or_else(std::env::temp_dir);
    push_existing(&mut read_write, &temp_dir);
    push_existing(&mut read_write, Path::new("/tmp"));
    push_existing(&mut read_write, Path::new("/dev"));
    for raw in [spec.cwd, temp_dir.as_path(), Path::new("/tmp")] {
        collect_symlink_hops(raw, &mut symlinks);
    }

    if let Some(home) = env_home(spec.env) {
        for rel in [
            ".claude",
            ".config/opencode",
            ".cache/opencode",
            ".local/share/opencode",
            ".gemini/antigravity-cli",
        ] {
            push_created_dir(&mut read_write, &home.join(rel));
        }
        let claude_json = home.join(".claude.json");
        if claude_json.exists() {
            push_existing(&mut read_write, &claude_json);
        }
        if let Some(claude_dir) = env_path(spec.env, "CLAUDE_CONFIG_DIR") {
            push_created_dir(&mut read_write, &claude_dir);
        }

        let xdg_config =
            env_path(spec.env, "XDG_CONFIG_HOME").unwrap_or_else(|| home.join(".config"));
        let xdg_cache = env_path(spec.env, "XDG_CACHE_HOME").unwrap_or_else(|| home.join(".cache"));
        let xdg_data =
            env_path(spec.env, "XDG_DATA_HOME").unwrap_or_else(|| home.join(".local/share"));
        for dir in [&xdg_config, &xdg_cache, &xdg_data] {
            push_created_dir(&mut read_write, &dir.join("opencode"));
        }
        push_created_dir(&mut read_write, &xdg_cache);

        #[cfg(target_os = "macos")]
        push_created_dir(&mut read_write, &home.join("Library/Caches"));

        // macOS: Claude Code keeps its OAuth login in the login keychain
        // ("Claude Code-credentials") and rewrites it on token refresh. The
        // Security framework opens the keychain db in-process, so without
        // this every sandboxed run reports "Not logged in". Items stay
        // encrypted and ACL-gated by securityd.
        #[cfg(target_os = "macos")]
        push_existing(&mut read_write, &home.join("Library/Keychains"));

        // Read-only git config so commits work from HOME without repo-local identity.
        push_existing(&mut read_only, &home.join(".gitconfig"));
        push_existing(&mut read_only, &home.join(".config/git"));
        push_existing(&mut read_only, &xdg_config.join("git"));

        // Antigravity CLI plugins/skills/settings live under ~/.gemini/config.
        push_existing(&mut read_only, &home.join(".gemini/config"));

        // Playwright launches browsers from its cache; read-only is enough.
        push_existing(&mut read_only, &xdg_cache.join("ms-playwright"));

        let cargo_home = env_path(spec.env, "CARGO_HOME").unwrap_or_else(|| home.join(".cargo"));
        push_created_dir(&mut read_write, &cargo_home);

        // rustup proxies (`cargo`, `rustc`) need their toolchains; read-only
        // so agents can build but never install or switch toolchains.
        let rustup_home = env_path(spec.env, "RUSTUP_HOME").unwrap_or_else(|| home.join(".rustup"));
        push_existing(&mut read_only, &rustup_home);

        let npm_cache = env_path(spec.env, "NPM_CONFIG_CACHE").unwrap_or_else(|| home.join(".npm"));
        push_created_dir(&mut read_write, &npm_cache);

        let uv_cache = env_path(spec.env, "UV_CACHE_DIR").unwrap_or_else(|| home.join(".cache/uv"));
        push_created_dir(&mut read_write, &uv_cache);

        // uv-managed interpreters and tools (`uv run python`, `uv tool` shims
        // in `~/.local/bin`) live in uv's data dir; read-only so agents can
        // run them but never install or alter them.
        push_existing(&mut read_only, &xdg_data.join("uv"));
        for key in ["UV_PYTHON_INSTALL_DIR", "UV_TOOL_DIR"] {
            if let Some(path) = env_path(spec.env, key) {
                push_existing(&mut read_only, &path);
            }
        }

        if let Some(target_dir) = env_path(spec.env, "CARGO_TARGET_DIR") {
            push_created_dir(&mut read_write, &target_dir);
        }

        let gopath = env_path(spec.env, "GOPATH").unwrap_or_else(|| home.join("go"));
        push_created_dir(&mut read_write, &gopath);

        let gomodcache = env_path(spec.env, "GOMODCACHE").unwrap_or_else(|| gopath.join("pkg/mod"));
        push_created_dir(&mut read_write, &gomodcache);

        let gocache = env_path(spec.env, "GOCACHE").unwrap_or_else(|| {
            #[cfg(target_os = "macos")]
            {
                home.join("Library/Caches/go-build")
            }
            #[cfg(not(target_os = "macos"))]
            {
                xdg_cache.join("go-build")
            }
        });
        push_created_dir(&mut read_write, &gocache);
    } else {
        for key in [
            "CARGO_HOME",
            "CARGO_TARGET_DIR",
            "GOCACHE",
            "GOMODCACHE",
            "GOPATH",
            "NPM_CONFIG_CACHE",
            "UV_CACHE_DIR",
        ] {
            if let Some(path) = env_path(spec.env, key) {
                push_created_dir(&mut read_write, &path);
            }
        }
        if let Some(xdg_cache) = env_path(spec.env, "XDG_CACHE_HOME") {
            push_created_dir(&mut read_write, &xdg_cache);
        }
        if let Some(claude_dir) = env_path(spec.env, "CLAUDE_CONFIG_DIR") {
            push_created_dir(&mut read_write, &claude_dir);
        }
    }

    add_ca_bundle_paths(spec.env, &mut read_only, &mut symlinks);

    for extra in extra_paths {
        let raw = extra.to_string_lossy();
        let expanded = expand_tilde(&raw, spec.env);
        push_existing(&mut read_write, &expanded);
    }

    add_trusted_source_roots(spec.source_roots, true, &mut read_write, &mut read_only);
    add_trusted_source_roots(spec.readonly_roots, false, &mut read_write, &mut read_only);
    add_readonly_parent_dir(spec.readonly_roots, &mut read_dir_only);
    if let Some(repos_root) = env_path(spec.env, "BELPHEGOR_REPOS_ROOT") {
        add_repos_root_policy(&repos_root, &mut read_only);
    }
    let agy_hooks_dir = spec
        .env
        .get("BELPHEGOR_STATE_ROOT")
        .map(String::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(|raw| expand_tilde(raw, spec.env).join("agy-hooks"))
        .or_else(|| env_home(spec.env).map(|home| home.join(".local/share/belphegor/agy-hooks")));
    if let Some(dir) = agy_hooks_dir {
        // Bridge-generated agy PreToolUse hooks for per-role subagent model tiers.
        push_existing(&mut read_only, &dir);
    }

    for system_dir in READ_ONLY_SYSTEM_DIRS {
        push_existing(&mut read_only, Path::new(system_dir));
    }
    add_existing_read_only(&mut read_only, READ_ONLY_SYSTEM_FILES);
    for system_path in READ_ONLY_SYSTEM_DIRS.iter().chain(READ_ONLY_SYSTEM_FILES) {
        collect_symlink_hops(Path::new(system_path), &mut symlinks);
    }
    if let Some(home) = env_home(spec.env) {
        collect_symlink_hops(&home, &mut symlinks);
    }
    add_path_dirs_and_executable(spec, &cwd, &mut read_only, &mut symlinks);

    read_write.sort();
    read_write.dedup();
    read_only.sort();
    read_only.dedup();
    read_dir_only.sort();
    read_dir_only.dedup();
    // A read-only rule identical to a read-write rule is redundant; drop it
    // so Landlock never sees conflicting duplicate rules for the same object.
    read_only.retain(|path| !read_write.contains(path));
    read_dir_only.retain(|path| !read_write.contains(path) && !read_only.contains(path));
    symlinks.sort();
    symlinks.dedup();
    Ok(SandboxPolicy {
        read_write,
        read_only,
        read_dir_only,
        symlinks,
    })
}

// ---- macOS Seatbelt profile (built on every platform for testability) ----

#[cfg(any(target_os = "macos", test))]
fn seatbelt_quote(path: &Path) -> String {
    let text = path.to_string_lossy();
    let mut out = String::with_capacity(text.len() + 2);
    out.push('"');
    for ch in text.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            other => out.push(other),
        }
    }
    out.push('"');
    out
}

#[cfg(any(target_os = "macos", test))]
fn seatbelt_rule(operations: &str, path: &Path) -> String {
    let kind = if path.is_dir() { "subpath" } else { "literal" };
    format!("(allow {operations} ({kind} {}))", seatbelt_quote(path))
}

#[cfg(any(target_os = "macos", test))]
fn seatbelt_profile(policy: &SandboxPolicy) -> String {
    let mut profile = String::from(
        "(version 1)\n(deny default)\n(allow process*)\n(allow network*)\n(allow sysctl-read)\n(allow mach-lookup)\n",
    );
    // dyld reads the root directory itself while locating the shared cache;
    // without it every exec aborts with SIGABRT (seen on macOS 26). A literal
    // rule grants `/` only, not anything beneath it.
    profile.push_str("(allow file-read* (literal \"/\"))\n");
    for path in &policy.read_only {
        profile.push_str(&seatbelt_rule("file-read*", path));
        profile.push('\n');
    }
    for path in &policy.read_write {
        profile.push_str(&seatbelt_rule("file-read* file-write*", path));
        profile.push('\n');
    }
    for path in &policy.read_dir_only {
        profile.push_str(&format!(
            "(allow file-read* (literal {}))\n",
            seatbelt_quote(path)
        ));
    }
    // `realpath`/`canonicalize` stat every ancestor of a path, so each allowed
    // path's parent dirs need metadata (attributes only: no listing, no reads).
    let mut ancestors: Vec<&Path> = Vec::new();
    for path in policy
        .read_only
        .iter()
        .chain(&policy.read_write)
        .chain(&policy.read_dir_only)
    {
        for ancestor in path.ancestors().skip(1) {
            if ancestor != Path::new("/") && !ancestors.contains(&ancestor) {
                ancestors.push(ancestor);
            }
        }
    }
    ancestors.sort();
    for path in ancestors {
        profile.push_str(&format!(
            "(allow file-read-metadata (literal {}))\n",
            seatbelt_quote(path)
        ));
    }
    for path in &policy.symlinks {
        profile.push_str(&format!(
            "(allow file-read-metadata (literal {}))\n",
            seatbelt_quote(path)
        ));
    }
    profile
}

#[cfg(target_os = "macos")]
fn build_macos_command(spec: &SandboxSpec<'_>, config: &SandboxConfig) -> io::Result<Command> {
    const SANDBOX_EXEC: &str = "/usr/bin/sandbox-exec";
    if !Path::new(SANDBOX_EXEC).is_file() {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            "OS sandbox unavailable: /usr/bin/sandbox-exec not found",
        ));
    }
    let policy = build_policy(spec, &config.extra_paths)?;
    let profile = seatbelt_profile(&policy);
    let mut command = Command::new(SANDBOX_EXEC);
    command.args(["-p", &profile, "--"]);
    command.args(spec.cmd);
    Ok(command)
}

// ---- Linux Landlock ----

#[cfg(target_os = "linux")]
mod linux {
    use std::io;
    use std::os::raw::{c_int, c_long};
    use std::os::unix::fs::OpenOptionsExt;
    use std::os::unix::io::AsRawFd;
    use std::os::unix::process::CommandExt;
    use std::path::Path;
    use std::process::Command;
    use std::sync::Arc;

    use super::{SandboxConfig, SandboxPolicy, SandboxSpec};

    const SYS_LANDLOCK_CREATE_RULESET: c_long = 444;
    const SYS_LANDLOCK_ADD_RULE: c_long = 445;
    const SYS_LANDLOCK_RESTRICT_SELF: c_long = 446;

    const LANDLOCK_CREATE_RULESET_VERSION: usize = 1;
    const LANDLOCK_RULE_PATH_BENEATH: usize = 1;

    const PR_SET_NO_NEW_PRIVS: c_int = 38;

    #[cfg(test)]
    const F_GETFD: c_int = 1;
    const F_SETFD: c_int = 2;
    const FD_CLOEXEC: c_int = 1;

    const O_PATH: i32 = 0o10000000;
    const O_CLOEXEC: i32 = 0o2000000;

    const ACCESS_EXECUTE: u64 = 1 << 0;
    const ACCESS_WRITE_FILE: u64 = 1 << 1;
    const ACCESS_READ_FILE: u64 = 1 << 2;
    const ACCESS_READ_DIR: u64 = 1 << 3;
    const ACCESS_TRUNCATE: u64 = 1 << 14;

    /// Rights valid on a non-directory fd (Landlock rejects directory-only bits).
    const FILE_ACCESS_MASK: u64 =
        ACCESS_EXECUTE | ACCESS_WRITE_FILE | ACCESS_READ_FILE | ACCESS_TRUNCATE;
    const READ_MASK: u64 = ACCESS_EXECUTE | ACCESS_READ_FILE | ACCESS_READ_DIR;
    const READ_DIR_ONLY_MASK: u64 = ACCESS_READ_DIR;

    unsafe extern "C" {
        fn syscall(number: c_long, ...) -> c_long;
        fn prctl(option: c_int, arg2: u64, arg3: u64, arg4: u64, arg5: u64) -> c_int;
        fn close(fd: c_int) -> c_int;
        fn fcntl(fd: c_int, cmd: c_int, ...) -> c_int;
    }

    fn set_cloexec(fd: c_int) -> io::Result<()> {
        let ret = unsafe { fcntl(fd, F_SETFD, FD_CLOEXEC) };
        if ret < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    struct FdGuard(c_int);

    impl Drop for FdGuard {
        fn drop(&mut self) {
            unsafe {
                let _ = close(self.0);
            }
        }
    }

    #[repr(C)]
    struct RulesetAttr {
        handled_access_fs: u64,
    }

    #[repr(C, packed)]
    struct PathBeneathAttr {
        allowed_access: u64,
        parent_fd: c_int,
    }

    pub(super) fn handled_access_for_abi(abi: i32) -> io::Result<u64> {
        if abi < 1 {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                format!("Landlock ABI {abi} is not supported"),
            ));
        }
        // ABI 1: filesystem bits 0..=12. ABI 2 adds REFER (13). ABI 3 adds
        // TRUNCATE (14). Higher bits (IOCTL_DEV and later) stay unhandled.
        let mut mask = (1u64 << 13) - 1;
        if abi >= 2 {
            mask |= 1 << 13;
        }
        if abi >= 3 {
            mask |= 1 << 14;
        }
        Ok(mask)
    }

    fn detect_abi() -> io::Result<i32> {
        let ret = unsafe {
            syscall(
                SYS_LANDLOCK_CREATE_RULESET,
                std::ptr::null::<u8>(),
                0usize,
                LANDLOCK_CREATE_RULESET_VERSION,
            )
        };
        if ret < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(ret as i32)
    }

    fn create_ruleset(handled_access_fs: u64) -> io::Result<c_int> {
        let attr = RulesetAttr { handled_access_fs };
        let ret = unsafe {
            syscall(
                SYS_LANDLOCK_CREATE_RULESET,
                &attr as *const RulesetAttr,
                std::mem::size_of::<RulesetAttr>(),
                0usize,
            )
        };
        if ret < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(ret as c_int)
    }

    fn add_path_rule(ruleset_fd: c_int, path: &Path, access: u64) -> io::Result<()> {
        let file = std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(O_PATH | O_CLOEXEC)
            .open(path)?;
        let metadata = file.metadata()?;
        let allowed_access = if metadata.is_dir() {
            access
        } else {
            access & FILE_ACCESS_MASK
        };
        let attr = PathBeneathAttr {
            allowed_access,
            parent_fd: file.as_raw_fd(),
        };
        let ret = unsafe {
            syscall(
                SYS_LANDLOCK_ADD_RULE,
                ruleset_fd,
                LANDLOCK_RULE_PATH_BENEATH,
                &attr as *const PathBeneathAttr,
                0usize,
            )
        };
        if ret < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    pub(super) fn build_linux_command(
        spec: &SandboxSpec<'_>,
        config: &SandboxConfig,
    ) -> io::Result<Command> {
        let policy = super::build_policy(spec, &config.extra_paths)?;
        install_landlock_command(spec, &policy)
    }

    fn install_landlock_command(
        spec: &SandboxSpec<'_>,
        policy: &SandboxPolicy,
    ) -> io::Result<Command> {
        let abi = detect_abi()?;
        let handled = handled_access_for_abi(abi)?;
        let ruleset_fd = create_ruleset(handled)?;
        if let Err(err) = set_cloexec(ruleset_fd) {
            unsafe {
                let _ = close(ruleset_fd);
            }
            return Err(err);
        }
        let guard = Arc::new(FdGuard(ruleset_fd));

        let mut command = Command::new(&spec.cmd[0]);
        command.args(&spec.cmd[1..]);

        for path in &policy.read_write {
            add_path_rule(ruleset_fd, path, handled)?;
        }
        for path in &policy.read_only {
            add_path_rule(ruleset_fd, path, READ_MASK & handled)?;
        }
        for path in &policy.read_dir_only {
            add_path_rule(ruleset_fd, path, READ_DIR_ONLY_MASK & handled)?;
        }

        // Keep the guard alive in the parent through Command storage until spawn.
        unsafe {
            command.pre_exec(move || {
                let fd = guard.0;
                if prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0 {
                    return Err(io::Error::last_os_error());
                }
                let ret = syscall(SYS_LANDLOCK_RESTRICT_SELF, fd, 0usize);
                if ret < 0 {
                    return Err(io::Error::last_os_error());
                }
                close(fd);
                Ok(())
            });
        }
        Ok(command)
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn set_cloexec_sets_fd_cloexec_flag() {
            let file = std::fs::File::open("/dev/null").unwrap();
            let fd = file.as_raw_fd();
            assert_eq!(unsafe { fcntl(fd, F_SETFD, 0) }, 0);
            set_cloexec(fd).unwrap();
            let flags = unsafe { fcntl(fd, F_GETFD) };
            assert!(flags >= 0 && flags & FD_CLOEXEC != 0);
        }
    }
}

#[cfg(target_os = "linux")]
fn build_linux_command(spec: &SandboxSpec<'_>, config: &SandboxConfig) -> io::Result<Command> {
    linux::build_linux_command(spec, config)
}

/// Temp dir outside `/tmp` for fixture paths that generated policies must deny.
#[cfg(test)]
pub(crate) fn tempdir_outside_tmp() -> tempfile::TempDir {
    let mut candidates = vec![PathBuf::from("/var/tmp")];
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd);
    }
    if let Ok(exe) = std::env::current_exe()
        && let Some(parent) = exe.parent()
    {
        candidates.push(parent.to_path_buf());
    }
    for candidate in candidates {
        let Ok(base) = std::fs::canonicalize(&candidate) else {
            continue;
        };
        if base.starts_with("/tmp") {
            continue;
        }
        if let Ok(dir) = tempfile::tempdir_in(&base) {
            return dir;
        }
    }
    panic!("no writable temp base outside /tmp (tried /var/tmp, cwd, test executable dir)");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sandbox_config_from_env_parses_enabled_and_extra_paths() {
        let empty = HashMap::new();
        let config = SandboxConfig::from_env(&empty);
        assert!(config.enabled);
        assert!(config.extra_paths.is_empty());

        let disabled = HashMap::from([("BELPHEGOR_SANDBOX_ENABLED".to_string(), "0".to_string())]);
        assert!(!SandboxConfig::from_env(&disabled).enabled);

        let enabled = HashMap::from([("BELPHEGOR_SANDBOX_ENABLED".to_string(), "1".to_string())]);
        assert!(SandboxConfig::from_env(&enabled).enabled);

        let paths = HashMap::from([(
            "BELPHEGOR_SANDBOX_EXTRA_PATHS".to_string(),
            r#"["/srv/one","/srv/two"]"#.to_string(),
        )]);
        assert_eq!(
            SandboxConfig::from_env(&paths).extra_paths,
            vec![PathBuf::from("/srv/one"), PathBuf::from("/srv/two")]
        );

        let invalid = HashMap::from([(
            "BELPHEGOR_SANDBOX_EXTRA_PATHS".to_string(),
            "not-json".to_string(),
        )]);
        assert!(SandboxConfig::from_env(&invalid).extra_paths.is_empty());
    }

    #[test]
    fn system_read_only_dirs_cover_macos_runtime() {
        for required in ["/System", "/Library", "/private/var/db"] {
            assert!(READ_ONLY_SYSTEM_DIRS.contains(&required));
        }
        for required in [
            "/etc/resolv.conf",
            "/etc/hosts",
            "/etc/nsswitch.conf",
            "/etc/localtime",
            "/etc/gai.conf",
            "/etc/host.conf",
        ] {
            assert!(READ_ONLY_SYSTEM_FILES.contains(&required));
            assert!(Path::new(required).is_absolute());
        }
    }

    #[cfg(unix)]
    #[test]
    fn read_only_system_files_canonicalize_symlinks_and_skip_missing() {
        let root = tempfile::tempdir().unwrap();
        let target = root.path().join("real-resolv.conf");
        std::fs::write(&target, "nameserver 127.0.0.1\n").unwrap();
        let link = root.path().join("resolv.conf");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        let missing = root.path().join("missing.conf");

        let paths = [
            link.to_str().unwrap(),
            missing.to_str().unwrap(),
            target.to_str().unwrap(),
        ];
        let mut read_only = Vec::new();
        add_existing_read_only(&mut read_only, &paths);

        let canonical_target = std::fs::canonicalize(&target).unwrap();
        assert_eq!(read_only, vec![canonical_target]);
        assert!(!read_only.contains(&link));
        assert!(!read_only.contains(&missing));
    }

    #[test]
    fn seatbelt_profile_denies_by_default_and_escapes_paths() {
        let policy = SandboxPolicy {
            read_write: vec![PathBuf::from("/tmp/bad\"path\\x")],
            read_only: vec![PathBuf::from("/usr")],
            read_dir_only: vec![PathBuf::from("/repos/suite")],
            symlinks: vec![PathBuf::from("/var")],
        };
        let profile = seatbelt_profile(&policy);
        assert!(profile.starts_with("(version 1)\n(deny default)\n"));
        assert!(profile.contains("(allow process*)"));
        assert!(profile.contains("(allow network*)"));
        assert!(profile.contains("(allow file-read* (subpath \"/usr\"))"));
        assert!(profile.contains(r#"(literal "/tmp/bad\"path\\x")"#));
        assert!(profile.contains("file-read* file-write*"));
        assert!(profile.contains("(allow file-read* (literal \"/repos/suite\"))"));
        assert!(profile.contains("(allow file-read* (literal \"/\"))"));
        assert!(!profile.contains("(subpath \"/\")"));
        assert!(profile.contains("(allow file-read-metadata (literal \"/var\"))"));
        // Ancestors of allowed paths get metadata only, never reads.
        assert!(profile.contains("(allow file-read-metadata (literal \"/repos\"))"));
        assert!(!profile.contains("(allow file-read* (literal \"/repos\"))"));
        assert!(!profile.contains("(allow file-read-metadata (literal \"/\"))"));
        assert!(!profile.contains("(allow file-read* (literal \"/var\"))"));
    }

    #[test]
    fn ca_bundle_env_vars_allow_named_files_read_only_but_never_broad_dirs() {
        let root_dir = tempfile::tempdir().unwrap();
        let root = std::fs::canonicalize(root_dir.path()).unwrap();
        let cwd = root.join("task");
        let home = root.join("home");
        let certs = home.join("certs");
        std::fs::create_dir_all(&cwd).unwrap();
        std::fs::create_dir_all(&certs).unwrap();
        let bundle = home.join("corp-ca.pem");
        std::fs::write(&bundle, "-----BEGIN CERTIFICATE-----\n").unwrap();
        let env = HashMap::from([
            ("HOME".to_string(), home.display().to_string()),
            ("SSL_CERT_FILE".to_string(), "~/corp-ca.pem".to_string()),
            (
                "NODE_EXTRA_CA_CERTS".to_string(),
                bundle.display().to_string(),
            ),
            // A bundle var naming a directory is ignored.
            ("REQUESTS_CA_BUNDLE".to_string(), home.display().to_string()),
            // Directory vars: HOME and its ancestors are refused.
            (
                "SSL_CERT_DIR".to_string(),
                format!("{}:{}:/", home.display(), certs.display()),
            ),
        ]);
        let cmd = vec!["/bin/sh".to_string()];
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &cwd,
            env: &env,
            source_roots: &[],
            readonly_roots: &[],
        };
        let policy = build_policy(&spec, &[]).unwrap();
        assert!(policy.read_only.contains(&bundle));
        assert!(policy.read_only.contains(&certs));
        assert!(!policy.read_write.contains(&bundle));
        for broad in [home.as_path(), root.as_path(), Path::new("/")] {
            assert!(!policy.read_only.contains(&broad.to_path_buf()));
            assert!(!policy.read_write.contains(&broad.to_path_buf()));
        }
    }

    #[test]
    fn agy_policy_allows_antigravity_cli_rw_and_gemini_config_ro() {
        let root_dir = tempfile::tempdir().unwrap();
        let root = std::fs::canonicalize(root_dir.path()).unwrap();
        let cwd = root.join("task");
        let home = root.join("home");
        let gemini_config = home.join(".gemini/config");
        std::fs::create_dir_all(&cwd).unwrap();
        std::fs::create_dir_all(&gemini_config).unwrap();
        let env = HashMap::from([("HOME".to_string(), home.display().to_string())]);
        let cmd = vec!["/bin/sh".to_string()];
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &cwd,
            env: &env,
            source_roots: &[],
            readonly_roots: &[],
        };
        let policy = build_policy(&spec, &[]).unwrap();
        let cli_dir = home.join(".gemini/antigravity-cli");
        assert!(policy.read_write.contains(&cli_dir));
        assert!(policy.read_only.contains(&gemini_config));
        assert!(!policy.read_write.contains(&gemini_config));
        assert!(!policy.read_write.contains(&home.join(".gemini")));
        assert!(!policy.read_only.contains(&home.join(".gemini")));
    }

    /// Claude Code's macOS login lives in the login keychain; the sandbox must
    /// allow it or every run reports "Not logged in".
    #[cfg(target_os = "macos")]
    #[test]
    fn macos_policy_allows_login_keychain_under_home() {
        let root_dir = tempfile::tempdir().unwrap();
        let root = std::fs::canonicalize(root_dir.path()).unwrap();
        let cwd = root.join("task");
        let home = root.join("home");
        let keychains = home.join("Library/Keychains");
        std::fs::create_dir_all(&cwd).unwrap();
        std::fs::create_dir_all(&keychains).unwrap();
        let env = HashMap::from([("HOME".to_string(), home.display().to_string())]);
        let cmd = vec!["/bin/sh".to_string()];
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &cwd,
            env: &env,
            source_roots: &[],
            readonly_roots: &[],
        };
        let policy = build_policy(&spec, &[]).unwrap();
        assert!(policy.read_write.contains(&keychains));
        assert!(!policy.read_write.contains(&home.join("Library")));
        assert!(!policy.read_only.contains(&home.join("Library")));
    }

    /// Real Seatbelt enforcement: a sandboxed binary must start (dyld must
    /// find its shared cache), write its cwd, and be denied outside it.
    #[cfg(target_os = "macos")]
    #[test]
    fn macos_sandbox_execs_binaries_and_confines_writes() {
        let root_dir = tempfile::tempdir().unwrap();
        let root = std::fs::canonicalize(root_dir.path()).unwrap();
        let cwd = root.join("task");
        let outside = root.join("outside");
        std::fs::create_dir_all(&cwd).unwrap();
        std::fs::create_dir_all(&outside).unwrap();
        let home = root.join("home");
        std::fs::create_dir_all(&home).unwrap();
        let mut env = HashMap::new();
        env.insert("HOME".to_string(), home.display().to_string());
        env.insert("TMPDIR".to_string(), cwd.display().to_string());
        env.insert("PATH".to_string(), "/usr/bin:/bin".to_string());
        let config = SandboxConfig {
            enabled: true,
            extra_paths: Vec::new(),
        };
        let run = |script: &str| {
            let cmd = vec!["/bin/sh".to_string(), "-c".to_string(), script.to_string()];
            let spec = SandboxSpec {
                cmd: &cmd,
                cwd: &cwd,
                env: &env,
                source_roots: &[],
                readonly_roots: &[],
            };
            build_macos_command(&spec, &config)
                .unwrap()
                .current_dir(&cwd)
                .env_clear()
                .envs(&env)
                .output()
                .unwrap()
        };

        let ok = run("echo hi > inside.txt && cat inside.txt");
        assert!(
            ok.status.success(),
            "sandboxed exec failed: {:?} {}",
            ok.status,
            String::from_utf8_lossy(&ok.stderr)
        );
        assert_eq!(String::from_utf8_lossy(&ok.stdout).trim(), "hi");

        let denied = run(&format!("echo no > '{}/x.txt'", outside.display()));
        assert!(!denied.status.success());
        assert!(!outside.join("x.txt").exists());

        let denied_ls = run("ls /Users");
        assert!(!denied_ls.status.success());

        // realpath stats every ancestor (uv, node and cargo all canonicalize);
        // ancestors get metadata only, so listing them stays denied.
        let resolved = run(&format!(
            "/bin/realpath '{}'",
            cwd.join("inside.txt").display()
        ));
        assert!(
            resolved.status.success(),
            "realpath failed: {}",
            String::from_utf8_lossy(&resolved.stderr)
        );
        assert_eq!(
            String::from_utf8_lossy(&resolved.stdout).trim(),
            cwd.join("inside.txt").display().to_string()
        );
        let denied_parent = run(&format!("ls '{}'", root.display()));
        assert!(!denied_parent.status.success());

        // Launch like the daemon launches `claude`: through a PATH symlink to
        // the real binary, from a non-canonical cwd (`/var` -> `/private/var`).
        let real_dir = root.join("versions");
        let bin_dir = home.join("bin");
        std::fs::create_dir_all(&real_dir).unwrap();
        std::fs::create_dir_all(&bin_dir).unwrap();
        let real = real_dir.join("tool-1.0");
        std::fs::write(&real, "#!/bin/sh\necho linked-ok\n").unwrap();
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&real, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
        std::os::unix::fs::symlink(&real, bin_dir.join("tool")).unwrap();
        let raw_cwd = root_dir.path().join("task");
        let mut path_env = env.clone();
        path_env.insert(
            "PATH".to_string(),
            format!("{}:/usr/bin:/bin", bin_dir.display()),
        );
        let cmd = vec![bin_dir.join("tool").display().to_string()];
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &raw_cwd,
            env: &path_env,
            source_roots: &[],
            readonly_roots: &[],
        };
        let linked = build_macos_command(&spec, &config)
            .unwrap()
            .current_dir(&raw_cwd)
            .env_clear()
            .envs(&path_env)
            .output()
            .unwrap();
        assert!(
            linked.status.success(),
            "symlinked exec failed: {:?} {}",
            linked.status,
            String::from_utf8_lossy(&linked.stderr)
        );
        assert_eq!(String::from_utf8_lossy(&linked.stdout).trim(), "linked-ok");
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn handled_access_for_abi_gates_features() {
        assert!(linux::handled_access_for_abi(0).is_err());
        assert!(linux::handled_access_for_abi(-1).is_err());
        assert_eq!(linux::handled_access_for_abi(1).unwrap(), (1u64 << 13) - 1);
        assert_eq!(
            linux::handled_access_for_abi(2).unwrap(),
            ((1u64 << 13) - 1) | (1 << 13)
        );
        let abi3 = linux::handled_access_for_abi(3).unwrap();
        assert_eq!(abi3, (1u64 << 15) - 1);
        assert_eq!(linux::handled_access_for_abi(99).unwrap(), abi3);
    }

    #[cfg(target_os = "linux")]
    struct Fixture {
        _root_dir: tempfile::TempDir,
        root: PathBuf,
        cwd: PathBuf,
        home: PathBuf,
        secret: PathBuf,
        tmp: PathBuf,
        extra: PathBuf,
        gitdir: PathBuf,
        source_repo: PathBuf,
        repo_a: PathBuf,
        group_repo_b: PathBuf,
        env: HashMap<String, String>,
    }

    #[cfg(target_os = "linux")]
    impl Fixture {
        fn new() -> Self {
            let root_dir = tempdir_outside_tmp();
            let root = std::fs::canonicalize(root_dir.path()).unwrap();

            let cwd = root.join("worktree");
            std::fs::create_dir_all(&cwd).unwrap();

            let source_repo = root.join("source-repo");
            let gitdir = source_repo.join(".git/worktrees/wt");
            std::fs::create_dir_all(source_repo.join("src")).unwrap();
            std::fs::create_dir_all(&gitdir).unwrap();
            std::fs::write(source_repo.join("src/lib.rs"), "pub fn source() {}\n").unwrap();
            std::fs::write(source_repo.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
            std::fs::write(gitdir.join("commondir"), "../../\n").unwrap();
            std::fs::write(cwd.join(".git"), format!("gitdir: {}\n", gitdir.display())).unwrap();

            let secret = root.join("secret");
            std::fs::create_dir_all(&secret).unwrap();
            std::fs::write(secret.join("file.txt"), "top-secret\n").unwrap();
            let script = secret.join("tool.sh");
            std::fs::write(&script, "#!/bin/sh\necho unsandboxed-ok\n").unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
            }

            let home = root.join("home");
            std::fs::create_dir_all(home.join(".config/belphegor")).unwrap();
            std::fs::create_dir_all(home.join(".ssh")).unwrap();
            std::fs::create_dir_all(home.join(".aws")).unwrap();
            std::fs::write(
                home.join(".config/belphegor/config.toml"),
                "[secrets]\ntoken = \"nope\"\n",
            )
            .unwrap();
            std::fs::write(home.join(".ssh/id_rsa"), "PRIVATE KEY\n").unwrap();
            std::fs::write(home.join(".aws/credentials"), "[default]\n").unwrap();
            std::fs::write(
                home.join(".gitconfig"),
                "[user]\n\tname = Fixture\n\temail = fixture@example.test\n",
            )
            .unwrap();
            std::fs::write(home.join(".claude.json"), "{}\n").unwrap();
            std::fs::create_dir_all(home.join(".config/git")).unwrap();
            std::fs::write(home.join(".config/git/config"), "[core]\n\tpager = cat\n").unwrap();

            let tmp = root.join("tmp");
            std::fs::create_dir_all(&tmp).unwrap();
            let extra = root.join("extra");
            std::fs::create_dir_all(&extra).unwrap();

            let repos_root = root.join("repos");
            let repo_a = repos_root.join("repo-a");
            std::fs::create_dir_all(repo_a.join(".git")).unwrap();
            std::fs::create_dir_all(repo_a.join("src")).unwrap();
            std::fs::write(repo_a.join(".git/HEAD"), "ref: refs/heads/a\n").unwrap();
            std::fs::write(repo_a.join("src/file.txt"), "repo-a-source\n").unwrap();
            let group_repo_b = repos_root.join("group/repo-b");
            std::fs::create_dir_all(group_repo_b.join(".git")).unwrap();
            std::fs::create_dir_all(group_repo_b.join("src")).unwrap();
            std::fs::write(group_repo_b.join(".git/HEAD"), "ref: refs/heads/b\n").unwrap();
            std::fs::write(group_repo_b.join("src/file.txt"), "repo-b-source\n").unwrap();

            let env = HashMap::from([
                ("HOME".to_string(), home.display().to_string()),
                (
                    "PATH".to_string(),
                    std::env::var("PATH").unwrap_or_else(|_| "/usr/bin:/bin".to_string()),
                ),
                ("TMPDIR".to_string(), tmp.display().to_string()),
                (
                    "BELPHEGOR_REPOS_ROOT".to_string(),
                    repos_root.display().to_string(),
                ),
            ]);

            Self {
                _root_dir: root_dir,
                root,
                cwd,
                home,
                secret,
                tmp,
                extra,
                gitdir,
                source_repo,
                repo_a,
                group_repo_b,
                env,
            }
        }

        fn spec<'a>(
            &'a self,
            cmd: &'a [String],
            env: &'a HashMap<String, String>,
        ) -> SandboxSpec<'a> {
            self.spec_with_roots(cmd, env, std::slice::from_ref(&self.source_repo))
        }

        fn spec_with_roots<'a>(
            &'a self,
            cmd: &'a [String],
            env: &'a HashMap<String, String>,
            source_roots: &'a [PathBuf],
        ) -> SandboxSpec<'a> {
            SandboxSpec {
                cmd,
                cwd: &self.cwd,
                env,
                source_roots,
                readonly_roots: &[],
            }
        }
    }

    #[cfg(target_os = "linux")]
    fn run(spec: &SandboxSpec<'_>) -> std::process::Output {
        let mut command = build_command(spec).expect("build sandboxed command");
        command.current_dir(spec.cwd);
        command.env_clear();
        command.envs(spec.env.iter());
        command
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .output()
            .expect("spawn sandboxed command")
    }

    #[cfg(target_os = "linux")]
    fn assert_ok(spec: &SandboxSpec<'_>) -> String {
        let output = run(spec);
        assert!(
            output.status.success(),
            "command failed ({:?}): {}",
            output.status,
            String::from_utf8_lossy(&output.stderr)
        );
        String::from_utf8_lossy(&output.stdout).into_owned()
    }

    #[cfg(target_os = "linux")]
    fn assert_denied(spec: &SandboxSpec<'_>) {
        let output = run(spec);
        assert!(
            !output.status.success(),
            "command unexpectedly succeeded: {}",
            String::from_utf8_lossy(&output.stdout)
        );
    }

    #[cfg(target_os = "linux")]
    fn shell_script(script: &str) -> Vec<String> {
        vec!["/bin/sh".to_string(), "-c".to_string(), script.to_string()]
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn policy_builder_allowlists_and_denies_expected_paths() {
        let fixture = Fixture::new();
        let cmd = shell_script("true");
        let spec = fixture.spec(&cmd, &fixture.env);
        let policy = build_policy(&spec, &[]).unwrap();

        let canonical_source = fixture.source_repo.canonicalize().unwrap();
        assert!(policy.read_write.contains(&fixture.cwd));
        assert!(policy.read_write.contains(&canonical_source.join(".git")));
        assert!(policy.read_write.contains(&fixture.tmp));
        assert!(policy.read_write.contains(&fixture.home.join(".claude")));
        assert!(
            policy
                .read_write
                .contains(&fixture.home.join(".claude.json"))
        );
        assert!(
            policy
                .read_write
                .contains(&fixture.home.join(".config/opencode"))
        );
        assert!(
            policy
                .read_write
                .contains(&fixture.home.join(".cache/opencode"))
        );
        assert!(
            policy
                .read_write
                .contains(&fixture.home.join(".local/share/opencode"))
        );
        assert!(policy.read_only.contains(&canonical_source));
        assert!(policy.read_only.contains(&fixture.home.join(".gitconfig")));
        assert!(policy.read_only.contains(&fixture.home.join(".config/git")));
        assert!(
            policy
                .read_only
                .contains(&fixture.root.join("repos/repo-a/.git"))
        );
        assert!(
            policy
                .read_only
                .contains(&fixture.root.join("repos/group/repo-b/.git"))
        );

        let forbidden = [
            fixture.secret.clone(),
            fixture.home.join(".config/belphegor"),
            fixture.home.join(".ssh"),
            fixture.home.join(".aws"),
            fixture.root.join("repos/repo-a/src"),
        ];
        for path in forbidden {
            assert!(
                !policy.read_write.contains(&path) && !policy.read_only.contains(&path),
                "forbidden path present in policy: {}",
                path.display()
            );
        }
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn policy_builder_ignores_process_home_without_env_home() {
        let fixture = Fixture::new();
        let cmd = shell_script("true");
        let env: HashMap<String, String> = fixture
            .env
            .iter()
            .filter(|(key, _)| key.as_str() != "HOME")
            .map(|(key, value)| (key.clone(), value.clone()))
            .collect();
        let spec = fixture.spec(&cmd, &env);
        let policy = build_policy(&spec, &[]).unwrap();
        if let Some(process_home) = std::env::var_os("HOME").map(PathBuf::from)
            && !process_home.as_os_str().is_empty()
        {
            // The fixture itself can live under process HOME when /var/tmp is
            // unavailable (outer sandbox), but no other home path may leak in.
            assert!(
                !policy
                    .read_write
                    .iter()
                    .any(|p| p.starts_with(&process_home) && !p.starts_with(&fixture.root))
            );
            // PATH entries under the process home may be read-only, but
            // provider/cache dirs must not be created or allowed from it.
            assert!(!policy.read_write.contains(&process_home.join(".claude")));
            assert!(!policy.read_write.contains(&process_home.join(".cargo")));
        }
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_enforces_filesystem_policy() {
        let fixture = Fixture::new();
        let env = &fixture.env;

        // Inside cwd: read/write works.
        let cmd = shell_script("echo hello > inside.txt && cat inside.txt");
        assert_eq!(assert_ok(&fixture.spec(&cmd, env)), "hello\n");

        // Sibling secret file/dir: denied.
        let secret_file = fixture.secret.join("file.txt");
        assert_denied(&fixture.spec(
            &shell_script(&format!("cat '{}'", secret_file.display())),
            env,
        ));
        assert_denied(&fixture.spec(
            &shell_script(&format!("echo x > '{}/new.txt'", fixture.secret.display())),
            env,
        ));

        // Sensitive home paths: denied.
        for path in [
            fixture.home.join(".config/belphegor/config.toml"),
            fixture.home.join(".ssh/id_rsa"),
            fixture.home.join(".aws/credentials"),
        ] {
            assert_denied(&fixture.spec(&shell_script(&format!("cat '{}'", path.display())), env));
        }

        // Provider state dirs and ~/.claude.json: writable.
        assert_ok(&fixture.spec(
            &shell_script(
                "echo a > \"$HOME/.claude/state\" && echo b > \"$HOME/.config/opencode/state\" && echo c > \"$HOME/.local/share/opencode/state\" && echo d > \"$HOME/.cache/opencode/state\" && echo j > \"$HOME/.claude.json\"",
            ),
            env,
        ));
        assert!(fixture.home.join(".claude/state").is_file());
        assert!(fixture.home.join(".config/opencode/state").is_file());
        assert!(fixture.home.join(".local/share/opencode/state").is_file());
        assert!(fixture.home.join(".cache/opencode/state").is_file());
        assert_eq!(
            std::fs::read_to_string(fixture.home.join(".claude.json")).unwrap(),
            "j\n"
        );

        // Read-only git config is readable; writing it is denied.
        assert_ok(&fixture.spec(
            &shell_script(
                "cat \"$HOME/.gitconfig\" >/dev/null && cat \"$HOME/.config/git/config\" >/dev/null",
            ),
            env,
        ));
        assert_denied(&fixture.spec(&shell_script("echo x >> \"$HOME/.gitconfig\""), env));

        // Build caches: writable.
        assert_ok(&fixture.spec(
            &shell_script(
                "echo c > \"$HOME/.cargo/registry-cache\" && echo n > \"$HOME/.npm/_cacache\" && echo u > \"$HOME/.cache/uv/cache\"",
            ),
            env,
        ));
        assert!(fixture.home.join(".cargo/registry-cache").is_file());
        assert!(fixture.home.join(".npm/_cacache").is_file());
        assert!(fixture.home.join(".cache/uv/cache").is_file());

        // Sensitive home writes are denied too.
        for rel in [
            ".config/belphegor/evil.toml",
            ".ssh/authorized_keys",
            ".aws/credentials",
        ] {
            assert_denied(&fixture.spec(&shell_script(&format!("echo x > \"$HOME/{rel}\"")), env));
        }

        // Temp: writable.
        assert_ok(&fixture.spec(&shell_script("echo tmp > \"$TMPDIR/scratch.txt\""), env));
        assert!(fixture.tmp.join("scratch.txt").is_file());

        // System reads: allowed.
        assert_ok(&fixture.spec(&shell_script("head -c 1 /etc/passwd > /dev/null"), env));

        // Worktree git metadata: writable; owning source root: readable, not writable.
        assert_ok(&fixture.spec(
            &shell_script(&format!(
                "echo lock > '{}/index.lock'",
                fixture.gitdir.display()
            )),
            env,
        ));
        assert!(fixture.gitdir.join("index.lock").is_file());
        assert_ok(&fixture.spec(
            &shell_script(&format!(
                "cat '{}/src/lib.rs'",
                fixture.source_repo.display()
            )),
            env,
        ));
        assert_denied(&fixture.spec(
            &shell_script(&format!(
                "echo x > '{}/evil.txt'",
                fixture.source_repo.display()
            )),
            env,
        ));

        // Repo .git under repos root: readable; repo sources: denied.
        assert_ok(&fixture.spec(
            &shell_script(&format!("cat '{}/.git/HEAD'", fixture.repo_a.display())),
            env,
        ));
        assert_denied(&fixture.spec(
            &shell_script(&format!("cat '{}/src/file.txt'", fixture.repo_a.display())),
            env,
        ));
        assert_ok(&fixture.spec(
            &shell_script(&format!(
                "cat '{}/.git/HEAD'",
                fixture.group_repo_b.display()
            )),
            env,
        ));
        assert_denied(&fixture.spec(
            &shell_script(&format!(
                "cat '{}/src/file.txt'",
                fixture.group_repo_b.display()
            )),
            env,
        ));

        // Executing/reading a script in a denied sibling dir: denied.
        let script = fixture.secret.join("tool.sh");
        assert_denied(&fixture.spec(
            &shell_script(&format!("/bin/sh '{}'", script.display())),
            env,
        ));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_extra_paths_and_disabled_mode() {
        let fixture = Fixture::new();
        let mut env = fixture.env.clone();
        env.insert(
            "BELPHEGOR_SANDBOX_EXTRA_PATHS".to_string(),
            serde_json::to_string(&[fixture.extra.display().to_string()]).unwrap(),
        );
        assert_ok(&fixture.spec(
            &shell_script(&format!(
                "echo extra > '{}/out.txt'",
                fixture.extra.display()
            )),
            &env,
        ));
        assert!(fixture.extra.join("out.txt").is_file());

        // extra path tilde expansion uses the run HOME from spec.env.
        let home_extra = fixture.home.join("home-extra");
        std::fs::create_dir_all(&home_extra).unwrap();
        let mut tilde_env = fixture.env.clone();
        tilde_env.insert(
            "BELPHEGOR_SANDBOX_EXTRA_PATHS".to_string(),
            r#"["~/home-extra"]"#.to_string(),
        );
        assert_ok(&fixture.spec(
            &shell_script("echo tilde > \"$HOME/home-extra/out.txt\""),
            &tilde_env,
        ));
        assert!(home_extra.join("out.txt").is_file());

        // Disabled sandbox allows what the sandboxed run denies.
        let script = fixture.secret.join("tool.sh");
        let mut disabled_env = fixture.env.clone();
        disabled_env.insert("BELPHEGOR_SANDBOX_ENABLED".to_string(), "0".to_string());
        assert_eq!(
            assert_ok(&fixture.spec(
                &shell_script(&format!("/bin/sh '{}'", script.display())),
                &disabled_env
            )),
            "unsandboxed-ok\n"
        );
        assert_eq!(
            assert_ok(&fixture.spec(
                &shell_script(&format!(
                    "cat '{}'",
                    fixture.secret.join("file.txt").display()
                )),
                &disabled_env
            )),
            "top-secret\n"
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_allows_cache_and_target_dir_overrides() {
        let fixture = Fixture::new();
        let custom = |name: &str| fixture.root.join(name).display().to_string();
        let mut env = fixture.env.clone();
        for (key, name) in [
            ("CARGO_HOME", "custom-cargo"),
            ("CARGO_TARGET_DIR", "custom-target"),
            ("GOCACHE", "custom-gocache"),
            ("GOMODCACHE", "custom-gomodcache"),
            ("GOPATH", "custom-gopath"),
            ("NPM_CONFIG_CACHE", "custom-npm"),
            ("UV_CACHE_DIR", "custom-uv"),
            ("XDG_CACHE_HOME", "custom-xdg"),
            ("XDG_CONFIG_HOME", "custom-xdg-config"),
            ("XDG_DATA_HOME", "custom-xdg-data"),
            ("CLAUDE_CONFIG_DIR", "custom-claude"),
        ] {
            env.insert(key.to_string(), custom(name));
        }
        let xdg_git = fixture.root.join("custom-xdg-config/git");
        std::fs::create_dir_all(&xdg_git).unwrap();
        std::fs::write(xdg_git.join("config"), "[core]\n\tpager = cat\n").unwrap();
        assert_ok(&fixture.spec(
            &shell_script(
                "echo a > \"$CARGO_HOME/x\" && echo b > \"$CARGO_TARGET_DIR/x\" && echo g1 > \"$GOCACHE/x\" && echo g2 > \"$GOMODCACHE/x\" && echo g3 > \"$GOPATH/x\" && echo c > \"$NPM_CONFIG_CACHE/x\" && echo d > \"$UV_CACHE_DIR/x\" && echo e > \"$XDG_CACHE_HOME/x\" && echo o > \"$XDG_CONFIG_HOME/opencode/x\" && echo s > \"$XDG_DATA_HOME/opencode/x\" && echo l > \"$CLAUDE_CONFIG_DIR/x\" && cat \"$XDG_CONFIG_HOME/git/config\"",
            ),
            &env,
        ));
        for name in [
            "custom-cargo",
            "custom-target",
            "custom-gocache",
            "custom-gomodcache",
            "custom-gopath",
            "custom-npm",
            "custom-uv",
            "custom-xdg",
            "custom-xdg-config/opencode",
            "custom-xdg-data/opencode",
            "custom-claude",
        ] {
            assert!(fixture.root.join(name).join("x").is_file(), "{name}");
        }
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_allows_default_xdg_and_go_caches() {
        let fixture = Fixture::new();
        assert_ok(&fixture.spec(
            &shell_script(
                "mkdir -p \"$HOME/.cache/custom-tool\" \"$HOME/.cache/go-build\" \"$HOME/go/pkg/mod\" \"$HOME/go/bin\" && \
                 echo a > \"$HOME/.cache/custom-tool/x\" && \
                 echo b > \"$HOME/.cache/go-build/x\" && \
                 echo c > \"$HOME/go/pkg/mod/x\" && \
                 echo d > \"$HOME/go/bin/x\"",
            ),
            &fixture.env,
        ));
        for rel in [
            ".cache/custom-tool/x",
            ".cache/go-build/x",
            "go/pkg/mod/x",
            "go/bin/x",
        ] {
            assert!(fixture.home.join(rel).is_file(), "{rel}");
        }
    }

    #[test]
    fn policy_and_seatbelt_include_xdg_and_go_caches() {
        let root_dir = tempfile::tempdir().unwrap();
        let root = std::fs::canonicalize(root_dir.path()).unwrap();
        let cwd = root.join("task");
        let home = root.join("home");
        std::fs::create_dir_all(&cwd).unwrap();
        std::fs::create_dir_all(&home).unwrap();
        let env = HashMap::from([("HOME".to_string(), home.display().to_string())]);
        let cmd = vec!["/bin/sh".to_string()];
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &cwd,
            env: &env,
            source_roots: &[],
            readonly_roots: &[],
        };
        let policy = build_policy(&spec, &[]).unwrap();
        let profile = seatbelt_profile(&policy);

        let mut expected_rw = vec![
            home.join(".cache"),
            home.join("go"),
            home.join("go/pkg/mod"),
        ];
        #[cfg(target_os = "macos")]
        {
            expected_rw.push(home.join("Library/Caches"));
            expected_rw.push(home.join("Library/Caches/go-build"));
        }
        #[cfg(not(target_os = "macos"))]
        {
            expected_rw.push(home.join(".cache/go-build"));
        }

        for path in &expected_rw {
            assert!(
                policy.read_write.contains(path),
                "expected {} in policy.read_write",
                path.display()
            );
            let rule = format!(
                "(allow file-read* file-write* (subpath {}))",
                seatbelt_quote(path)
            );
            assert!(
                profile.contains(&rule),
                "expected seatbelt rule `{rule}` in profile"
            );
        }

        let no_home_env = HashMap::from([
            (
                "GOCACHE".to_string(),
                root.join("nohome-gocache").display().to_string(),
            ),
            (
                "GOMODCACHE".to_string(),
                root.join("nohome-gomodcache").display().to_string(),
            ),
            (
                "GOPATH".to_string(),
                root.join("nohome-gopath").display().to_string(),
            ),
        ]);
        let no_home_spec = SandboxSpec {
            cmd: &cmd,
            cwd: &cwd,
            env: &no_home_env,
            source_roots: &[],
            readonly_roots: &[],
        };
        let no_home_policy = build_policy(&no_home_spec, &[]).unwrap();
        for name in ["nohome-gocache", "nohome-gomodcache", "nohome-gopath"] {
            let path = root.join(name);
            assert!(
                no_home_policy.read_write.contains(&path),
                "expected {} in no_home_policy.read_write",
                path.display()
            );
        }
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_worktree_can_edit_and_commit() {
        let fixture = Fixture::new();
        let source = fixture.root.join("git-source");
        let worktree = fixture.root.join("git-worktree");
        std::fs::create_dir_all(&source).unwrap();
        std::fs::write(source.join("file.txt"), "base\n").unwrap();
        let git = |args: &[&str], cwd: &Path| {
            let output = std::process::Command::new("git")
                .args(args)
                .current_dir(cwd)
                .env_clear()
                .envs(fixture.env.iter())
                .output()
                .unwrap();
            assert!(
                output.status.success(),
                "git {args:?} failed: {}",
                String::from_utf8_lossy(&output.stderr)
            );
        };
        git(&["init", "-q"], &source);
        git(&["add", "file.txt"], &source);
        git(&["commit", "-q", "-m", "init"], &source);
        git(
            &[
                "worktree",
                "add",
                "-q",
                "-b",
                "sandbox-wt",
                worktree.to_str().unwrap(),
            ],
            &source,
        );
        // A writable child `.git` pointer must never widen the sandbox.
        std::fs::create_dir_all(worktree.join("tricky")).unwrap();
        std::fs::write(
            worktree.join("tricky/.git"),
            format!("gitdir: {}\n", fixture.secret.display()),
        )
        .unwrap();

        let roots = [source.clone()];
        let cmd = shell_script(
            "echo edit >> file.txt && git add file.txt && git commit -q -m edit && git log -1 --pretty=%s",
        );
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &worktree,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        assert_eq!(assert_ok(&spec), "edit\n");
        assert_eq!(
            std::fs::read_to_string(worktree.join("file.txt")).unwrap(),
            "base\nedit\n"
        );
        assert_eq!(
            std::fs::read_to_string(source.join("file.txt")).unwrap(),
            "base\n"
        );
        let read_secret = shell_script(&format!("cat '{}/file.txt'", fixture.secret.display()));
        let escape_spec = SandboxSpec {
            cmd: &read_secret,
            cwd: &worktree,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        assert_denied(&escape_spec);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_ignores_mutable_git_pointers_in_writable_cwd() {
        let fixture = Fixture::new();
        let secret_git = format!("gitdir: {}\n", fixture.secret.display());
        std::fs::write(fixture.cwd.join(".git"), &secret_git).unwrap();
        let child = fixture.cwd.join("child");
        std::fs::create_dir_all(&child).unwrap();
        std::fs::write(child.join(".git"), &secret_git).unwrap();
        let roots = [fixture.source_repo.clone()];

        let read_secret = shell_script(&format!(
            "cat '{}/file.txt'",
            fixture.secret.join("file.txt").display()
        ));
        let read_spec = SandboxSpec {
            cmd: &read_secret,
            cwd: &fixture.cwd,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        assert_denied(&read_spec);

        let write_secret =
            shell_script(&format!("echo x > '{}/evil.txt'", fixture.secret.display()));
        let write_spec = SandboxSpec {
            cmd: &write_secret,
            cwd: &fixture.cwd,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        assert_denied(&write_spec);

        let policy = build_policy(&read_spec, &[]).unwrap();
        let canonical_secret = fixture.secret.canonicalize().unwrap();
        assert!(
            !policy
                .read_write
                .iter()
                .any(|path| path.starts_with(&canonical_secret))
        );
        assert!(
            !policy
                .read_only
                .iter()
                .any(|path| path.starts_with(&canonical_secret))
        );
        // The explicitly trusted repo root still allows its own `.git` dir.
        let trusted_git = shell_script(&format!(
            "echo lock > '{}/.git/index.lock'",
            fixture.source_repo.display()
        ));
        let trusted_spec = SandboxSpec {
            cmd: &trusted_git,
            cwd: &fixture.cwd,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        assert_ok(&trusted_spec);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_readonly_candidate_roots_allow_planning_without_writes() {
        let fixture = Fixture::new();
        let suite = fixture.root.join("repos/suite");
        let api = suite.join("api");
        let web = suite.join("web");
        for (repo, content) in [(&api, "api-source\n"), (&web, "web-source\n")] {
            std::fs::create_dir_all(repo.join("src")).unwrap();
            std::fs::create_dir_all(repo.join(".git")).unwrap();
            std::fs::write(repo.join("src/file.txt"), content).unwrap();
            std::fs::write(repo.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
        }
        let readonly = [api.clone(), web.clone()];
        fn spec<'a>(
            fixture: &'a Fixture,
            cmd: &'a [String],
            readonly: &'a [PathBuf],
        ) -> SandboxSpec<'a> {
            SandboxSpec {
                cmd,
                cwd: &fixture.cwd,
                env: &fixture.env,
                source_roots: &[],
                readonly_roots: readonly,
            }
        }
        // Candidate source files and `.git` are readable; parent listing works.
        let read_cmd = shell_script(&format!(
            "cat '{}/src/file.txt' && cat '{}/.git/HEAD' && ls '{}'",
            api.display(),
            api.display(),
            suite.display()
        ));
        let out = assert_ok(&spec(&fixture, &read_cmd, &readonly));
        assert!(out.contains("api-source"));
        assert!(out.contains("ref: refs/heads/main"));
        assert!(out.contains("api"));
        assert!(out.contains("web"));

        // Candidate writes (source and git metadata) are denied.
        let write_source = shell_script(&format!("echo x > '{}/src/file.txt'", api.display()));
        assert_denied(&spec(&fixture, &write_source, &readonly));
        let write_git = shell_script(&format!("echo x > '{}/.git/evil'", api.display()));
        assert_denied(&spec(&fixture, &write_git, &readonly));

        // Unrelated repo sources under repos_root remain denied; their `.git` stays read-only.
        let unrelated_source = shell_script(&format!(
            "cat '{}/src/file.txt'",
            fixture.group_repo_b.display()
        ));
        assert_denied(&spec(&fixture, &unrelated_source, &readonly));
        let other_source =
            shell_script(&format!("cat '{}/src/file.txt'", fixture.repo_a.display()));
        assert_denied(&spec(&fixture, &other_source, &readonly));
        let sibling_git_read = shell_script(&format!(
            "cat '{}/.git/HEAD'",
            fixture.group_repo_b.display()
        ));
        assert_ok(&spec(&fixture, &sibling_git_read, &readonly));
        let sibling_git_write = shell_script(&format!(
            "echo x > '{}/.git/evil'",
            fixture.group_repo_b.display()
        ));
        assert_denied(&spec(&fixture, &sibling_git_write, &readonly));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_multi_repo_selected_root_only() {
        let fixture = Fixture::new();
        let roots = [fixture.repo_a.clone()];
        let cmd = shell_script(&format!(
            "echo write > '{}/.git/allow-write' && cat '{}/src/file.txt' && cat '{}/.git/HEAD'",
            fixture.repo_a.display(),
            fixture.repo_a.display(),
            fixture.group_repo_b.display()
        ));
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &fixture.cwd,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        let out = assert_ok(&spec);
        assert!(out.contains("repo-a-source"));
        assert!(out.contains("ref: refs/heads/b"));
        assert!(
            std::fs::read_to_string(fixture.repo_a.join(".git/allow-write"))
                .unwrap()
                .contains("write")
        );

        let unselected_source = shell_script(&format!(
            "cat '{}/src/file.txt'",
            fixture.group_repo_b.display()
        ));
        let unselected_source_spec = SandboxSpec {
            cmd: &unselected_source,
            cwd: &fixture.cwd,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        assert_denied(&unselected_source_spec);

        let unselected_git_write = shell_script(&format!(
            "echo x > '{}/.git/evil'",
            fixture.group_repo_b.display()
        ));
        let unselected_git_spec = SandboxSpec {
            cmd: &unselected_git_write,
            cwd: &fixture.cwd,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        assert_denied(&unselected_git_spec);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn build_command_fails_closed_on_invalid_sandbox_input() {
        let fixture = Fixture::new();
        let empty: Vec<String> = Vec::new();
        let spec = SandboxSpec {
            cmd: &empty,
            cwd: &fixture.cwd,
            env: &fixture.env,
            source_roots: &[],
            readonly_roots: &[],
        };
        assert!(build_command(&spec).is_err());

        let cmd = shell_script("true");
        let missing = fixture.root.join("missing-cwd");
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &missing,
            env: &fixture.env,
            source_roots: &[],
            readonly_roots: &[],
        };
        let err = build_command(&spec).unwrap_err();
        assert!(err.to_string().contains("cannot resolve sandbox cwd"));
    }

    #[cfg(unix)]
    #[test]
    fn path_node_tools_resolve_symlinks_without_allowing_their_parents() {
        let root = tempfile::tempdir().unwrap();
        let root = std::fs::canonicalize(root.path()).unwrap();
        let prefix = root.join("node-runtime");
        let npm_pkg = prefix.join("lib/node_modules/npm");
        let cli = npm_pkg.join("bin/npx-cli.js");
        std::fs::create_dir_all(cli.parent().unwrap()).unwrap();
        std::fs::write(&cli, "#!/usr/bin/env node\n").unwrap();
        let node_bin = prefix.join("bin/node");
        std::fs::create_dir_all(node_bin.parent().unwrap()).unwrap();
        std::fs::write(&node_bin, "").unwrap();
        std::os::unix::fs::symlink(
            "../lib/node_modules/npm/bin/npx-cli.js",
            prefix.join("bin/npx"),
        )
        .unwrap();
        let path_bin = root.join("local/bin");
        std::fs::create_dir_all(&path_bin).unwrap();
        std::os::unix::fs::symlink(&node_bin, path_bin.join("node")).unwrap();
        std::os::unix::fs::symlink(prefix.join("bin/npx"), path_bin.join("npx")).unwrap();

        let cmd = vec!["/bin/sh".to_string()];
        let env = HashMap::from([
            ("HOME".to_string(), root.display().to_string()),
            ("PATH".to_string(), path_bin.display().to_string()),
        ]);
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &root,
            env: &env,
            source_roots: &[],
            readonly_roots: &[],
        };
        let mut read_only = Vec::new();
        add_path_dirs_and_executable(&spec, &root, &mut read_only, &mut Vec::new());

        assert!(read_only.contains(&cli));
        assert!(read_only.contains(&npm_pkg));
        assert!(read_only.contains(&node_bin));
        assert!(!read_only.contains(&prefix));
        assert!(!read_only.contains(&prefix.join("lib")));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_explicit_source_root_is_read_only() {
        let fixture = Fixture::new();
        let explicit = fixture.root.join("explicit-source");
        std::fs::create_dir_all(&explicit).unwrap();
        std::fs::write(explicit.join("readable.txt"), "explicit\n").unwrap();
        let cmd = shell_script(&format!("cat '{}/readable.txt'", explicit.display()));
        let roots = [explicit.clone()];
        let spec = SandboxSpec {
            cmd: &cmd,
            cwd: &fixture.cwd,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        assert_eq!(assert_ok(&spec), "explicit\n");

        let write_cmd = shell_script(&format!("echo x > '{}/blocked.txt'", explicit.display()));
        let write_spec = SandboxSpec {
            cmd: &write_cmd,
            cwd: &fixture.cwd,
            env: &fixture.env,
            source_roots: &roots,
            readonly_roots: &[],
        };
        assert_denied(&write_spec);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_allows_agy_hooks_read_only_without_exposing_state_root() {
        let fixture = Fixture::new();
        let state_root = fixture.home.join(".local/share/belphegor");
        let hooks_dir = state_root.join("agy-hooks/researcher-flash");
        let board_dir = state_root.join("board");
        std::fs::create_dir_all(hooks_dir.join(".agents")).unwrap();
        std::fs::create_dir_all(&board_dir).unwrap();
        std::fs::write(hooks_dir.join(".agents/hooks.json"), "{}\n").unwrap();
        std::fs::write(board_dir.join("board.sqlite3"), "secret-db\n").unwrap();

        let read_cmd = shell_script(&format!("cat '{}/.agents/hooks.json'", hooks_dir.display()));
        assert_eq!(assert_ok(&fixture.spec(&read_cmd, &fixture.env)), "{}\n");

        let write_cmd = shell_script(&format!("echo x > '{}/evil'", hooks_dir.display()));
        assert_denied(&fixture.spec(&write_cmd, &fixture.env));

        let board_cmd = shell_script(&format!("cat '{}/board.sqlite3'", board_dir.display()));
        assert_denied(&fixture.spec(&board_cmd, &fixture.env));

        let custom_state = fixture.root.join("custom-state");
        let custom_hooks = custom_state.join("agy-hooks/custom");
        std::fs::create_dir_all(custom_hooks.join(".agents")).unwrap();
        std::fs::write(custom_hooks.join(".agents/hooks.json"), "{\"ok\":true}\n").unwrap();
        let mut custom_env = fixture.env.clone();
        custom_env.insert(
            "BELPHEGOR_STATE_ROOT".to_string(),
            custom_state.display().to_string(),
        );
        let custom_cmd = shell_script(&format!(
            "cat '{}/.agents/hooks.json'",
            custom_hooks.display()
        ));
        assert_eq!(
            assert_ok(&fixture.spec(&custom_cmd, &custom_env)),
            "{\"ok\":true}\n"
        );
    }
}
