//! Journal-backed card liveness, mirroring `belphegor/liveness.py`.
//!
//! The in-memory active-jobs map is authoritative, but it can miss a genuinely
//! running card after a restart, an orphaned job, or a race where the journal
//! was written before the map entry. An *unfinished* journal run therefore also
//! counts as live. The journal scan is cached for [`CACHE_TTL_SECONDS`].

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use serde_json::Value;

use crate::repository::journal::Journal;

/// `liveness.CACHE_TTL_SECONDS`.
pub const CACHE_TTL_SECONDS: f64 = 2.0;
/// `liveness.STALE_GRACE_SECONDS`.
pub const STALE_GRACE_SECONDS: f64 = 300.0;

type Cache = Option<(String, Instant, BTreeMap<String, String>)>;

/// Cached journal-liveness scanner for one runs root.
#[derive(Debug)]
pub struct Liveness {
    runs_root: PathBuf,
    run_timeout: f64,
    cache: Mutex<Cache>,
    scans: Mutex<usize>,
}

impl Liveness {
    pub fn new(state_root: impl Into<PathBuf>, run_timeout: f64) -> Self {
        Self {
            runs_root: state_root.into().join("runs"),
            run_timeout,
            cache: Mutex::new(None),
            scans: Mutex::new(0),
        }
    }

    pub fn runs_root(&self) -> &Path {
        &self.runs_root
    }

    /// Drop the cached journal scan (`liveness.reset_cache`).
    pub fn reset_cache(&self) {
        *self.cache.lock().unwrap() = None;
    }

    /// `card id -> kind` with map entries authoritative over the journal.
    pub fn active_kinds(&self, map: &BTreeMap<String, String>) -> BTreeMap<String, String> {
        let mut kinds: BTreeMap<String, String> = map
            .iter()
            .filter(|(card_id, kind)| !card_id.is_empty() && !kind.is_empty())
            .map(|(card_id, kind)| (card_id.clone(), kind.clone()))
            .collect();
        for (card_id, kind) in self.journal_kinds() {
            kinds.entry(card_id).or_insert(kind);
        }
        kinds
    }

    /// One card's active kind, or `None` when it is not running.
    pub fn active_kind(&self, card_id: &str, map: &BTreeMap<String, String>) -> Option<String> {
        self.active_kinds(map).get(card_id).cloned()
    }

    fn journal_kinds(&self) -> BTreeMap<String, String> {
        let key = self.runs_root.display().to_string();
        let now = Instant::now();
        {
            let cache = self.cache.lock().unwrap();
            if let Some((cached_root, cached_at, cached)) = cache.as_ref()
                && *cached_root == key
                && now.duration_since(*cached_at).as_secs_f64() < CACHE_TTL_SECONDS
            {
                return cached.clone();
            }
        }
        *self.scans.lock().unwrap() += 1;
        let kinds = self.scan_journal();
        *self.cache.lock().unwrap() = Some((key, Instant::now(), kinds.clone()));
        kinds
    }

    fn scan_journal(&self) -> BTreeMap<String, String> {
        let journal = Journal::new(
            self.runs_root.parent().unwrap_or(Path::new(".")),
            self.run_timeout,
        );
        let runs = journal.unfinished_runs_at(&self.runs_root);
        let cutoff = unix_now() - (self.run_timeout + STALE_GRACE_SECONDS);
        let mut newest: BTreeMap<String, (f64, String)> = BTreeMap::new();
        for run in runs {
            let Some(object) = run.as_object() else {
                continue;
            };
            let card_id = object
                .get("task_id")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .trim()
                .to_string();
            if card_id.is_empty() {
                continue;
            }
            let Some(started) = number(object.get("started_ts")) else {
                continue;
            };
            if started < cutoff {
                continue;
            }
            let kind = journal_kind(object.get("kind"));
            match newest.get(&card_id) {
                Some((score, _)) if *score > started => {}
                _ => {
                    newest.insert(card_id, (started, kind));
                }
            }
        }
        newest
            .into_iter()
            .map(|(card_id, (_score, kind))| (card_id, kind))
            .collect()
    }

    /// Number of journal scans performed (cache TTL observe in tests).
    pub fn scan_count(&self) -> usize {
        *self.scans.lock().unwrap()
    }
}

fn journal_kind(raw: Option<&Value>) -> String {
    match raw
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_lowercase()
        .as_str()
    {
        "plan" => "plan".to_string(),
        "audit" => "audit".to_string(),
        _ => "run".to_string(),
    }
}

/// Python `_number`: reject bools, accept numbers and numeric strings.
fn number(value: Option<&Value>) -> Option<f64> {
    match value {
        Some(Value::Bool(_)) | None | Some(Value::Null) => None,
        Some(Value::Number(number)) => number.as_f64(),
        Some(Value::String(text)) => text.trim().parse().ok(),
        _ => None,
    }
}

fn unix_now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs_f64())
        .unwrap_or(0.0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::repository::journal::RunStart;
    use std::fs;

    fn setup() -> (tempfile::TempDir, Journal, Liveness) {
        let dir = tempfile::tempdir().unwrap();
        let journal = Journal::new(dir.path(), 3600.0);
        let liveness = Liveness::new(dir.path(), 3600.0);
        (dir, journal, liveness)
    }

    fn start(journal: &Journal, card: &str, kind: Option<&str>) -> String {
        journal.start_run(&RunStart {
            task_id: card,
            agent: "opencode",
            session_id: Some("ses"),
            kind,
            ..RunStart::default()
        })
    }

    #[test]
    fn unfinished_journal_run_activates_a_card() {
        let (_dir, journal, liveness) = setup();
        start(&journal, "card-js", Some("implement"));
        let empty = BTreeMap::new();
        assert_eq!(
            liveness.active_kinds(&empty).get("card-js"),
            Some(&"run".to_string())
        );
        assert_eq!(
            liveness.active_kind("card-js", &empty),
            Some("run".to_string())
        );
        assert_eq!(liveness.active_kind("other-card", &empty), None);
    }

    #[test]
    fn kind_mapping_covers_plan_audit_and_everything_else() {
        let (_dir, journal, liveness) = setup();
        start(&journal, "card-plan", Some("plan"));
        start(&journal, "card-audit", Some("audit"));
        for kind in ["resume", "follow-up", "implement"] {
            start(&journal, &format!("card-{kind}"), Some(kind));
        }
        start(&journal, "card-none", None);

        let kinds = liveness.active_kinds(&BTreeMap::new());
        assert_eq!(kinds["card-plan"], "plan");
        assert_eq!(kinds["card-audit"], "audit");
        for card in [
            "card-resume",
            "card-follow-up",
            "card-implement",
            "card-none",
        ] {
            assert_eq!(kinds[card], "run");
        }
    }

    #[test]
    fn finished_run_is_not_active() {
        let (_dir, journal, liveness) = setup();
        let run_id = start(&journal, "card-done", None);
        journal.finish_run(&run_id, "DONE", None, None, None);
        assert!(liveness.active_kinds(&BTreeMap::new()).is_empty());
    }

    #[test]
    fn map_entry_wins_over_the_journal() {
        let (_dir, journal, liveness) = setup();
        start(&journal, "card-both", Some("plan"));
        let map = BTreeMap::from([("card-both".to_string(), "audit".to_string())]);
        assert_eq!(
            liveness.active_kind("card-both", &map),
            Some("audit".to_string())
        );
        // Empty entries are filtered like the Python comprehension.
        let map = BTreeMap::from([("card-x".to_string(), String::new())]);
        assert!(!liveness.active_kinds(&map).contains_key("card-x"));
    }

    #[test]
    fn stale_and_timestamp_less_runs_are_ignored() {
        let (dir, _journal, liveness) = setup();
        let session = dir.path().join("runs").join("card-stale").join("ses");
        fs::create_dir_all(&session).unwrap();
        let old = unix_now() - (3600.0 + STALE_GRACE_SECONDS + 60.0);
        fs::write(
            session.join("events.jsonl"),
            format!(
                "{{\"seq\":1,\"ts\":{old},\"run_id\":\"card-stale/ses/r1\",\"type\":\"run.started\",\"task_id\":\"card-stale\",\"session_id\":\"ses\"}}\n"
            ),
        )
        .unwrap();
        let nots = dir.path().join("runs").join("card-nots").join("ses");
        fs::create_dir_all(&nots).unwrap();
        fs::write(
            nots.join("events.jsonl"),
            "{\"seq\":1,\"run_id\":\"card-nots/ses/r1\",\"type\":\"run.started\",\"task_id\":\"card-nots\",\"session_id\":\"ses\"}\n",
        )
        .unwrap();

        assert!(liveness.active_kinds(&BTreeMap::new()).is_empty());
    }

    #[test]
    fn run_inside_the_stale_window_still_counts() {
        let (dir, _journal, liveness) = setup();
        let session = dir.path().join("runs").join("card-recent").join("ses");
        fs::create_dir_all(&session).unwrap();
        let recent = unix_now() - (3600.0 + STALE_GRACE_SECONDS) / 2.0;
        fs::write(
            session.join("events.jsonl"),
            format!(
                "{{\"seq\":1,\"ts\":{recent},\"run_id\":\"card-recent/ses/r1\",\"type\":\"run.started\",\"task_id\":\"card-recent\",\"session_id\":\"ses\"}}\n"
            ),
        )
        .unwrap();
        assert_eq!(
            liveness.active_kind("card-recent", &BTreeMap::new()),
            Some("run".to_string())
        );
    }

    #[test]
    fn journal_scan_is_cached_until_reset() {
        let (_dir, journal, liveness) = setup();
        start(&journal, "card-c", None);
        let empty = BTreeMap::new();
        assert_eq!(liveness.active_kinds(&empty).len(), 1);
        assert_eq!(liveness.active_kinds(&empty).len(), 1);
        assert_eq!(liveness.scan_count(), 1);
        liveness.reset_cache();
        assert_eq!(liveness.active_kinds(&empty).len(), 1);
        assert_eq!(liveness.scan_count(), 2);
    }

    #[test]
    fn missing_runs_root_is_safe() {
        let dir = tempfile::tempdir().unwrap();
        let liveness = Liveness::new(dir.path().join("missing"), 3600.0);
        assert!(liveness.active_kinds(&BTreeMap::new()).is_empty());
        assert_eq!(liveness.active_kind("card-x", &BTreeMap::new()), None);
    }

    #[test]
    fn newest_started_run_wins_when_several_are_unfinished() {
        let (_dir, journal, liveness) = setup();
        start(&journal, "card-multi", Some("plan"));
        std::thread::sleep(std::time::Duration::from_millis(2));
        start(&journal, "card-multi", Some("audit"));
        assert_eq!(
            liveness.active_kind("card-multi", &BTreeMap::new()),
            Some("audit".to_string())
        );
    }
}
