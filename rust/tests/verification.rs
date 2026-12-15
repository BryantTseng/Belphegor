//! Verification receipt parity against Python-generated fixtures
//! (`archive/python-oracle/tools/parity/verification_parity.py`), plus temp git
//! repo edge cases.

use std::fs::{self, File, OpenOptions};
use std::io::{Seek, SeekFrom, Write};
use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
use std::path::Path;
use std::process::Command;
use std::time::{Duration, UNIX_EPOCH};

use belphegord::verification::{
    CHECK_TEXT_LIMIT, MAX_CHECKS, Receipt, capture, capture_with_time, clear, load, one_line,
    parse_reply, prompt_block, receipt_filename, save, tree_digest, tree_hash, utc_timestamp,
};
use serde_json::{Value, json};
use tempfile::tempdir;

const OVERSIZE_SIZE: u64 = 8 * 1024 * 1024 + 4096;
const GIT_IDENTITY: &[&str] = &[
    "-c",
    "user.name=Belphegor Tests",
    "-c",
    "user.email=belphegor-tests@example.invalid",
    "-c",
    "commit.gpgsign=false",
];

fn fixture() -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("fixtures")
        .join("verification_parity.json");
    let text = fs::read_to_string(&path).unwrap_or_else(|err| {
        panic!("cannot read fixture {}: {err}", path.display());
    });
    serde_json::from_str(&text).expect("fixture is valid JSON")
}

fn receipt_from_json(value: &Value) -> Receipt {
    let checks = value["checks"]
        .as_array()
        .expect("checks array")
        .iter()
        .map(|pair| {
            (
                pair[0].as_str().expect("command").to_string(),
                pair[1].as_str().expect("result").to_string(),
            )
        })
        .collect();
    Receipt {
        tree: value["tree"].as_str().expect("tree").to_string(),
        checks,
        at: value["at"].as_str().expect("at").to_string(),
        clean: value["clean"].as_bool().expect("clean"),
    }
}

fn git(repo: &Path, args: &[&str]) {
    let output = Command::new("git")
        .args(GIT_IDENTITY)
        .args(args)
        .current_dir(repo)
        .output()
        .expect("spawn git");
    assert!(
        output.status.success(),
        "git {:?} failed: {}",
        args,
        String::from_utf8_lossy(&output.stderr)
    );
}

fn init_repo(path: &Path) {
    fs::create_dir_all(path).unwrap();
    git(path, &["init", "-q"]);
    fs::write(path.join("tracked.txt"), "original\n").unwrap();
    git(path, &["add", "tracked.txt"]);
    git(path, &["commit", "-q", "-m", "initial"]);
}

fn checkpoint(repo: &Path, expected: &Value, name: &str) {
    let info = tree_digest(repo).expect("tree_digest");
    let want = &expected["tree_checkpoints"][name];
    assert_eq!(
        info.0,
        want["hash"].as_str().expect("hash"),
        "tree hash mismatch at checkpoint {name}"
    );
    assert_eq!(
        info.1,
        want["clean"].as_bool().expect("clean"),
        "clean flag mismatch at checkpoint {name}"
    );
    assert_eq!(tree_hash(repo).as_deref(), Some(info.0.as_str()));
}

#[test]
fn parse_reply_prompt_blocks_filenames_and_timestamp_match_fixture() {
    let data = fixture();
    let epoch = data["fixed_now_epoch"].as_u64().unwrap();
    let fixed = UNIX_EPOCH + Duration::from_secs(epoch);
    assert_eq!(
        utc_timestamp(Some(fixed)),
        data["fixed_now_iso"].as_str().unwrap()
    );
    // A pre-epoch instant formats cleanly too.
    assert_eq!(
        utc_timestamp(Some(UNIX_EPOCH - Duration::from_secs(1))),
        "1969-12-31T23:59:59+00:00"
    );

    for case in data["parse_reply"].as_array().unwrap() {
        let reply = case["reply"].as_str().unwrap();
        let got = parse_reply(reply);
        let want = if case["checks"].is_null() {
            None
        } else {
            Some(
                case["checks"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|pair| {
                        (
                            pair[0].as_str().unwrap().to_string(),
                            pair[1].as_str().unwrap().to_string(),
                        )
                    })
                    .collect::<Vec<_>>(),
            )
        };
        assert_eq!(got, want, "parse_reply mismatch for {reply:?}");
    }

    for case in data["filenames"].as_array().unwrap() {
        assert_eq!(
            receipt_filename(case["task_id"].as_str().unwrap()),
            case["filename"].as_str().unwrap()
        );
    }

    assert_eq!(prompt_block(None), "");
    for case in data["prompt_blocks"].as_array().unwrap() {
        let receipt = receipt_from_json(&case["receipt"]);
        let block = case["block"].as_str().unwrap();
        assert_eq!(receipt.prompt_block(), block);
        assert_eq!(prompt_block(Some(&receipt)), block);
    }

    assert_eq!(one_line("a\r\nb\u{2028}c\n"), "a b c");
    assert_eq!(one_line(""), "");
    assert_eq!(one_line("one\n\nthree"), "one  three");
}

#[test]
fn save_bytes_modes_and_signed_envelopes_match_fixture() {
    let data = fixture();
    for case in data["saves"].as_array().unwrap() {
        let root = tempdir().unwrap();
        let receipt = receipt_from_json(&case["receipt"]);
        let task_id = case["task_id"].as_str().unwrap();
        let secret = case["secret"].as_str();
        let path = save(root.path(), task_id, &receipt, secret).unwrap();
        assert_eq!(
            path.file_name().unwrap().to_str().unwrap(),
            case["filename"].as_str().unwrap()
        );
        assert_eq!(path.parent().unwrap(), root.path());
        let names: Vec<String> = fs::read_dir(root.path())
            .unwrap()
            .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(names, vec![case["filename"].as_str().unwrap().to_string()]);
        let mode = fs::metadata(&path).unwrap().mode() & 0o777;
        assert_eq!(mode, 0o600, "receipt mode for {}", case["name"]);
        let bytes = fs::read_to_string(&path).unwrap();
        assert_eq!(
            bytes,
            case["bytes"].as_str().unwrap(),
            "stored bytes mismatch for {}",
            case["name"]
        );

        let parsed: Value = serde_json::from_str(&bytes).unwrap();
        match secret {
            Some(secret) => {
                let keys: Vec<&str> = parsed
                    .as_object()
                    .unwrap()
                    .keys()
                    .map(String::as_str)
                    .collect();
                assert_eq!(keys, vec!["payload", "sig"]);
                assert_eq!(
                    parsed["sig"].as_str().unwrap(),
                    case["sig"].as_str().unwrap()
                );
                let payload = belphegord::verification::verified_payload(secret, &parsed)
                    .expect("signed fixture verifies");
                assert_eq!(
                    belphegord::verification::sign_payload(secret, &payload),
                    case["sig"].as_str().unwrap()
                );
            }
            None => {
                let keys: Vec<&str> = parsed
                    .as_object()
                    .unwrap()
                    .keys()
                    .map(String::as_str)
                    .collect();
                assert_eq!(keys, vec!["tree", "checks", "at", "clean"]);
            }
        }
    }
}

#[test]
fn load_save_clear_round_trip_and_secret_semantics() {
    let repo = tempdir().unwrap();
    init_repo(repo.path());
    let tree = tree_hash(repo.path()).unwrap();
    let receipt = Receipt {
        tree: tree.clone(),
        checks: vec![
            ("python -m pytest -q".to_string(), "12 passed".to_string()),
            ("ruff check .".to_string(), "clean".to_string()),
        ],
        at: "2026-01-02T03:04:05+00:00".to_string(),
        clean: true,
    };
    let root = tempdir().unwrap();

    let path = save(root.path(), "../../task 1", &receipt, None).unwrap();
    assert_eq!(
        path.file_name().unwrap().to_str().unwrap(),
        ".._.._task_1.json"
    );
    assert_eq!(
        load(root.path(), "../../task 1", repo.path(), None),
        Some(receipt.clone())
    );
    assert_eq!(
        load(root.path(), "../../task 1", repo.path(), Some("s3cret")),
        None
    );
    assert!(clear(root.path(), "../../task 1"));
    assert!(!clear(root.path(), "../../task 1"));
    assert_eq!(load(root.path(), "../../task 1", repo.path(), None), None);

    // Signed receipts only load with the right secret (never unsigned).
    let signed_path = save(root.path(), "signed", &receipt, Some("s3cret")).unwrap();
    assert_eq!(
        load(root.path(), "signed", repo.path(), Some("s3cret")),
        Some(receipt.clone())
    );
    assert_eq!(
        load(root.path(), "signed", repo.path(), Some("wrong")),
        None
    );
    assert_eq!(load(root.path(), "signed", repo.path(), None), None);

    let mut stored: Value =
        serde_json::from_str(&fs::read_to_string(&signed_path).unwrap()).unwrap();
    stored["payload"]["checks"] = json!([["python -m pytest -q", "0 passed"]]);
    fs::write(&signed_path, serde_json::to_string(&stored).unwrap()).unwrap();
    assert_eq!(
        load(root.path(), "signed", repo.path(), Some("s3cret")),
        None
    );

    // Load clamps hand-written files and accepts an empty checks list.
    let checks: Vec<Value> = (0..MAX_CHECKS + 5)
        .map(|_| {
            json!([
                "c".repeat(CHECK_TEXT_LIMIT + 40),
                "r".repeat(CHECK_TEXT_LIMIT + 40)
            ])
        })
        .collect();
    fs::write(
        root.path().join("clamp.json"),
        serde_json::to_string(&json!({
            "tree": tree,
            "at": "2026-01-02T03:04:05+00:00",
            "clean": false,
            "checks": checks,
        }))
        .unwrap(),
    )
    .unwrap();
    let clamped = load(root.path(), "clamp", repo.path(), None).unwrap();
    assert_eq!(clamped.checks.len(), MAX_CHECKS);
    assert!(clamped.checks.iter().all(
        |(c, r)| c.chars().count() == CHECK_TEXT_LIMIT && r.chars().count() == CHECK_TEXT_LIMIT
    ));
    assert!(!clamped.clean);

    fs::write(
        root.path().join("empty.json"),
        serde_json::to_string(&json!({
            "tree": tree,
            "at": "2026-01-02T03:04:05+00:00",
            "clean": true,
            "checks": [],
        }))
        .unwrap(),
    )
    .unwrap();
    let empty = load(root.path(), "empty", repo.path(), None).unwrap();
    assert!(empty.checks.is_empty());
    assert_eq!(empty.prompt_block(), "");

    // Corrupt/invalid schemas return None.
    let base = json!({
        "tree": tree,
        "at": "2026-01-02T03:04:05+00:00",
        "clean": true,
        "checks": [["cmd", "ok"]],
    });
    let bad_payloads: Vec<String> = vec![
        "not json".to_string(),
        "[]".to_string(),
        json!({"tree": "abc", "at": "now"}).to_string(),
        json!({"tree": "abc", "at": "now", "checks": "nope"}).to_string(),
        json!({"tree": "abc", "at": "now", "checks": [["cmd", 7]]}).to_string(),
        json!({"tree": 7, "at": "now", "checks": [["cmd", "ok"]]}).to_string(),
        json!({"tree": "abc", "at": 7, "checks": [["cmd", "ok"]]}).to_string(),
        json!({"tree": "", "at": "now", "clean": true, "checks": [["cmd", "ok"]]}).to_string(),
        {
            let mut value = base.clone();
            value.as_object_mut().unwrap().remove("clean");
            value.to_string()
        },
        {
            let mut value = base.clone();
            value["clean"] = json!("yes");
            value.to_string()
        },
        {
            let mut value = base.clone();
            value["clean"] = json!(1);
            value.to_string()
        },
        {
            let mut value = base.clone();
            value["checks"] = json!([["cmd", 7]]);
            value.to_string()
        },
        {
            let mut value = base.clone();
            value["checks"] = json!([["only-one"]]);
            value.to_string()
        },
    ];
    for (index, payload) in bad_payloads.iter().enumerate() {
        let id = format!("bad-{index}");
        fs::write(root.path().join(format!("{id}.json")), payload).unwrap();
        assert_eq!(
            load(root.path(), &id, repo.path(), None),
            None,
            "payload {index}"
        );
    }

    // Stale tree: editing a tracked file invalidates the receipt.
    fs::write(repo.path().join("tracked.txt"), "changed after the run\n").unwrap();
    assert_eq!(load(root.path(), "empty", repo.path(), None), None);
    assert_eq!(load(root.path(), "missing", repo.path(), None), None);
    assert!(!clear(root.path(), "missing"));
    assert!(!clear(&root.path().join("absent-dir"), "anything"));
}

#[test]
fn tree_hash_sequence_and_oversize_reads_match_fixture() {
    let data = fixture();
    let tmp = tempdir().unwrap();

    let repo = tmp.path().join("repo");
    init_repo(&repo);
    checkpoint(&repo, &data, "clean_base");

    fs::write(repo.join("tracked.txt"), "modified\n").unwrap();
    checkpoint(&repo, &data, "tracked_modified");
    fs::write(repo.join("tracked.txt"), "second dirty\n").unwrap();
    checkpoint(&repo, &data, "tracked_modified_again");

    fs::write(repo.join("notes.txt"), "first draft\n").unwrap();
    checkpoint(&repo, &data, "untracked_added");
    fs::write(repo.join("notes.txt"), "second draft\n").unwrap();
    checkpoint(&repo, &data, "untracked_rewritten");

    let script = repo.join("run.sh");
    fs::write(&script, "#!/bin/sh\necho hi\n").unwrap();
    fs::set_permissions(&script, fs::Permissions::from_mode(0o644)).unwrap();
    checkpoint(&repo, &data, "untracked_mode_644");
    fs::set_permissions(&script, fs::Permissions::from_mode(0o755)).unwrap();
    checkpoint(&repo, &data, "untracked_mode_755");

    fs::write(repo.join("alpha.txt"), "same bytes\n").unwrap();
    fs::write(repo.join("beta.txt"), "same bytes\n").unwrap();
    let link = repo.join("latest.txt");
    symlink("alpha.txt", &link).unwrap();
    checkpoint(&repo, &data, "symlink_alpha");
    fs::remove_file(&link).unwrap();
    symlink("beta.txt", &link).unwrap();
    checkpoint(&repo, &data, "symlink_beta");

    fs::write(repo.join(".gitignore"), "ignored.txt\n").unwrap();
    git(&repo, &["add", ".gitignore"]);
    git(&repo, &["commit", "-q", "-m", "ignore"]);
    checkpoint(&repo, &data, "ignored_before");
    fs::write(repo.join("ignored.txt"), "ignored content\n").unwrap();
    checkpoint(&repo, &data, "ignored_after");

    let other = tmp.path().join("not-a-repo");
    fs::create_dir_all(&other).unwrap();
    assert_eq!(tree_hash(&other), None);
    assert_eq!(tree_digest(&other), None);

    let big_repo = tmp.path().join("big");
    init_repo(&big_repo);
    let big = big_repo.join("big.bin");
    {
        let mut file = File::create(&big).unwrap();
        file.write_all(b"HEADMARK").unwrap();
        file.seek(SeekFrom::Start(OVERSIZE_SIZE - 8)).unwrap();
        file.write_all(b"TAILMARK").unwrap();
    }
    assert_eq!(fs::metadata(&big).unwrap().len(), OVERSIZE_SIZE);
    checkpoint(&big_repo, &data, "oversize_initial");

    {
        let mut file = OpenOptions::new()
            .read(true)
            .write(true)
            .open(&big)
            .unwrap();
        file.seek(SeekFrom::Start(OVERSIZE_SIZE - 4)).unwrap();
        file.write_all(b"tail").unwrap();
    }
    checkpoint(&big_repo, &data, "oversize_tail_changed");

    {
        let mut file = OpenOptions::new()
            .read(true)
            .write(true)
            .open(&big)
            .unwrap();
        file.seek(SeekFrom::Start(0)).unwrap();
        file.write_all(b"head").unwrap();
    }
    checkpoint(&big_repo, &data, "oversize_head_changed");
}

#[test]
fn capture_uses_bridge_tree_and_records_clean_marker() {
    let data = fixture();
    let tmp = tempdir().unwrap();
    let repo = tmp.path().join("repo");
    init_repo(&repo);
    let reply = r#"VERIFICATION: [["python -m pytest -q", "12 passed"]]"#;
    let epoch = data["fixed_now_epoch"].as_u64().unwrap();
    let now = UNIX_EPOCH + Duration::from_secs(epoch);

    let clean = capture_with_time(reply, &repo, Some(now)).unwrap();
    assert_eq!(clean.tree, tree_hash(&repo).unwrap());
    assert_eq!(
        clean.checks,
        vec![("python -m pytest -q".to_string(), "12 passed".to_string())]
    );
    assert_eq!(clean.at, data["fixed_now_iso"].as_str().unwrap());
    assert!(clean.clean);

    fs::write(repo.join("tracked.txt"), "dirty now\n").unwrap();
    let dirty = capture(reply, &repo).unwrap();
    assert!(!dirty.clean);
    assert_ne!(dirty.tree, clean.tree);
    assert!(dirty.at.ends_with("+00:00"));

    assert_eq!(capture("no verification here", &repo), None);
    let other = tmp.path().join("not-a-repo");
    fs::create_dir_all(&other).unwrap();
    assert_eq!(capture(reply, &other), None);
}
