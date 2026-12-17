//! Fake-$HOME smoke test for `install.sh` (Rust daemon installer).
//!
//! The installer must work from a clean HOME with only cargo available: it builds
//! the release binary, installs `~/.local/bin/belphegord`, runs
//! `belphegord --init-config`, links the repo, installs/enables the systemd
//! unit, leaves existing configs and provider skill directories untouched.

use std::fs;
use std::os::unix::fs::{PermissionsExt, symlink};
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

const REQUIRED_FILES: &[&str] = &[
    "install.sh",
    "belphegor.service",
    "config.example.toml",
    "backend/Cargo.toml",
    "backend/Cargo.lock",
];

// The installed binary fake: behaves like `belphegord --init-config` (creates a
// private config only when absent) and records every invocation.
const FAKE_BELPHEGORD: &str = r#"#!/bin/sh
printf '%s\n' "$*" >> "$HOME/stub-belphegord.log"
if [ "${1:-}" = "--init-config" ]; then
  cfg="${BELPHEGOR_CONFIG_FILE:-$HOME/.config/belphegor/config.toml}"
  if [ ! -f "$cfg" ]; then
    dir="$(dirname "$cfg")"
    mkdir -p "$dir"
    chmod 700 "$dir"
    {
      printf '# Belphegor configuration (the only file you edit).\n'
      printf 'config_version = 1\n\n[secrets]\n'
      printf 'webhook_secret = "stubsecret"\n'
    } > "$cfg"
    chmod 600 "$cfg"
  fi
  printf 'Config ready: %s\n' "$cfg"
  printf 'Console: http://localhost:8787/kanban\n'
fi
exit 0
"#;

fn fake_cargo() -> String {
    format!(
        r#"#!/bin/sh
printf '%s\n' "$*" >> "$HOME/stub-cargo.log"
if [ "$1" != "build" ]; then
  echo "unexpected cargo args: $*" >&2
  exit 1
fi
mkdir -p target/release
cat > target/release/belphegord <<'BELPHEGORD_EOF'
{FAKE_BELPHEGORD}BELPHEGORD_EOF
chmod +x target/release/belphegord
"#
    )
}

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("backend crate lives inside the repo")
        .to_path_buf()
}

fn write_exe(path: &Path, body: &str) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).unwrap();
    }
    fs::write(path, body).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

fn mode(path: &Path) -> u32 {
    fs::metadata(path).unwrap().permissions().mode() & 0o777
}

fn make_fixture(root: &Path) -> PathBuf {
    let src = root.join("repo");
    let base = repo_root();
    for name in REQUIRED_FILES {
        let target = src.join(name);
        fs::create_dir_all(target.parent().unwrap()).unwrap();
        fs::copy(base.join(name), &target).unwrap();
    }
    fs::set_permissions(src.join("install.sh"), fs::Permissions::from_mode(0o755)).unwrap();
    src
}

fn write_stubs(bindir: &Path) {
    fs::create_dir_all(bindir).unwrap();
    write_exe(&bindir.join("cargo"), &fake_cargo());
    write_exe(
        &bindir.join("systemctl"),
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$HOME/stub-systemctl.log\"\nexit 0\n",
    );
    // The installer must never need or call these.
    for name in ["python3", "uv"] {
        write_exe(
            &bindir.join(name),
            &format!("#!/bin/sh\nprintf 'called\\n' >> \"$HOME/forbidden-{name}.log\"\nexit 99\n"),
        );
    }
}

fn bash() -> &'static str {
    if Path::new("/bin/bash").exists() {
        "/bin/bash"
    } else {
        "bash"
    }
}

fn path_env() -> String {
    std::env::var("PATH").unwrap_or_default()
}

fn run_install(src: &Path, home: &Path, bindir: &Path) -> Output {
    Command::new(bash())
        .arg(src.join("install.sh"))
        .env("HOME", home)
        .env("PATH", format!("{}:{}", bindir.display(), path_env()))
        .env_remove("BELPHEGOR_CONFIG_FILE")
        .env_remove("BELPHEGOR_ENV_FILE")
        .output()
        .unwrap()
}

fn assert_no_forbidden_tools(home: &Path) {
    for name in ["python3", "uv"] {
        assert!(
            !home.join(format!("forbidden-{name}.log")).exists(),
            "install.sh invoked {name}"
        );
    }
}

fn stdout(out: &Output) -> String {
    String::from_utf8_lossy(&out.stdout).into_owned()
}

fn stderr(out: &Output) -> String {
    String::from_utf8_lossy(&out.stderr).into_owned()
}

fn assert_ok(out: &Output) {
    assert!(
        out.status.success(),
        "install.sh failed with {:?}\nstdout:\n{}\nstderr:\n{}",
        out.status.code(),
        stdout(out),
        stderr(out)
    );
}

#[test]
fn fresh_install_builds_installs_and_bootstraps() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let home = root.join("home");
    fs::create_dir_all(&home).unwrap();
    let bindir = root.join("bin");
    let src = make_fixture(root);
    write_stubs(&bindir);

    let out = run_install(&src, &home, &bindir);
    assert_ok(&out);
    assert_no_forbidden_tools(&home);

    // cargo built the locked release daemon and the binary was installed 0755.
    let cargo_log = fs::read_to_string(home.join("stub-cargo.log")).unwrap();
    assert_eq!(
        cargo_log.lines().collect::<Vec<_>>(),
        ["build --release --locked"]
    );
    let binary = home.join(".local/bin/belphegord");
    assert!(binary.is_file());
    assert_eq!(mode(&binary), 0o755);
    assert!(
        fs::read_to_string(&binary)
            .unwrap()
            .contains("stub-belphegord.log")
    );
    let invoke_log = fs::read_to_string(home.join("stub-belphegord.log")).unwrap();
    assert_eq!(invoke_log.lines().collect::<Vec<_>>(), ["--init-config"]);
    assert!(stdout(&out).contains("Config ready:"));
    assert!(stdout(&out).contains("Console:"));

    // --init-config created the private config via the installed binary.
    let config = home.join(".config/belphegor/config.toml");
    assert!(config.is_file());
    let raw = fs::read_to_string(&config).unwrap();
    assert!(raw.starts_with("# Belphegor configuration (the only file you edit)."));
    assert!(raw.contains("[secrets]"));
    assert!(raw.contains("webhook_secret = \""));
    assert_eq!(mode(&config), 0o600);
    assert_eq!(mode(config.parent().unwrap()), 0o700);

    // Unit copied and enabled; symlink points at the repo.
    let unit = home.join(".config/systemd/user/belphegor.service");
    assert_eq!(
        fs::read_to_string(&unit).unwrap(),
        fs::read_to_string(src.join("belphegor.service")).unwrap()
    );
    let systemctl_log = fs::read_to_string(home.join("stub-systemctl.log")).unwrap();
    assert_eq!(
        systemctl_log.lines().collect::<Vec<_>>(),
        ["--user daemon-reload", "--user enable belphegor.service"]
    );
    let link = home.join("workspace/belphegor");
    assert!(
        fs::symlink_metadata(&link)
            .unwrap()
            .file_type()
            .is_symlink()
    );
    assert_eq!(
        fs::canonicalize(&link).unwrap(),
        fs::canonicalize(&src).unwrap()
    );
    assert!(stdout(&out).contains("belphegord"));
}

#[test]
fn rerun_preserves_user_config_marker() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let home = root.join("home");
    fs::create_dir_all(&home).unwrap();
    let bindir = root.join("bin");
    let src = make_fixture(root);
    write_stubs(&bindir);

    assert_ok(&run_install(&src, &home, &bindir));

    let config = home.join(".config/belphegor/config.toml");
    let marker = "\n# user marker: keep me\n";
    fs::write(
        &config,
        format!("{}{}", fs::read_to_string(&config).unwrap(), marker),
    )
    .unwrap();
    let snapshot = fs::read_to_string(&config).unwrap();

    assert_ok(&run_install(&src, &home, &bindir));
    assert_eq!(fs::read_to_string(&config).unwrap(), snapshot);
    let invoke_log = fs::read_to_string(home.join("stub-belphegord.log")).unwrap();
    assert_eq!(
        invoke_log.lines().collect::<Vec<_>>(),
        ["--init-config", "--init-config"]
    );
    assert_no_forbidden_tools(&home);
}

#[test]
fn never_mutates_provider_skill_directories() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let home = root.join("home");
    fs::create_dir_all(&home).unwrap();
    let bindir = root.join("bin");
    let src = make_fixture(root);
    write_stubs(&bindir);

    // An existing link into this repo's own skill survives.
    let repo_skill = src.join("skills/belphegor");
    fs::create_dir_all(&repo_skill).unwrap();
    fs::write(repo_skill.join("SKILL.md"), "# skill\n").unwrap();
    let skills_home = home.join(".claude/skills");
    fs::create_dir_all(&skills_home).unwrap();
    let link = skills_home.join("belphegor");
    symlink(&repo_skill, &link).unwrap();

    assert_ok(&run_install(&src, &home, &bindir));

    assert!(
        fs::symlink_metadata(&link)
            .unwrap()
            .file_type()
            .is_symlink()
    );
    assert_eq!(
        fs::canonicalize(&link).unwrap(),
        fs::canonicalize(&repo_skill).unwrap()
    );
    assert!(!home.join(".config/opencode/skills").exists());
}

fn find_in_path(name: &str) -> Option<PathBuf> {
    std::env::split_paths(&std::env::var_os("PATH")?)
        .map(|dir| dir.join(name))
        .find(|candidate| candidate.is_file())
}

#[test]
fn missing_cargo_fails_cleanly() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let home = root.join("home");
    fs::create_dir_all(&home).unwrap();
    let bindir = root.join("bin");
    let src = make_fixture(root);
    write_stubs(&bindir);

    let empty_bin = root.join("no-cargo-bin");
    fs::create_dir_all(&empty_bin).unwrap();
    let dirname = find_in_path("dirname").expect("dirname on PATH");
    symlink(dirname, empty_bin.join("dirname")).unwrap();

    let out = Command::new(bash())
        .arg(src.join("install.sh"))
        .env("HOME", &home)
        .env("PATH", &empty_bin)
        .env_remove("BELPHEGOR_CONFIG_FILE")
        .env_remove("BELPHEGOR_ENV_FILE")
        .output()
        .unwrap();

    assert!(!out.status.success());
    assert!(stderr(&out).contains("cargo not found"));
    assert!(!home.join(".local/bin/belphegord").exists());
    assert!(!home.join(".config/belphegor/config.toml").exists());
    assert!(!home.join(".config/systemd/user/belphegor.service").exists());
}
