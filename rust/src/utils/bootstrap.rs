//! Port of `config_bootstrap.py`: create or repair the private `config.toml`
//! and its generated secrets in a Python-free install.
//!
//! Resolution mirrors Python: `BELPHEGOR_CONFIG_FILE` / `BELPHEGOR_ENV_FILE`
//! overrides, an existing env-only install stays env-only, a fresh install
//! copies `config.example.toml` (or renders `config.render_config({})`) at
//! `0600` in a `0700` directory, and existing configs keep their comments,
//! unknown sections and values while missing `WEBHOOK_SECRET` and
//! `BELPHEGOR_PUBLIC_URL` are derived and written back.

use std::collections::{HashMap, HashSet};
use std::ffi::OsString;
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};

use crate::settings;
use crate::settings_write;

pub const DEFAULT_PUBLIC_URL: &str = "http://localhost:8787";

/// Embedded `config.example.toml` used when the build-tree template is absent
/// (e.g. a binary installed outside the checkout).
const EMBEDDED_TEMPLATE: &str = include_str!("../../../config.example.toml");

/// Result of [`ensure_config`] / [`init`].
#[derive(Debug, Clone)]
pub struct BootstrapOutcome {
    /// Effective flat env map: env-only branch returns the env file view plus
    /// the derived updates; the TOML branch returns `flatten_config` plus the
    /// derived `BELPHEGOR_CONFIG_FILE` / `BELPHEGOR_ENV_FILE` keys.
    pub env: HashMap<String, String>,
    /// Resolved TOML path (whether or not it exists).
    pub config_path: PathBuf,
    /// Resolved legacy env path (whether or not it exists).
    pub env_path: PathBuf,
    /// Path the `init` command prints: config when present, else the env file.
    pub active_path: PathBuf,
    /// True when no config.toml exists and the legacy env file is in use.
    pub used_legacy_env: bool,
    /// True when this call created a fresh `config.toml`.
    pub created_config: bool,
}

impl BootstrapOutcome {
    /// Exact `config_bootstrap.main(["init"])` stdout.
    pub fn init_message(&self) -> String {
        let public = self
            .env
            .get("BELPHEGOR_PUBLIC_URL")
            .map(String::as_str)
            .unwrap_or("");
        format!(
            "Config ready: {}\nConsole: {}\n",
            self.active_path.display(),
            public
        )
    }
}

fn process_env() -> HashMap<String, String> {
    std::env::vars().collect()
}

/// `config_bootstrap.CONFIG_TEMPLATE_PATH`: `config.example.toml` beside the
/// Python repo files (the repository root here).
pub fn default_template_path() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .join("config.example.toml")
}

/// Create or repair the config using the process environment and the default
/// template path.
pub fn ensure_config() -> Result<BootstrapOutcome, String> {
    ensure_config_with(None, None, None, &process_env())
}

/// Injectable form used by tests, parity harness and the CLI.
///
/// `config_path` / `legacy_env_path` default to `config.config_path()` /
/// `config.legacy_env_path()` resolved from `env`; `template_path` defaults to
/// [`default_template_path`]. `env` supplies `HOME` for `~` expansion and path
/// overrides; process environment is otherwise not read.
pub fn ensure_config_with(
    config_path: Option<&Path>,
    legacy_env_path: Option<&Path>,
    template_path: Option<&Path>,
    env: &HashMap<String, String>,
) -> Result<BootstrapOutcome, String> {
    let config_path = match config_path {
        Some(path) => path.to_path_buf(),
        None => settings::config_path(env),
    };
    let legacy_env = match legacy_env_path {
        Some(path) => path.to_path_buf(),
        None => settings::env_path(env),
    };
    let embedded_fallback = template_path.is_none();
    let template = match template_path {
        Some(path) => path.to_path_buf(),
        None => default_template_path(),
    };

    // An existing env-only install keeps using its env file; no TOML is created.
    if !config_path.is_file() && legacy_env.is_file() {
        let env_values = read_env(&legacy_env)?;
        let updates = derive_updates(&env_values)?;
        set_env(&legacy_env, &updates)?;
        let env_values = apply_updates(read_env(&legacy_env)?, &updates);
        tracing::info!(path = %legacy_env.display(), "using env config");
        return Ok(BootstrapOutcome {
            env: env_values,
            config_path: config_path.clone(),
            env_path: legacy_env.clone(),
            active_path: legacy_env,
            used_legacy_env: true,
            created_config: false,
        });
    }

    let mut created_config = false;
    if !config_path.is_file() {
        if let Some(parent) = config_path.parent() {
            let parent = if parent.as_os_str().is_empty() {
                Path::new(".")
            } else {
                parent
            };
            fs::create_dir_all(parent).map_err(|err| err.to_string())?;
            // Best effort like Python's try/except OSError.
            let _ = set_mode(parent, 0o700);
        }
        let text = template_contents(&template, embedded_fallback)?;
        write_private(&config_path, &text)?;
        tracing::info!(path = %config_path.display(), "created config");
        created_config = true;
    }

    let env_values = read_config_env(&config_path, env)?;
    let updates = derive_updates(&env_values)?;
    config_set_values(&config_path, &legacy_env, &updates)?;
    let env_values = apply_updates(read_config_env(&config_path, env)?, &updates);
    secure_existing(&config_path);

    Ok(BootstrapOutcome {
        env: env_values,
        config_path: config_path.clone(),
        env_path: legacy_env,
        active_path: config_path,
        used_legacy_env: false,
        created_config,
    })
}

fn template_contents(template: &Path, allow_embedded: bool) -> Result<String, String> {
    if template.is_file() {
        fs::read_to_string(template).map_err(|err| err.to_string())
    } else if allow_embedded {
        Ok(EMBEDDED_TEMPLATE.to_string())
    } else {
        Ok(settings_write::render_empty_config())
    }
}

/// `config_bootstrap.main(["init"])`: ensure the config and print the two
/// `Config ready:` / `Console:` lines.
pub fn init() -> Result<BootstrapOutcome, String> {
    let outcome = ensure_config()?;
    print!("{}", outcome.init_message());
    Ok(outcome)
}

/// Injectable [`init`] for the CLI and parity tests.
pub fn init_with(
    config_path: Option<&Path>,
    legacy_env_path: Option<&Path>,
    template_path: Option<&Path>,
    env: &HashMap<String, String>,
) -> Result<BootstrapOutcome, String> {
    let outcome = ensure_config_with(config_path, legacy_env_path, template_path, env)?;
    print!("{}", outcome.init_message());
    Ok(outcome)
}

// ---------------------------------------------------------------------------
// Env files (`config_bootstrap.py:59-179`)
// ---------------------------------------------------------------------------

/// Parse a `KEY=VALUE` env file into a flat map. Missing files yield `{}`.
///
/// Deliberately uses the bootstrap's own unquote (outer quotes only) rather
/// than `config.load_env_file`.
pub fn read_env(path: &Path) -> Result<HashMap<String, String>, String> {
    let mut out = HashMap::new();
    if !path.is_file() {
        return Ok(out);
    }
    let bytes = fs::read(path).map_err(|err| err.to_string())?;
    let decoded = String::from_utf8_lossy(&bytes);
    let text = settings_write::normalize_newlines(&decoded);
    for raw_line in settings_write::splitlines_keepends(&text) {
        let line = settings_write::strip_line_ending(&raw_line);
        if let Some((key, raw)) = settings_write::parse_env_line(line) {
            out.insert(key, unquote(&raw));
        }
    }
    Ok(out)
}

/// Set `KEY=value` lines in place, preserving everything else. `None` removes
/// the key. The file is rewritten atomically at `0600`.
pub fn set_env(path: &Path, updates: &[(String, Option<String>)]) -> Result<(), String> {
    let lines: Vec<String> = if path.is_file() {
        let bytes = fs::read(path).map_err(|err| err.to_string())?;
        let decoded = String::from_utf8_lossy(&bytes);
        let text = settings_write::normalize_newlines(&decoded);
        settings_write::splitlines_keepends(&text)
            .iter()
            .map(|line| settings_write::strip_line_ending(line).to_string())
            .collect()
    } else {
        Vec::new()
    };

    let mut seen: HashSet<String> = HashSet::new();
    let mut out: Vec<String> = Vec::new();
    for line in lines {
        if let Some((key, _)) = settings_write::parse_env_line(&line)
            && let Some((_, value)) = updates.iter().find(|(name, _)| *name == key)
        {
            seen.insert(key.clone());
            if let Some(value) = value {
                out.push(format!("{key}={}", quote_env_value(value)));
            }
            continue;
        }
        out.push(line);
    }
    for (key, value) in updates {
        if let Some(value) = value
            && !seen.contains(key)
        {
            out.push(format!("{key}={}", quote_env_value(value)));
        }
    }
    write_private(path, &format!("{}\n", out.join("\n")))
}

fn unquote(raw: &str) -> String {
    let text = crate::repository::db::py_strip(raw);
    let chars: Vec<char> = text.chars().collect();
    if chars.len() >= 2 {
        let first = chars[0];
        let last = chars[chars.len() - 1];
        if first == last && (first == '"' || first == '\'') {
            return chars[1..chars.len() - 1].iter().collect();
        }
    }
    text.to_string()
}

fn quote_env_value(value: &str) -> String {
    if !value.is_empty()
        && value
            .chars()
            .any(|ch| matches!(ch, ' ' | '#' | '"' | '\'' | '$' | '`' | '\\'))
    {
        let escaped = value.replace('\\', "\\\\").replace('"', "\\\"");
        format!("\"{escaped}\"")
    } else {
        value.to_string()
    }
}

fn write_private(path: &Path, text: &str) -> Result<(), String> {
    let parent = match path.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => parent,
        _ => Path::new("."),
    };
    fs::create_dir_all(parent).map_err(|err| err.to_string())?;
    let _ = set_mode(parent, 0o700);

    let mut tmp_name = path
        .file_name()
        .map(OsString::from)
        .unwrap_or_else(|| OsString::from("config.toml"));
    tmp_name.push(".tmp");
    let tmp = path.with_file_name(tmp_name);

    let mut options = OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(&tmp).map_err(|err| err.to_string())?;
    file.write_all(text.as_bytes())
        .map_err(|err| err.to_string())?;
    drop(file);
    fs::rename(&tmp, path).map_err(|err| err.to_string())?;
    set_mode(path, 0o600).map_err(|err| err.to_string())
}

fn secure_existing(path: &Path) {
    if let Some(parent) = path.parent() {
        let parent = if parent.as_os_str().is_empty() {
            Path::new(".")
        } else {
            parent
        };
        let _ = set_mode(parent, 0o700);
    }
    if path.is_file() {
        let _ = set_mode(path, 0o600);
    }
}

fn set_mode(path: &Path, mode: u32) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(mode))
    }
    #[cfg(not(unix))]
    {
        let _ = (path, mode);
        Ok(())
    }
}

// ---------------------------------------------------------------------------
// Derivation (`config_bootstrap.py:187-212`)
// ---------------------------------------------------------------------------

fn derive_updates(env: &HashMap<String, String>) -> Result<Vec<(String, Option<String>)>, String> {
    let mut updates: Vec<(String, Option<String>)> = Vec::new();
    if env
        .get("WEBHOOK_SECRET")
        .is_none_or(|value| value.is_empty())
    {
        updates.push(("WEBHOOK_SECRET".to_string(), Some(token_hex(24)?)));
    }
    let public = match env.get("BELPHEGOR_PUBLIC_URL") {
        Some(value) if !value.is_empty() => value.clone(),
        _ => DEFAULT_PUBLIC_URL.to_string(),
    };
    updates.push((
        "BELPHEGOR_PUBLIC_URL".to_string(),
        Some(public.trim_end_matches('/').to_string()),
    ));
    Ok(updates)
}

fn token_hex(byte_count: usize) -> Result<String, String> {
    let mut bytes = vec![0u8; byte_count];
    fs::File::open("/dev/urandom")
        .and_then(|mut file| file.read_exact(&mut bytes))
        .map_err(|err| format!("could not generate WEBHOOK_SECRET: {err}"))?;
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(byte_count * 2);
    for byte in bytes {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0x0f) as usize] as char);
    }
    Ok(out)
}

fn apply_updates(
    mut env: HashMap<String, String>,
    updates: &[(String, Option<String>)],
) -> HashMap<String, String> {
    for (key, value) in updates {
        match value {
            Some(value) => {
                env.insert(key.clone(), value.clone());
            }
            None => {
                env.remove(key);
            }
        }
    }
    env
}

fn config_set_values(
    config_path: &Path,
    env_file: &Path,
    updates: &[(String, Option<String>)],
) -> Result<(), String> {
    let mut persistable: Vec<(String, String)> = Vec::new();
    for (env_key, value) in updates {
        let Some(value) = value else {
            continue;
        };
        let Some(setting) = settings::setting_by_key(env_key) else {
            continue;
        };
        if setting.section.is_none() || setting.toml_key.is_none() {
            continue;
        }
        persistable.push((env_key.clone(), value.clone()));
    }
    if persistable.is_empty() {
        return Ok(());
    }
    settings_write::update_config_with_secret(config_path, env_file, &persistable)
}

// ---------------------------------------------------------------------------
// config.toml flattening (`config.py:137-246`)
// ---------------------------------------------------------------------------

/// `config_bootstrap.read_config_env(path)`: flat view of just the TOML file,
/// with derived path keys, ignoring ambient env values.
fn read_config_env(
    path: &Path,
    env: &HashMap<String, String>,
) -> Result<HashMap<String, String>, String> {
    let env_file = settings::expand_home("~/.config/belphegor/env", env);
    let mut result = HashMap::new();
    if path.is_file() {
        let table = load_config_file(path)?;
        result.extend(flatten_config(&table)?);
    } else {
        for (key, value) in settings_write::load_env_file(&env_file) {
            result.insert(key, value);
        }
    }
    result.insert(
        "BELPHEGOR_CONFIG_FILE".to_string(),
        path.to_string_lossy().into_owned(),
    );
    result.insert(
        "BELPHEGOR_ENV_FILE".to_string(),
        env_file.to_string_lossy().into_owned(),
    );
    Ok(result)
}

fn load_config_file(path: &Path) -> Result<toml::Table, String> {
    if !path.is_file() {
        return Ok(toml::Table::new());
    }
    let bytes =
        fs::read(path).map_err(|err| format!("could not read {}: {}", path.display(), err))?;
    let text = std::str::from_utf8(&bytes)
        .map_err(|err| format!("invalid TOML in {}: {}", path.display(), err))?;
    toml::from_str::<toml::Table>(text)
        .map_err(|err| format!("invalid TOML in {}: {}", path.display(), err))
}

fn flatten_config(data: &toml::Table) -> Result<HashMap<String, String>, String> {
    let mut flat = HashMap::new();
    for (section, value) in data {
        if section == "config_version" {
            continue;
        }
        let Some(table) = value.as_table() else {
            continue;
        };
        if section == "extra" {
            for (key, value) in table {
                flat.insert(key.clone(), settings::py_str(value));
            }
            continue;
        }
        for (key, value) in table {
            let Some(setting) = settings::setting_by_toml(section, key) else {
                continue;
            };
            let Some(decoded) = settings::decode_setting_value(setting, value) else {
                return Err(format!("invalid value for [{section}] {key} in config"));
            };
            flat.insert(setting.key.to_string(), decoded);
        }
    }
    Ok(flat)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_default_template_uses_embedded_example() {
        let missing = Path::new("/nonexistent/belphegor/config.example.toml");
        let text = template_contents(missing, true).unwrap();
        assert_eq!(text, EMBEDDED_TEMPLATE);
        assert!(text.starts_with("# Belphegor configuration (the only file you edit)."));
        assert!(text.contains("[secrets]"));

        // Explicit template paths keep the parity empty-config fallback.
        let explicit = template_contents(missing, false).unwrap();
        assert_eq!(explicit, settings_write::render_empty_config());
    }
}
