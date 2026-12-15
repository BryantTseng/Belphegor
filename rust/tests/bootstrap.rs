//! Port of the former `tests/test_config_bootstrap.py` (archived under
//! `archive/python-oracle/`), plus a small parity driver that the archived
//! `bootstrap_parity.py` runs in an isolated subprocess.

use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};

use belphegord::bootstrap::{
    default_template_path, ensure_config_with, init_with, read_env, set_env,
};
use serde_json::json;

fn home_env(home: &Path) -> HashMap<String, String> {
    HashMap::from([("HOME".to_string(), home.display().to_string())])
}

fn mode(path: &Path) -> u32 {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::metadata(path).unwrap().permissions().mode() & 0o777
    }
    #[cfg(not(unix))]
    {
        let _ = path;
        0
    }
}

fn assert_secret_shape(secret: &str) {
    assert_eq!(secret.len(), 48);
    assert!(
        secret
            .chars()
            .all(|ch| ch.is_ascii_hexdigit() && !ch.is_ascii_uppercase())
    );
}

#[test]
fn fresh_install_copies_template_generates_secret_and_is_idempotent() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path();
    let env = home_env(home);

    let first = ensure_config_with(None, None, None, &env).unwrap();
    let second = ensure_config_with(None, None, None, &env).unwrap();

    let config = home.join(".config/belphegor/config.toml");
    let env_file = home.join(".config/belphegor/env");
    let secret = first.env.get("WEBHOOK_SECRET").unwrap().clone();
    assert_secret_shape(&secret);
    assert_eq!(Some(&secret), second.env.get("WEBHOOK_SECRET"));
    assert_eq!(
        first.env.get("BELPHEGOR_PUBLIC_URL").map(String::as_str),
        Some("http://localhost:8787")
    );
    assert_eq!(
        first.env.get("BELPHEGOR_CONFIG_FILE").map(String::as_str),
        Some(config.to_str().unwrap())
    );
    assert_eq!(
        first.env.get("BELPHEGOR_ENV_FILE").map(String::as_str),
        Some(env_file.to_str().unwrap())
    );
    assert!(first.created_config);
    assert!(!first.used_legacy_env);
    assert!(!second.created_config);
    assert_eq!(first.active_path, config);
    assert_eq!(second.active_path, config);

    assert!(config.is_file());
    assert!(!env_file.exists());
    assert_eq!(mode(&config), 0o600);
    assert_eq!(mode(config.parent().unwrap()), 0o700);

    let raw = fs::read_to_string(&config).unwrap();
    assert!(raw.starts_with("# Belphegor configuration (the only file you edit)."));
    assert!(raw.contains("config_version = 1"));
    assert!(raw.contains("[secrets]"));
    assert!(raw.contains(&format!("webhook_secret = \"{secret}\"")));
    assert!(raw.contains("public_url = \"http://localhost:8787\""));
    assert_eq!(
        raw,
        fs::read_to_string(&config).unwrap(),
        "second run is a no-op"
    );
}

#[test]
fn missing_template_renders_minimal_config_and_updates_it() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path().join("home");
    fs::create_dir_all(&home).unwrap();
    let env = home_env(&home);
    let missing_template = dir.path().join("no-such-template.toml");

    let first = ensure_config_with(None, None, Some(&missing_template), &env).unwrap();
    let second = ensure_config_with(None, None, Some(&missing_template), &env).unwrap();

    let secret = first.env.get("WEBHOOK_SECRET").unwrap().clone();
    assert_secret_shape(&secret);
    assert_eq!(Some(&secret), second.env.get("WEBHOOK_SECRET"));
    let config = home.join(".config/belphegor/config.toml");
    let raw = fs::read_to_string(&config).unwrap();
    assert_eq!(
        raw,
        format!(
            "config_version = 1\n\n[secrets]\nwebhook_secret = \"{secret}\"\n\n[runtime]\npublic_url = \"http://localhost:8787\"\n"
        )
    );
    assert_eq!(mode(&config), 0o600);
    assert_eq!(mode(config.parent().unwrap()), 0o700);
}

#[test]
fn existing_secret_values_comments_and_trailing_slash_are_repaired() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path();
    let config = home.join(".config/belphegor/config.toml");
    fs::create_dir_all(config.parent().unwrap()).unwrap();
    let initial = "# keep top\n\
config_version = 1\n\
\n\
[custom]\n\
flag = true\n\
\n\
[runtime]\n\
public_url = \"http://keep.example:9000/\"  # keep me\n\
\n\
[secrets]\n\
webhook_secret = \"do-not-touch\"\n\
opencode_config_content = \"{\\\"token\\\":\\\"existing-token\\\"}\"\n";
    fs::write(&config, initial).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&config, fs::Permissions::from_mode(0o644)).unwrap();
        fs::set_permissions(config.parent().unwrap(), fs::Permissions::from_mode(0o755)).unwrap();
    }

    let env = home_env(home);
    let first = ensure_config_with(None, None, None, &env).unwrap();
    let second = ensure_config_with(None, None, None, &env).unwrap();

    assert_eq!(
        first.env.get("WEBHOOK_SECRET").map(String::as_str),
        Some("do-not-touch")
    );
    assert_eq!(
        second.env.get("WEBHOOK_SECRET").map(String::as_str),
        Some("do-not-touch")
    );
    assert_eq!(
        first.env.get("BELPHEGOR_PUBLIC_URL").map(String::as_str),
        Some("http://keep.example:9000")
    );
    assert_eq!(
        first.env.get("OPENCODE_CONFIG_CONTENT").map(String::as_str),
        Some("{\"token\":\"existing-token\"}")
    );
    let raw = fs::read_to_string(&config).unwrap();
    assert!(raw.contains("# keep top\n"));
    assert!(raw.contains("[custom]\nflag = true\n"));
    assert!(
        raw.contains("public_url = \"http://keep.example:9000\"  # keep me\n"),
        "{raw}"
    );
    assert!(raw.contains("webhook_secret = \"do-not-touch\"\n"));
    assert_eq!(mode(&config), 0o600);
    assert_eq!(mode(config.parent().unwrap()), 0o700);
    assert_eq!(raw, fs::read_to_string(&config).unwrap());
}

#[test]
fn existing_config_without_derived_keys_gets_sections_appended() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path();
    let config = home.join("config.toml");
    fs::write(&config, "# comment\nconfig_version = 1\n[custom]\nx = 1\n").unwrap();
    let env = home_env(home);
    let outcome = ensure_config_with(Some(&config), None, None, &env).unwrap();
    let secret = outcome.env.get("WEBHOOK_SECRET").unwrap().clone();
    assert_secret_shape(&secret);
    let raw = fs::read_to_string(&config).unwrap();
    assert!(raw.starts_with("# comment\nconfig_version = 1\n[custom]\nx = 1\n\n[secrets]\n"));
    assert!(raw.contains(&format!("webhook_secret = \"{secret}\"\n")));
    assert!(raw.ends_with("\n[runtime]\npublic_url = \"http://localhost:8787\"\n"));
}

#[test]
fn env_only_install_keeps_env_and_does_not_create_toml() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path();
    let config = home.join(".config/belphegor/config.toml");
    let env_file = home.join("custom/env");
    fs::create_dir_all(env_file.parent().unwrap()).unwrap();
    fs::write(
        &env_file,
        "# keep\n\
BELPHEGOR_PUBLIC_URL=\"http://env.example:9999/\"\n\
BELPHEGOR_NOTIFY=off\n\
WEBHOOK_SECRET=\n",
    )
    .unwrap();
    let env = HashMap::from([
        ("HOME".to_string(), home.display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            config.display().to_string(),
        ),
        (
            "BELPHEGOR_ENV_FILE".to_string(),
            env_file.display().to_string(),
        ),
    ]);

    let first = ensure_config_with(None, None, None, &env).unwrap();
    let second = ensure_config_with(None, None, None, &env).unwrap();

    assert!(!config.exists());
    assert!(first.used_legacy_env);
    assert!(!first.created_config);
    assert!(!first.env.contains_key("BELPHEGOR_CONFIG_FILE"));
    assert_eq!(
        first.env.get("BELPHEGOR_NOTIFY").map(String::as_str),
        Some("off")
    );
    assert_eq!(
        first.env.get("BELPHEGOR_PUBLIC_URL").map(String::as_str),
        Some("http://env.example:9999")
    );
    let secret = first.env.get("WEBHOOK_SECRET").unwrap().clone();
    assert_secret_shape(&secret);
    assert_eq!(Some(&secret), second.env.get("WEBHOOK_SECRET"));
    assert_eq!(first.active_path, env_file);
    let raw = read_env(&env_file).unwrap();
    assert_eq!(raw.get("BELPHEGOR_NOTIFY").map(String::as_str), Some("off"));
    assert_eq!(
        raw.get("WEBHOOK_SECRET").map(String::as_str),
        Some(secret.as_str())
    );
    let text = fs::read_to_string(&env_file).unwrap();
    assert!(text.contains("# keep\n"));
    assert!(text.contains(&format!("WEBHOOK_SECRET={secret}\n")));
    assert_eq!(mode(&env_file), 0o600);
    assert_eq!(mode(env_file.parent().unwrap()), 0o700);
}

#[test]
fn set_and_read_env_preserve_comments_and_quote_values() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("env");
    fs::write(&path, "# keep me\nA=1\nB=old\nGONE=x\n").unwrap();

    let updates = vec![
        ("B".to_string(), Some("new value".to_string())),
        ("C".to_string(), Some("3".to_string())),
        ("GONE".to_string(), None),
    ];
    set_env(&path, &updates).unwrap();
    let text = fs::read_to_string(&path).unwrap();
    assert_eq!(text, "# keep me\nA=1\nB=\"new value\"\nC=3\n");
    assert_eq!(mode(&path), 0o600);

    let path2 = dir.path().join("env2");
    fs::write(
        &path2,
        "BELPHEGOR_PORT=9999\nBELPHEGOR_PUBLIC_URL=http://example:8888\n",
    )
    .unwrap();
    let env = read_env(&path2).unwrap();
    assert_eq!(env.get("BELPHEGOR_PORT").map(String::as_str), Some("9999"));
    assert_eq!(
        env.get("BELPHEGOR_PUBLIC_URL").map(String::as_str),
        Some("http://example:8888")
    );
}

#[test]
fn path_overrides_resolve_and_init_message_matches_python() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path();
    let env = HashMap::from([
        ("HOME".to_string(), home.display().to_string()),
        (
            "BELPHEGOR_CONFIG_FILE".to_string(),
            "~/custom/config.toml".to_string(),
        ),
        ("BELPHEGOR_ENV_FILE".to_string(), "~/custom/env".to_string()),
    ]);
    let outcome = ensure_config_with(None, None, None, &env).unwrap();
    let config = home.join("custom/config.toml");
    assert_eq!(outcome.config_path, config);
    assert_eq!(outcome.env_path, home.join("custom/env"));
    assert_eq!(
        outcome.init_message(),
        format!(
            "Config ready: {}\nConsole: http://localhost:8787\n",
            config.display()
        )
    );
    assert_eq!(
        outcome.env.get("BELPHEGOR_CONFIG_FILE").map(String::as_str),
        Some(config.to_str().unwrap())
    );
    // Python's read_config_env passes env={} to load_config_env, so the
    // derived env path ignores BELPHEGOR_ENV_FILE and uses the default.
    assert_eq!(
        outcome.env.get("BELPHEGOR_ENV_FILE").map(String::as_str),
        Some(home.join(".config/belphegor/env").to_str().unwrap())
    );
    #[cfg(unix)]
    assert_eq!(mode(&config), 0o600);
    assert_eq!(mode(config.parent().unwrap()), 0o700);
}

#[test]
fn invalid_config_fails_without_rewriting_and_matches_error_shape() {
    let dir = tempfile::tempdir().unwrap();
    let home = dir.path();
    let config = home.join("config.toml");
    fs::write(&config, "not valid toml [\n").unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&config, fs::Permissions::from_mode(0o644)).unwrap();
    }
    let env = home_env(home);
    let err = ensure_config_with(Some(&config), Some(&home.join("env")), None, &env).unwrap_err();
    assert!(
        err.starts_with(&format!("invalid TOML in {}: ", config.display())),
        "{err}"
    );
    assert_eq!(fs::read_to_string(&config).unwrap(), "not valid toml [\n");
    #[cfg(unix)]
    assert_eq!(mode(&config), 0o644, "fails before tightening modes");

    fs::write(&config, "[runtime]\nport = \"abc\"\n").unwrap();
    let err = ensure_config_with(Some(&config), Some(&home.join("env")), None, &env).unwrap_err();
    assert_eq!(err, "invalid value for [runtime] port in config");
    assert_eq!(
        fs::read_to_string(&config).unwrap(),
        "[runtime]\nport = \"abc\"\n"
    );
}

#[test]
fn default_template_path_is_repo_example() {
    let template = default_template_path();
    assert!(template.is_file(), "{}", template.display());
    assert!(template.ends_with("config.example.toml"));
}

/// Parity driver: invoked by the archived `bootstrap_parity.py` with isolated
/// process env. Normal test runs (without `BELPHEGOR_BOOTSTRAP_DRIVER`) no-op.
#[test]
fn bootstrap_parity_driver() {
    let Ok(action) = std::env::var("BELPHEGOR_BOOTSTRAP_DRIVER") else {
        return;
    };
    let template = std::env::var_os("BELPHEGOR_BOOTSTRAP_TEMPLATE").map(PathBuf::from);
    let env: HashMap<String, String> = std::env::vars().collect();

    let result = if action == "init" {
        match init_with(None, None, template.as_deref(), &env) {
            Ok(outcome) => json!({
                "ok": true,
                "outcomes": [outcome_json(&outcome)],
            }),
            Err(err) => json!({"ok": false, "error": err}),
        }
    } else {
        match ensure_config_with(None, None, template.as_deref(), &env).and_then(|first| {
            ensure_config_with(None, None, template.as_deref(), &env).map(|second| (first, second))
        }) {
            Ok((first, second)) => json!({
                "ok": true,
                "outcomes": [outcome_json(&first), outcome_json(&second)],
            }),
            Err(err) => json!({"ok": false, "error": err}),
        }
    };
    println!("__BOOTSTRAP_RESULT__{result}");
}

fn outcome_json(outcome: &belphegord::bootstrap::BootstrapOutcome) -> serde_json::Value {
    json!({
        "env": outcome.env,
        "config_path": outcome.config_path.display().to_string(),
        "env_path": outcome.env_path.display().to_string(),
        "active_path": outcome.active_path.display().to_string(),
        "used_legacy_env": outcome.used_legacy_env,
        "created_config": outcome.created_config,
        "init_message": outcome.init_message(),
    })
}
