//! Editable prompt registry and override store, mirroring `prompts.py`.
//!
//! Unit metadata and default text are frozen in `rust/assets/prompts.json`.
//! The store is the same JSON contract as Python:
//! `{"version": 1, "overrides": {...}, "cards": {...}}`, written atomically
//! with mode `0600` and byte-identical `json.dumps(..., ensure_ascii=False,
//! indent=2, sort_keys=True) + "\n"` formatting.

use std::collections::BTreeSet;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{LazyLock, Mutex};

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

const UNITS_JSON: &str = include_str!("../../assets/prompts.json");
const MAX_UNIT_BYTES: usize = 64 * 1024;
const MAX_STORE_BYTES: usize = 512 * 1024;

#[derive(Debug, Clone, Deserialize)]
struct UnitDef {
    id: String,
    group: String,
    title: String,
    description: String,
    placeholders: Vec<String>,
    default_text: String,
    #[serde(default)]
    structural: bool,
}

static UNITS: LazyLock<Vec<UnitDef>> =
    LazyLock::new(|| serde_json::from_str(UNITS_JSON).expect("embedded prompts.json is valid"));

static PROMPT_STORE_LOCK: Mutex<()> = Mutex::new(());
static TEMP_SEQ: AtomicU64 = AtomicU64::new(0);

/// One API-friendly unit payload, in Python's key order (`prompts.py:641-660`).
#[derive(Debug, Clone, Serialize)]
pub struct UnitPayload {
    pub id: String,
    pub group: String,
    pub title: String,
    pub description: String,
    pub placeholders: Vec<String>,
    pub default_text: String,
    pub text: String,
    pub is_overridden: bool,
    pub structural: bool,
}

/// `GET /api/prompts` body (`server.py:559-566`), in Python's key order.
#[derive(Debug, Clone, Serialize)]
pub struct PromptList {
    pub path: String,
    pub units: Vec<UnitPayload>,
    pub cards: Map<String, Value>,
}

/// `str(prompts.store_path(...))` for the resolved path from `Config`.
pub fn store_path_string(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

#[derive(Default)]
struct PromptStore {
    cards: Map<String, Value>,
    overrides: Map<String, Value>,
}

impl PromptStore {
    fn empty() -> Self {
        Self::default()
    }
}

/// `prompts._read_store` (`prompts.py:543-571`): missing, unreadable, corrupt
/// or non-object stores read as the empty default; non-string values are
/// dropped and JSON object key order is preserved.
fn read_store(path: &Path) -> PromptStore {
    let bytes = match fs::read(path) {
        Ok(bytes) => bytes,
        Err(err) => {
            if err.kind() != io::ErrorKind::NotFound {
                tracing::warn!(path = %path.display(), %err, "could not read prompt overrides");
            }
            return PromptStore::empty();
        }
    };
    let text = match String::from_utf8(bytes) {
        Ok(text) => text,
        Err(err) => {
            tracing::warn!(path = %path.display(), %err, "ignoring corrupt prompt overrides");
            return PromptStore::empty();
        }
    };
    let source = if text.is_empty() { "{}" } else { text.as_str() };
    let value: Value = match serde_json::from_str(source) {
        Ok(value) => value,
        Err(err) => {
            tracing::warn!(path = %path.display(), %err, "ignoring corrupt prompt overrides");
            return PromptStore::empty();
        }
    };
    let Some(object) = value.as_object() else {
        tracing::warn!(path = %path.display(), "ignoring prompt overrides: expected a JSON object");
        return PromptStore::empty();
    };
    let map_of_strings = |key: &str| -> Map<String, Value> {
        let mut out = Map::new();
        if let Some(map) = object.get(key).and_then(Value::as_object) {
            for (k, v) in map {
                if let Some(text) = v.as_str() {
                    out.insert(k.clone(), Value::String(text.to_string()));
                }
            }
        }
        out
    };
    PromptStore {
        cards: map_of_strings("cards"),
        overrides: map_of_strings("overrides"),
    }
}

fn json_string(value: &str) -> String {
    serde_json::to_string(value).expect("strings always serialize")
}

/// `json.dumps(store, ensure_ascii=False, indent=2, sort_keys=True) + "\n"`.
fn serialize_prompt_store(store: &PromptStore) -> String {
    fn push_map(out: &mut String, key: &str, map: &Map<String, Value>, comma: bool) {
        out.push_str("  \"");
        out.push_str(key);
        out.push_str("\": ");
        if map.is_empty() {
            out.push_str("{}");
        } else {
            out.push_str("{\n");
            let mut entries: Vec<(&str, &str)> = map
                .iter()
                .filter_map(|(k, v)| v.as_str().map(|text| (k.as_str(), text)))
                .collect();
            entries.sort_by(|a, b| a.0.cmp(b.0));
            let len = entries.len();
            for (index, (k, v)) in entries.into_iter().enumerate() {
                out.push_str("    ");
                out.push_str(&json_string(k));
                out.push_str(": ");
                out.push_str(&json_string(v));
                if index + 1 < len {
                    out.push(',');
                }
                out.push('\n');
            }
            out.push_str("  }");
        }
        if comma {
            out.push(',');
        }
        out.push('\n');
    }

    let mut out = String::from("{\n");
    push_map(&mut out, "cards", &store.cards, true);
    push_map(&mut out, "overrides", &store.overrides, true);
    out.push_str("  \"version\": 1\n}\n");
    out
}

/// `prompts._write_store` (`prompts.py:574-613`): size cap before any disk
/// touch, atomic temp file `0600`, fsync, rename, then best-effort parent
/// fsync and temp cleanup on every failure path.
fn write_store(path: &Path, store: &PromptStore) -> Result<(), String> {
    let payload = serialize_prompt_store(store);
    let size = payload.len();
    if size > MAX_STORE_BYTES {
        return Err(format!(
            "prompt store would be {size} bytes (limit {MAX_STORE_BYTES})"
        ));
    }
    write_prompt_store(path, payload.as_bytes()).map_err(|err| err.to_string())
}

fn write_prompt_store(path: &Path, bytes: &[u8]) -> io::Result<()> {
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent)?;
    }
    let name = path
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "invalid prompt store path"))?;
    let pid = std::process::id();
    let mut temp = PathBuf::new();
    let mut opened = None;
    for _ in 0..100 {
        let seq = TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let candidate = path.with_file_name(format!(".{name}.{pid}.{seq}.tmp"));
        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        match options.open(&candidate) {
            Ok(file) => {
                temp = candidate;
                opened = Some(file);
                break;
            }
            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err),
        }
    }
    let Some(mut file) = opened else {
        return Err(io::Error::other(
            "could not create a prompt store temp file",
        ));
    };
    let written = (|| -> io::Result<()> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            file.set_permissions(fs::Permissions::from_mode(0o600))?;
        }
        file.write_all(bytes)?;
        file.flush()?;
        file.sync_all()?;
        Ok(())
    })();
    drop(file);
    if let Err(err) = written.and_then(|()| fs::rename(&temp, path)) {
        let _ = fs::remove_file(&temp);
        return Err(err);
    }
    if let Some(parent) = path.parent() {
        let dir = if parent.as_os_str().is_empty() {
            Path::new(".")
        } else {
            parent
        };
        if let Ok(handle) = fs::File::open(dir) {
            let _ = handle.sync_all();
        }
    }
    Ok(())
}

/// Python `str.strip()` whitespace using the shared helper.
fn strip(text: &str) -> &str {
    crate::repository::db::py_strip(text)
}

/// Python `repr(str)` for `KeyError`'s textual form (common cases exact).
fn py_repr(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::new();
    out.push(quote);
    for ch in text.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || (c as u32) == 0x7f => {
                out.push_str(&format!("\\x{:02x}", c as u32));
            }
            c if c.is_control() => {
                let code = c as u32;
                if code <= 0xff {
                    out.push_str(&format!("\\x{code:02x}"));
                } else {
                    out.push_str(&format!("\\u{code:04x}"));
                }
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn unknown_unit_error(unit_id: &str) -> String {
    py_repr(unit_id)
}

fn unit_def(unit_id: &str) -> Result<&'static UnitDef, String> {
    UNITS
        .iter()
        .find(|unit| unit.id == unit_id)
        .ok_or_else(|| unknown_unit_error(unit_id))
}

/// Every `{{...}}` token body, matching `\{\{([^{}]*)\}\}` left-to-right.
fn any_placeholder_tokens(text: &str) -> Vec<String> {
    let mut tokens = Vec::new();
    let mut pos = 0;
    while pos <= text.len() {
        let Some(rel) = text[pos..].find("{{") else {
            break;
        };
        let start = pos + rel;
        let after_open = start + 2;
        let mut matched = None;
        for (offset, ch) in text[after_open..].char_indices() {
            if ch == '{' || ch == '}' {
                let abs = after_open + offset;
                if ch == '}' && text[abs..].starts_with("}}") {
                    matched = Some((abs, &text[after_open..abs]));
                }
                break;
            }
        }
        if let Some((close_start, token)) = matched {
            tokens.push(strip(token).to_string());
            pos = close_start + 2;
        } else {
            pos = start + 1;
        }
    }
    tokens
}

/// `prompts._check_placeholders` (`prompts.py:663-671`).
fn check_placeholders(unit: &UnitDef, text: &str) -> Result<(), String> {
    let allowed: BTreeSet<&str> = unit.placeholders.iter().map(String::as_str).collect();
    let unknown: BTreeSet<String> = any_placeholder_tokens(text)
        .into_iter()
        .filter(|token| !allowed.contains(token.as_str()))
        .collect();
    if unknown.is_empty() {
        return Ok(());
    }
    let names = unknown
        .iter()
        .map(|token| format!("{{{{{token}}}}}"))
        .collect::<Vec<_>>()
        .join(", ");
    Err(format!("unknown placeholder(s) for {}: {names}", unit.id))
}

fn build_payload(unit: &UnitDef, store: &PromptStore) -> UnitPayload {
    match store.overrides.get(&unit.id).and_then(Value::as_str) {
        Some(override_text) => UnitPayload {
            id: unit.id.clone(),
            group: unit.group.clone(),
            title: unit.title.clone(),
            description: unit.description.clone(),
            placeholders: unit.placeholders.clone(),
            default_text: unit.default_text.clone(),
            text: override_text.to_string(),
            is_overridden: true,
            structural: unit.structural,
        },
        None => UnitPayload {
            id: unit.id.clone(),
            group: unit.group.clone(),
            title: unit.title.clone(),
            description: unit.description.clone(),
            placeholders: unit.placeholders.clone(),
            default_text: unit.default_text.clone(),
            text: unit.default_text.clone(),
            is_overridden: false,
            structural: unit.structural,
        },
    }
}

/// `prompts.list_units` (`prompts.py:641-660`).
pub fn list_units(path: &Path) -> Vec<UnitPayload> {
    let store = read_store(path);
    UNITS
        .iter()
        .map(|unit| build_payload(unit, &store))
        .collect()
}

/// `prompts.list_cards` (`prompts.py:732-734`), preserving stored key order.
pub fn list_cards(path: &Path) -> Map<String, Value> {
    read_store(path).cards
}

/// Return one card's stored extra instructions (`""` when unset).
pub fn get_card_extra(path: &Path, card_id: &str) -> String {
    read_store(path)
        .cards
        .get(card_id)
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string()
}

/// Render one unit with a single substitution pass; missing values become `""`.
pub fn render_unit(path: &Path, unit_id: &str, values: &[(&str, &str)]) -> Result<String, String> {
    let unit = unit_def(unit_id)?;
    let store = read_store(path);
    let template = store
        .overrides
        .get(unit_id)
        .and_then(Value::as_str)
        .unwrap_or(&unit.default_text);
    Ok(render_text(template, values))
}

/// Single-pass equivalent of `PLACEHOLDER_RE.sub(...)`.
fn render_text(text: &str, values: &[(&str, &str)]) -> String {
    let mut out = String::with_capacity(text.len());
    let mut index = 0;
    while index < text.len() {
        if text[index..].starts_with("{{")
            && let Some((end, name)) = match_placeholder(text, index)
        {
            let value = values
                .iter()
                .rev()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| *value)
                .unwrap_or("");
            out.push_str(value);
            index = end;
            continue;
        }
        let ch = text[index..]
            .chars()
            .next()
            .expect("index is on a char boundary");
        out.push(ch);
        index += ch.len_utf8();
    }
    out
}

/// Match `\{\{\s*([a-z][a-z0-9_]*)\s*\}\}` at `start`.
fn match_placeholder(text: &str, start: usize) -> Option<(usize, &str)> {
    let mut pos = skip_whitespace(text, start + 2);
    let name_start = pos;
    let first = text.get(pos..)?.chars().next()?;
    if !first.is_ascii_lowercase() {
        return None;
    }
    pos += 1;
    while let Some(ch) = text.get(pos..)?.chars().next() {
        if ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '_' {
            pos += 1;
        } else {
            break;
        }
    }
    let name_end = pos;
    pos = skip_whitespace(text, pos);
    if text.get(pos..)?.starts_with("}}") {
        Some((pos + 2, &text[name_start..name_end]))
    } else {
        None
    }
}

fn skip_whitespace(text: &str, mut pos: usize) -> usize {
    while let Some(ch) = text.get(pos..).and_then(|rest| rest.chars().next()) {
        if !ch.is_whitespace() {
            break;
        }
        pos += ch.len_utf8();
    }
    pos
}

/// `GET /api/prompts` payload (`server.py:559-566`).
pub fn list_prompts(path: &Path) -> PromptList {
    let store = read_store(path);
    PromptList {
        path: store_path_string(path),
        units: UNITS
            .iter()
            .map(|unit| build_payload(unit, &store))
            .collect(),
        cards: store.cards,
    }
}

/// `prompts.get_unit_payload` (`prompts.py:737-742`).
pub fn get_unit_payload(path: &Path, unit_id: &str) -> Result<UnitPayload, String> {
    let unit = unit_def(unit_id)?;
    let store = read_store(path);
    Ok(build_payload(unit, &store))
}

/// `prompts.save_override` (`prompts.py:674-687`).
pub fn save_override(path: &Path, unit_id: &str, text: &str) -> Result<UnitPayload, String> {
    let unit = unit_def(unit_id)?;
    let len = text.len();
    if len > MAX_UNIT_BYTES {
        return Err(format!("text is {len} bytes (limit {MAX_UNIT_BYTES})"));
    }
    check_placeholders(unit, text)?;
    {
        let _guard = PROMPT_STORE_LOCK
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let mut store = read_store(path);
        store
            .overrides
            .insert(unit.id.clone(), Value::String(text.to_string()));
        write_store(path, &store)?;
    }
    get_unit_payload(path, unit_id)
}

/// `prompts.reset_override` (`prompts.py:690-696`).
pub fn reset_override(path: &Path, unit_id: &str) -> Result<(), String> {
    let unit = unit_def(unit_id)?;
    let _guard = PROMPT_STORE_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let mut store = read_store(path);
    if store.overrides.remove(&unit.id).is_some() {
        write_store(path, &store)?;
    }
    Ok(())
}

/// `prompts.reset_all` (`prompts.py:699-705`).
pub fn reset_all(path: &Path) -> Result<(), String> {
    let _guard = PROMPT_STORE_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let mut store = read_store(path);
    if !store.overrides.is_empty() {
        store.overrides = Map::new();
        write_store(path, &store)?;
    }
    Ok(())
}

/// `prompts.set_card_extra` (`prompts.py:713-729`): blank text deletes, and the
/// store is rewritten unconditionally (creating it when absent).
pub fn set_card_extra(path: &Path, card_id: &str, text: &str) -> Result<(), String> {
    let card_id = strip(card_id);
    if card_id.is_empty() {
        return Err("card_id is required".to_string());
    }
    let len = text.len();
    if len > MAX_UNIT_BYTES {
        return Err(format!("text is {len} bytes (limit {MAX_UNIT_BYTES})"));
    }
    let _guard = PROMPT_STORE_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let mut store = read_store(path);
    if !strip(text).is_empty() {
        store
            .cards
            .insert(card_id.to_string(), Value::String(text.to_string()));
    } else {
        store.cards.remove(card_id);
    }
    write_store(path, &store)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn no_temp_files(dir: &Path) {
        for entry in fs::read_dir(dir).unwrap() {
            let name = entry.unwrap().file_name().to_string_lossy().into_owned();
            assert!(!name.ends_with(".tmp"), "leftover temp file: {name}");
        }
    }

    #[test]
    fn embeds_all_units_in_stable_order() {
        let ids: Vec<&str> = UNITS.iter().map(|unit| unit.id.as_str()).collect();
        assert_eq!(ids.len(), 25);
        assert_eq!(ids[0], "system.identity");
        assert_eq!(ids[23], "auditor.prompt");
        assert_eq!(ids[24], "intake.body");
        assert!(
            UNITS
                .iter()
                .any(|unit| unit.id == "system.status" && unit.structural)
        );
    }

    #[test]
    fn placeholder_scanner_matches_python_regex() {
        assert_eq!(
            any_placeholder_tokens("{{ a }} {{b}}"),
            vec!["a".to_string(), "b".to_string()]
        );
        assert_eq!(any_placeholder_tokens("{{{x}}}"), vec!["x".to_string()]);
        assert_eq!(any_placeholder_tokens("{{a} }}"), Vec::<String>::new());
        assert_eq!(any_placeholder_tokens("{{}}"), vec![String::new()]);
        assert_eq!(any_placeholder_tokens("no braces"), Vec::<String>::new());
    }

    #[test]
    fn save_serialize_reset_and_card_extras_match_python_contract() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("nested/prompt-overrides.json");

        let unit = save_override(&path, "task.header", "# {{title}} é\n").unwrap();
        assert!(unit.is_overridden);
        assert_eq!(unit.text, "# {{title}} é\n");
        assert_eq!(
            fs::read_to_string(&path).unwrap(),
            "{\n  \"cards\": {},\n  \"overrides\": {\n    \"task.header\": \"# {{title}} é\\n\"\n  },\n  \"version\": 1\n}\n"
        );
        assert_eq!(
            fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        no_temp_files(path.parent().unwrap());

        set_card_extra(&path, " c1 ", "card é").unwrap();
        set_card_extra(&path, "c2", "second").unwrap();
        let cards = list_cards(&path);
        let keys: Vec<&str> = cards.keys().map(String::as_str).collect();
        assert_eq!(keys, ["c1", "c2"]);

        reset_override(&path, "task.header").unwrap();
        assert_eq!(
            fs::read_to_string(&path).unwrap(),
            "{\n  \"cards\": {\n    \"c1\": \"card é\",\n    \"c2\": \"second\"\n  },\n  \"overrides\": {},\n  \"version\": 1\n}\n"
        );

        save_override(&path, "task.header", "x").unwrap();
        reset_all(&path).unwrap();
        assert!(list_cards(&path).contains_key("c1"));
        assert!(!list_units(&path).iter().any(|u| u.is_overridden));

        set_card_extra(&path, "c1", "   ").unwrap();
        assert!(!list_cards(&path).contains_key("c1"));
        assert!(list_cards(&path).contains_key("c2"));
        no_temp_files(path.parent().unwrap());
    }

    #[test]
    fn validation_errors_match_python_wording() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("prompt-overrides.json");
        assert_eq!(save_override(&path, "nope", "x").unwrap_err(), "'nope'");
        assert_eq!(reset_override(&path, "nope").unwrap_err(), "'nope'");
        assert_eq!(
            save_override(&path, "task.header", "{{z}} {{a}}").unwrap_err(),
            "unknown placeholder(s) for task.header: {{a}}, {{z}}"
        );
        let big = "x".repeat(MAX_UNIT_BYTES + 1);
        assert_eq!(
            save_override(&path, "task.header", &big).unwrap_err(),
            format!(
                "text is {} bytes (limit {MAX_UNIT_BYTES})",
                MAX_UNIT_BYTES + 1
            )
        );
        assert_eq!(
            set_card_extra(&path, "c1", &big).unwrap_err(),
            format!(
                "text is {} bytes (limit {MAX_UNIT_BYTES})",
                MAX_UNIT_BYTES + 1
            )
        );
        assert_eq!(
            set_card_extra(&path, "  ", "x").unwrap_err(),
            "card_id is required"
        );
    }

    #[test]
    fn corrupt_store_falls_back_and_blank_card_creates_file() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("prompt-overrides.json");
        for raw in [
            "not json",
            "[1, 2]",
            r#"{"overrides": {"task.header": "ok", "a": 1}, "cards": {"c": 2, "d": "yes"}}"#,
        ] {
            fs::write(&path, raw).unwrap();
            let prompts = list_prompts(&path);
            if raw.contains("\"task.header\"") {
                let header = prompts
                    .units
                    .iter()
                    .find(|u| u.id == "task.header")
                    .unwrap();
                assert!(header.is_overridden);
                assert_eq!(header.text, "ok");
                assert_eq!(prompts.cards.get("d").and_then(Value::as_str), Some("yes"));
                assert!(!prompts.cards.contains_key("c"));
            } else {
                assert!(prompts.units.iter().all(|u| !u.is_overridden));
                assert!(prompts.cards.is_empty());
            }
        }
        let missing = dir.path().join("new/prompt-overrides.json");
        set_card_extra(&missing, "c1", "").unwrap();
        assert_eq!(
            fs::read_to_string(&missing).unwrap(),
            "{\n  \"cards\": {},\n  \"overrides\": {},\n  \"version\": 1\n}\n"
        );
    }

    #[test]
    fn render_is_single_pass_with_whitespace_and_preserved_unknown_tokens() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("prompt-overrides.json");
        fs::write(
            &path,
            r#"{"overrides": {"task.header": "{{ title }}/{{title}}/{{  title  }}/{{missing}}/{{Task_ID}}/{{1st}}/{{ title }"}}"#,
        )
        .unwrap();
        let rendered = render_unit(&path, "task.header", &[("title", "X")]).unwrap();
        assert_eq!(rendered, "X/X/X//{{Task_ID}}/{{1st}}/{{ title }");

        let rendered = render_unit(
            &path,
            "task.header",
            &[("title", "{{title}}"), ("unused", "y")],
        )
        .unwrap();
        assert_eq!(
            rendered,
            "{{title}}/{{title}}/{{title}}//{{Task_ID}}/{{1st}}/{{ title }"
        );

        // Default template and Unicode whitespace inside braces.
        fs::write(
            &path,
            "{\"overrides\": {\"task.header\": \"{{\\u00a0title\\t}}\"}}",
        )
        .unwrap();
        assert_eq!(
            render_unit(&path, "task.header", &[("title", "Z")]).unwrap(),
            "Z"
        );
        let status_default = UNITS
            .iter()
            .find(|u| u.id == "system.status")
            .unwrap()
            .default_text
            .as_str();
        assert_eq!(
            render_unit(&path, "system.status", &[]).unwrap(),
            status_default
        );
        assert_eq!(
            render_unit(&path, "no.such.unit", &[]),
            Err("'no.such.unit'".to_string())
        );
        fs::write(&path, r#"{"cards": {"c1": "extra"}}"#).unwrap();
        assert_eq!(get_card_extra(&path, "c1"), "extra");
        assert_eq!(get_card_extra(&path, "missing"), "");
    }
}
