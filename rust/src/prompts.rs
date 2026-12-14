//! Editable prompt registry and single-pass rendering for `GET /api/prompts`,
//! mirroring `prompts.py`.

use std::collections::HashMap;
use std::fs;
use std::io;
use std::path::Path;
use std::sync::OnceLock;

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

static UNITS: OnceLock<Vec<UnitDef>> = OnceLock::new();

#[derive(Debug, Clone, Deserialize)]
struct UnitDef {
    id: String,
    group: String,
    title: String,
    description: String,
    placeholders: Vec<String>,
    default: String,
    structural: bool,
}

/// One row of `prompts.list_units`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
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

fn units() -> &'static [UnitDef] {
    UNITS
        .get_or_init(|| {
            serde_json::from_str(include_str!("../assets/prompts.json"))
                .expect("embedded prompts asset is valid")
        })
        .as_slice()
}

#[derive(Default)]
struct PromptStore {
    overrides: HashMap<String, String>,
    cards: Map<String, Value>,
}

/// `prompts._read_store` (`prompts.py:543-571`): missing, unreadable or corrupt
/// stores fall back to empty overrides/cards without creating the file.
fn read_store(path: &Path) -> PromptStore {
    let bytes = match fs::read(path) {
        Ok(bytes) => bytes,
        Err(err) => {
            if err.kind() != io::ErrorKind::NotFound {
                tracing::warn!(path = %path.display(), %err, "could not read prompt overrides");
            }
            return PromptStore::default();
        }
    };
    let text = match String::from_utf8(bytes) {
        Ok(text) => text,
        Err(err) => {
            tracing::warn!(path = %path.display(), %err, "ignoring corrupt prompt overrides");
            return PromptStore::default();
        }
    };
    let value: Value = if text.is_empty() {
        Value::Object(Map::new())
    } else {
        match serde_json::from_str(&text) {
            Ok(value) => value,
            Err(err) => {
                tracing::warn!(path = %path.display(), %err, "ignoring corrupt prompt overrides");
                return PromptStore::default();
            }
        }
    };
    let Some(object) = value.as_object() else {
        tracing::warn!(path = %path.display(), "ignoring prompt overrides: expected a JSON object");
        return PromptStore::default();
    };
    let overrides = object
        .get("overrides")
        .and_then(Value::as_object)
        .map(|map| {
            map.iter()
                .filter_map(|(key, value)| {
                    value.as_str().map(|text| (key.clone(), text.to_string()))
                })
                .collect()
        })
        .unwrap_or_default();
    let cards = object
        .get("cards")
        .and_then(Value::as_object)
        .map(|map| {
            map.iter()
                .filter_map(|(key, value)| {
                    value
                        .as_str()
                        .map(|text| (key.clone(), Value::String(text.to_string())))
                })
                .collect()
        })
        .unwrap_or_default();
    PromptStore { overrides, cards }
}

/// Return every registered unit with its current text/override state.
pub fn list_units(path: &Path) -> Vec<UnitPayload> {
    let store = read_store(path);
    units()
        .iter()
        .map(|unit| {
            let override_text = store.overrides.get(&unit.id);
            UnitPayload {
                id: unit.id.clone(),
                group: unit.group.clone(),
                title: unit.title.clone(),
                description: unit.description.clone(),
                placeholders: unit.placeholders.clone(),
                default_text: unit.default.clone(),
                text: override_text
                    .cloned()
                    .unwrap_or_else(|| unit.default.clone()),
                is_overridden: override_text.is_some(),
                structural: unit.structural,
            }
        })
        .collect()
}

/// Return stored per-card extras in file order with non-string values skipped.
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
    let unit = units()
        .iter()
        .find(|unit| unit.id == unit_id)
        .ok_or_else(|| unit_id.to_string())?;
    let store = read_store(path);
    let template = store
        .overrides
        .get(unit_id)
        .map(String::as_str)
        .unwrap_or(&unit.default);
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

#[cfg(test)]
mod tests {
    use super::*;

    const EXPECTED_IDS: [&str; 24] = [
        "system.identity",
        "system.workspace",
        "system.repo_summary",
        "system.plan_summary",
        "system.branch_naming",
        "system.standalone",
        "system.limits",
        "system.questions",
        "system.plan_first",
        "system.orchestrator",
        "system.skills",
        "system.access_granted",
        "system.access_request",
        "system.access_none",
        "system.checklist",
        "system.attachments",
        "system.report",
        "system.status",
        "system.card_extra",
        "task.header",
        "task.comments",
        "task.attachments_intro",
        "auditor.prompt",
        "intake.body",
    ];

    #[test]
    fn units_have_python_order_and_only_status_is_structural() {
        let dir = tempfile::tempdir().unwrap();
        let units = list_units(&dir.path().join("absent.json"));
        let ids: Vec<&str> = units.iter().map(|unit| unit.id.as_str()).collect();
        assert_eq!(ids, EXPECTED_IDS);
        let structural: Vec<&str> = units
            .iter()
            .filter(|unit| unit.structural)
            .map(|unit| unit.id.as_str())
            .collect();
        assert_eq!(structural, ["system.status"]);
    }

    #[test]
    fn list_units_matches_python_payload_and_overrides() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("prompt-overrides.json");
        fs::write(
            &path,
            r#"{"version": 1, "overrides": {"system.identity": "custom", "system.status": "", "system.report": 42, "unknown": "x"}}"#,
        )
        .unwrap();
        let units = list_units(&path);
        assert_eq!(units.len(), 24);
        let json = serde_json::to_value(&units[0]).unwrap();
        let keys: Vec<&str> = json
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(
            keys,
            [
                "id",
                "group",
                "title",
                "description",
                "placeholders",
                "default_text",
                "text",
                "is_overridden",
                "structural"
            ]
        );

        let identity = &units[0];
        assert_eq!(identity.text, "custom");
        assert!(identity.is_overridden);
        assert!(identity.default_text.contains("kanban card #{{task_id}}"));
        assert_eq!(
            serde_json::to_value(&identity.placeholders).unwrap(),
            serde_json::json!(["task_id"])
        );

        let status = units.iter().find(|u| u.id == "system.status").unwrap();
        assert_eq!(status.text, "");
        assert!(status.is_overridden);
        assert!(status.structural);

        let report = units.iter().find(|u| u.id == "system.report").unwrap();
        assert!(!report.is_overridden);
        assert_eq!(report.text, report.default_text);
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
        let status_default = &units()
            .iter()
            .find(|u| u.id == "system.status")
            .unwrap()
            .default;
        assert_eq!(
            render_unit(&path, "system.status", &[]).unwrap(),
            *status_default
        );
        assert_eq!(
            render_unit(&path, "no.such.unit", &[]),
            Err("no.such.unit".to_string())
        );
    }

    #[test]
    fn store_missing_corrupt_and_non_object_fall_back_to_empty() {
        let dir = tempfile::tempdir().unwrap();
        let missing = dir.path().join("absent.json");
        assert_eq!(list_cards(&missing).len(), 0);
        assert_eq!(get_card_extra(&missing, "c1"), "");
        assert!(list_units(&missing).iter().all(|u| !u.is_overridden));

        for content in [
            "not json",
            "[1, 2]",
            "\"str\"",
            "{\"cards\": [1], \"overrides\": 1}",
        ] {
            let path = dir.path().join("prompt-overrides.json");
            fs::write(&path, content).unwrap();
            assert_eq!(list_cards(&path).len(), 0, "{content}");
            assert_eq!(get_card_extra(&path, "c1"), "", "{content}");
            assert!(list_units(&path).iter().all(|u| !u.is_overridden));
        }
        assert!(!missing.exists());
    }

    #[test]
    fn cards_preserve_file_order_filter_non_strings_and_get_extra() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("prompt-overrides.json");
        fs::write(
            &path,
            r#"{"version": 9, "extra": true, "cards": {"zeta": "last", "alpha": "first", "num": 7, "bool": false, "nul": null, "obj": {}, "arr": []}}"#,
        )
        .unwrap();
        let cards = list_cards(&path);
        let keys: Vec<&str> = cards.keys().map(String::as_str).collect();
        assert_eq!(keys, ["zeta", "alpha"]);
        assert_eq!(cards["zeta"], Value::String("last".to_string()));
        assert_eq!(get_card_extra(&path, "alpha"), "first");
        assert_eq!(get_card_extra(&path, "num"), "");
        assert_eq!(get_card_extra(&path, "missing"), "");
    }
}
