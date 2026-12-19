//! Verification receipts for reusing a green test run on an unchanged tree:
//! the bridge-computed tree hash, reply parsing, receipt persistence/signing,
//! and the prompt block.

use std::ffi::OsStr;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

use crate::agent_output::FenceTracker;
use crate::repository::report_store::{constant_time_eq, hmac_sha256_hex_bytes};

pub const VERIFICATION_PREFIX: &str = "VERIFICATION:";
pub const MAX_CHECKS: usize = 12;
pub const CHECK_TEXT_LIMIT: usize = 200;

const TREE_LEN: usize = 12;
const GIT_TIMEOUT: Duration = Duration::from_secs(10);
const UNTRACKED_READ_LIMIT: u64 = 8 * 1024 * 1024;
const UNTRACKED_FILE_LIMIT: usize = 5000;

/// Encode a JSON string, leaving non-ASCII characters unescaped.
fn push_json_string(out: &mut String, text: &str) {
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                use std::fmt::Write as _;
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn push_canonical(out: &mut String, value: &Value) {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(number) => out.push_str(&number.to_string()),
        Value::String(text) => push_json_string(out, text),
        Value::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                push_canonical(out, item);
            }
            out.push(']');
        }
        Value::Object(map) => {
            let mut entries: Vec<(&String, &Value)> = map.iter().collect();
            entries.sort_by(|a, b| a.0.cmp(b.0));
            out.push('{');
            for (index, (key, item)) in entries.into_iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                push_json_string(out, key);
                out.push(':');
                push_canonical(out, item);
            }
            out.push('}');
        }
    }
}

/// Compact UTF-8 JSON with sorted keys and `,`/`:` separators.
pub fn canonical_bytes(payload: &Value) -> Vec<u8> {
    let mut out = String::new();
    push_canonical(&mut out, payload);
    out.into_bytes()
}

/// Full 64-hex HMAC-SHA256 over the canonical payload bytes.
pub fn sign_payload(secret: &str, payload: &Value) -> String {
    hmac_sha256_hex_bytes(secret, &canonical_bytes(payload))
}

/// Constant-time verification of a signed receipt payload.
pub fn verify_payload(secret: &str, payload: &Value, sig: &str) -> bool {
    constant_time_eq(sig.as_bytes(), sign_payload(secret, payload).as_bytes())
}

/// Build the `{"payload": ..., "sig": ...}` signed envelope (payload first).
pub fn signed_document(secret: &str, payload: &Value) -> Value {
    let sig = sign_payload(secret, payload);
    let mut map = Map::new();
    map.insert("payload".to_string(), payload.clone());
    map.insert("sig".to_string(), Value::String(sig));
    Value::Object(map)
}

/// Return the payload only when `document` is a correctly signed envelope.
pub fn verified_payload(secret: &str, document: &Value) -> Option<Value> {
    let map = document.as_object()?;
    let payload = map.get("payload")?;
    if !payload.is_object() {
        return None;
    }
    let sig = map.get("sig")?.as_str()?;
    if !verify_payload(secret, payload, sig) {
        return None;
    }
    Some(payload.clone())
}

/// Sanitized receipt filename: safe ASCII characters kept, others mapped to
/// `_`, empty/dot-only names become `task`, capped at 128 chars plus `.json`.
pub fn receipt_filename(task_id: &str) -> String {
    let mut safe: String = task_id
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
                ch
            } else {
                '_'
            }
        })
        .collect();
    if safe.is_empty() || safe == "." || safe == ".." {
        safe = "task".to_string();
    }
    safe = safe.chars().take(128).collect();
    format!("{safe}.json")
}

/// A green verification run bound to one exact working tree.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Receipt {
    pub tree: String,
    pub checks: Vec<(String, String)>,
    pub at: String,
    pub clean: bool,
}

impl Receipt {
    /// Render this receipt as a compact markdown block for the agent prompt.
    pub fn prompt_block(&self) -> String {
        if self.checks.is_empty() {
            return String::new();
        }
        let state = if self.clean {
            "clean"
        } else {
            "dirty (results are provisional)"
        };
        let mut lines = vec![
            format!("### Verification receipt (tree {})", self.tree),
            String::new(),
            format!("Captured: {}", self.at),
            format!("Working tree: {state}"),
            String::new(),
        ];
        for (command, result) in &self.checks {
            lines.push(format!("- `{}` -> {}", one_line(command), one_line(result)));
        }
        lines.extend([
            String::new(),
            "These results are valid for this exact tree. Do not re-run a check whose \
             command and inputs are unchanged; re-run only if files changed, a check is \
             missing, or a failure needs reproducing. Re-emit an updated \
             `VERIFICATION:` line after any new run."
                .to_string(),
        ]);
        lines.join("\n")
    }
}

/// Split on all Unicode line-break boundaries (`\r\n` counts as one).
fn splitlines(text: &str) -> Vec<String> {
    let mut lines = Vec::new();
    let mut current = String::new();
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        match ch {
            '\n' | '\r' | '\u{000b}' | '\u{000c}' | '\u{001c}' | '\u{001d}' | '\u{001e}'
            | '\u{0085}' | '\u{2028}' | '\u{2029}' => {
                if ch == '\r' && chars.peek() == Some(&'\n') {
                    chars.next();
                }
                lines.push(std::mem::take(&mut current));
            }
            _ => current.push(ch),
        }
    }
    if !current.is_empty() {
        lines.push(current);
    }
    lines
}

/// Flatten embedded newlines so each check stays on one prompt bullet.
pub fn one_line(text: &str) -> String {
    splitlines(text).join(" ")
}

struct GitOutput {
    stdout: Vec<u8>,
}

/// Run git: `None` on spawn failure, non-zero exit, or the 10 s timeout.
fn run_git(args: &[&str], cwd: &Path) -> Option<GitOutput> {
    let mut child = Command::new("git")
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .ok()?;
    let mut stdout_pipe = child.stdout.take()?;
    let mut stderr_pipe = child.stderr.take()?;
    let stdout_reader = thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = stdout_pipe.read_to_end(&mut buf);
        buf
    });
    let stderr_reader = thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = stderr_pipe.read_to_end(&mut buf);
        buf
    });
    let deadline = Instant::now() + GIT_TIMEOUT;
    let mut timed_out = false;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {
                if Instant::now() >= deadline {
                    timed_out = true;
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                thread::sleep(Duration::from_millis(10));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
        }
    };
    let stdout = stdout_reader.join().unwrap_or_default();
    let _ = stderr_reader.join();
    if timed_out {
        return None;
    }
    let status = status?;
    if !status.success() {
        return None;
    }
    Some(GitOutput { stdout })
}

fn push_untracked_meta(digest: &mut Sha256, rel: &[u8], mode: u32) {
    digest.update(rel);
    digest.update(b"\0");
    digest.update(mode.to_string().as_bytes());
    digest.update(b"\0");
}

/// Fold a regular file's bytes into `digest` without unbounded reads.
fn update_regular_digest(digest: &mut Sha256, path: &Path) -> io::Result<()> {
    let mut file = File::open(path)?;
    let size = file.metadata()?.len();
    if size <= UNTRACKED_READ_LIMIT {
        let mut remaining = size;
        let mut buf = [0u8; 8192];
        while remaining > 0 {
            let want = buf.len().min(remaining as usize);
            let read = file.read(&mut buf[..want])?;
            if read == 0 {
                break;
            }
            digest.update(&buf[..read]);
            remaining -= read as u64;
        }
        digest.update(b"\0");
        return Ok(());
    }
    let window = UNTRACKED_READ_LIMIT as usize;
    digest.update(size.to_string().as_bytes());
    digest.update(b"\0");
    let mut head = vec![0u8; window];
    let mut filled = 0;
    while filled < window {
        let read = file.read(&mut head[filled..])?;
        if read == 0 {
            break;
        }
        filled += read;
    }
    digest.update(&head[..filled]);
    file.seek(SeekFrom::End(-(window as i64)))?;
    let mut tail = vec![0u8; window];
    let mut filled = 0;
    while filled < window {
        let read = file.read(&mut tail[filled..])?;
        if read == 0 {
            break;
        }
        filled += read;
    }
    digest.update(&tail[..filled]);
    digest.update(b"\0");
    Ok(())
}

fn collect_dir_files(dir: &Path, rel_dir: &[u8], out: &mut Vec<(Vec<u8>, PathBuf)>) -> Option<()> {
    for entry in fs::read_dir(dir).ok()? {
        let entry = entry.ok()?;
        let name = entry.file_name();
        let path = dir.join(&name);
        let mut rel = rel_dir.to_vec();
        rel.push(b'/');
        rel.extend_from_slice(name.as_bytes());
        let lmeta = match fs::symlink_metadata(&path) {
            Ok(meta) => meta,
            Err(err) if err.kind() == io::ErrorKind::NotFound => continue,
            Err(_) => continue,
        };
        let meta = match fs::metadata(&path) {
            Ok(meta) => meta,
            Err(_) => continue,
        };
        if meta.is_file() {
            out.push((rel, path));
        } else if meta.is_dir() && !lmeta.file_type().is_symlink() {
            collect_dir_files(&path, &rel, out)?;
        }
    }
    Some(())
}

/// Digest every untracked, non-ignored path's mode, target, and bytes.
fn untracked_digest(cwd: &Path) -> Option<[u8; 32]> {
    let listing = run_git(&["ls-files", "-o", "--exclude-standard", "-z"], cwd)?;
    let mut entries: Vec<Vec<u8>> = listing
        .stdout
        .split(|&byte| byte == 0)
        .filter(|part| !part.is_empty())
        .map(|part| part.to_vec())
        .collect();
    entries.sort();
    let omitted = entries.len().saturating_sub(UNTRACKED_FILE_LIMIT);
    let mut digest = Sha256::new();
    for raw in entries.iter().take(UNTRACKED_FILE_LIMIT) {
        let target = cwd.join(OsStr::from_bytes(raw));
        let info = match fs::symlink_metadata(&target) {
            Ok(info) => info,
            Err(err) if err.kind() == io::ErrorKind::NotFound => {
                digest.update(raw);
                digest.update(b"\0missing\0");
                continue;
            }
            Err(_) => return None,
        };
        let mode = info.mode();
        if info.file_type().is_symlink() {
            push_untracked_meta(&mut digest, raw, mode);
            let link = fs::read_link(&target).ok()?;
            digest.update(link.as_os_str().as_bytes());
            digest.update(b"\0");
        } else if info.is_dir() {
            push_untracked_meta(&mut digest, raw, mode);
            let mut files = Vec::new();
            collect_dir_files(&target, raw, &mut files)?;
            files.sort_by(|a, b| a.0.cmp(&b.0));
            for (rel, path) in files {
                let file_info = fs::symlink_metadata(&path).ok()?;
                push_untracked_meta(&mut digest, &rel, file_info.mode());
                if file_info.file_type().is_symlink() {
                    let link = fs::read_link(&path).ok()?;
                    digest.update(link.as_os_str().as_bytes());
                    digest.update(b"\0");
                } else {
                    update_regular_digest(&mut digest, &path).ok()?;
                }
            }
        } else if info.is_file() {
            push_untracked_meta(&mut digest, raw, mode);
            update_regular_digest(&mut digest, &target).ok()?;
        } else {
            push_untracked_meta(&mut digest, raw, mode);
            digest.update(b"nonregular\0");
        }
    }
    if omitted > 0 {
        digest.update(b"\0truncated\0");
        digest.update(omitted.to_string().as_bytes());
        digest.update(b"/");
        digest.update(entries.len().to_string().as_bytes());
    }
    Some(digest.finalize().into())
}

fn hex_digest(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        use std::fmt::Write as _;
        let _ = write!(out, "{byte:02x}");
    }
    out
}

fn trim_ascii_whitespace(bytes: &[u8]) -> &[u8] {
    let start = bytes
        .iter()
        .position(|b| !b.is_ascii_whitespace())
        .unwrap_or(bytes.len());
    let end = bytes
        .iter()
        .rposition(|b| !b.is_ascii_whitespace())
        .map(|idx| idx + 1)
        .unwrap_or(start);
    &bytes[start..end]
}

/// Return `(tree_hash, clean)` for `cwd`, or `None` on git failure.
pub fn tree_digest(cwd: &Path) -> Option<(String, bool)> {
    let head = run_git(&["rev-parse", "HEAD^{tree}"], cwd)?;
    let tree_bytes = trim_ascii_whitespace(&head.stdout);
    if tree_bytes.is_empty() {
        return None;
    }
    let tree_sha = std::str::from_utf8(tree_bytes).ok()?;
    let status = run_git(
        &["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd,
    )?;
    let diff = run_git(
        &["diff", "HEAD", "--binary", "--no-color", "--no-ext-diff"],
        cwd,
    )?;
    let untracked = untracked_digest(cwd)?;
    let mut digest = Sha256::new();
    digest.update(tree_sha.as_bytes());
    digest.update(b"\0");
    digest.update(&status.stdout);
    digest.update(b"\0");
    digest.update(&diff.stdout);
    digest.update(b"\0");
    digest.update(untracked);
    let hex = hex_digest(&digest.finalize());
    let tree = hex[..TREE_LEN].to_string();
    let clean = status.stdout.is_empty();
    Some((tree, clean))
}

/// Return a short content-aware hash of the working tree at `cwd`.
pub fn tree_hash(cwd: &Path) -> Option<String> {
    tree_digest(cwd).map(|(tree, _)| tree)
}

fn truncate_chars(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}

fn receipt_entries(data: &Value) -> Option<Vec<Value>> {
    let entries = match data {
        Value::Object(map) => map.get("checks")?,
        other => other,
    };
    match entries {
        Value::Array(items) => Some(items.clone()),
        _ => None,
    }
}

fn check_pair(entry: &Value) -> Option<(String, String)> {
    let (command, result) = match entry {
        Value::Object(map) => (map.get("command")?, map.get("result")?),
        Value::Array(items) if items.len() == 2 => (&items[0], &items[1]),
        _ => return None,
    };
    let command = command.as_str()?;
    let result = result.as_str()?;
    Some((
        truncate_chars(command, CHECK_TEXT_LIMIT),
        truncate_chars(result, CHECK_TEXT_LIMIT),
    ))
}

fn parse_verification_line(raw_line: &str) -> Option<String> {
    let mut s = raw_line.trim();
    loop {
        let before = s;
        if let Some(rest) = s.strip_prefix('>') {
            s = rest.trim_start();
            continue;
        }
        let hashes = s.chars().take_while(|&c| c == '#').count();
        if hashes > 0 && hashes <= 6 && s[hashes..].chars().next().is_some_and(char::is_whitespace)
        {
            s = s[hashes..].trim_start();
            continue;
        }
        if (s.starts_with('-') || s.starts_with('*'))
            && s[1..].chars().next().is_some_and(char::is_whitespace)
        {
            s = s[1..].trim_start();
            continue;
        }
        if s == before {
            break;
        }
    }
    s = s.trim_start_matches(['*', '_', '`']).trim();
    if s.len() < VERIFICATION_PREFIX.len()
        || !s.as_bytes()[..VERIFICATION_PREFIX.len()]
            .eq_ignore_ascii_case(VERIFICATION_PREFIX.as_bytes())
    {
        return None;
    }
    let payload = s[VERIFICATION_PREFIX.len()..]
        .trim()
        .trim_end_matches(['`', '*', '_'])
        .trim_end();
    if payload.is_empty() {
        return None;
    }
    Some(payload.to_string())
}

fn verification_candidates(reply: &str) -> Vec<(bool, String)> {
    let mut fence = FenceTracker::new();
    let mut out = Vec::new();
    for raw_line in splitlines(reply) {
        let is_fence = fence.step(&raw_line);
        let in_fence = is_fence || fence.in_fence();
        if let Some(payload) = parse_verification_line(&raw_line) {
            out.push((in_fence, payload));
        }
    }
    out
}

/// Remove `VERIFICATION:` directive lines outside fenced code blocks.
pub fn strip_verification_lines(text: &str) -> String {
    let mut fence = FenceTracker::new();
    let mut kept = Vec::new();
    for raw_line in splitlines(text) {
        let is_fence = fence.step(&raw_line);
        let in_fence = is_fence || fence.in_fence();
        if !in_fence && parse_verification_line(&raw_line).is_some() {
            continue;
        }
        kept.push(raw_line);
    }
    kept.join("\n").trim().to_string()
}

fn parse_checks_payload(payload: &str) -> Option<Vec<(String, String)>> {
    let data: Value = serde_json::from_str(payload).ok()?;
    let entries = receipt_entries(&data)?;
    if entries.is_empty() {
        return None;
    }
    let mut checks = Vec::new();
    for entry in entries {
        if let Some(pair) = check_pair(&entry) {
            checks.push(pair);
            if checks.len() == MAX_CHECKS {
                break;
            }
        }
    }
    (!checks.is_empty()).then_some(checks)
}

/// Parse the last valid `VERIFICATION:` line from an agent reply (preferring outside fences).
pub fn parse_reply(reply: &str) -> Option<Vec<(String, String)>> {
    let candidates = verification_candidates(reply);
    for (in_fence, payload) in candidates.iter().rev() {
        if !in_fence && let Some(checks) = parse_checks_payload(payload) {
            return Some(checks);
        }
    }
    for (in_fence, payload) in candidates.iter().rev() {
        if *in_fence && let Some(checks) = parse_checks_payload(payload) {
            return Some(checks);
        }
    }
    None
}

/// Howard Hinnant's days-to-civil-date algorithm.
fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let mut year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = mp + if mp < 10 { 3 } else { -9 };
    if month <= 2 {
        year += 1;
    }
    (year, month, day)
}

/// Format `now` (or the current time) as `YYYY-MM-DDTHH:MM:SS+00:00`.
pub fn utc_timestamp(now: Option<SystemTime>) -> String {
    let moment = now.unwrap_or_else(SystemTime::now);
    let secs = match moment.duration_since(UNIX_EPOCH) {
        Ok(duration) => duration.as_secs() as i64,
        Err(err) => -(err.duration().as_secs() as i64),
    };
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    let hour = rem / 3_600;
    let minute = (rem % 3_600) / 60;
    let second = rem % 60;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}+00:00")
}

/// Build a receipt from an agent reply and the tree at `cwd`.
pub fn capture(reply: &str, cwd: &Path) -> Option<Receipt> {
    capture_with_time(reply, cwd, None)
}

/// Build a receipt using an explicit clock (for deterministic tests).
pub fn capture_with_time(reply: &str, cwd: &Path, now: Option<SystemTime>) -> Option<Receipt> {
    let checks = parse_reply(reply)?;
    let (tree, clean) = tree_digest(cwd)?;
    Some(Receipt {
        tree,
        checks,
        at: utc_timestamp(now),
        clean,
    })
}

fn receipt_payload(receipt: &Receipt) -> Value {
    let mut map = Map::new();
    map.insert("tree".to_string(), Value::String(receipt.tree.clone()));
    let checks: Vec<Value> = receipt
        .checks
        .iter()
        .map(|(command, result)| {
            Value::Array(vec![
                Value::String(command.clone()),
                Value::String(result.clone()),
            ])
        })
        .collect();
    map.insert("checks".to_string(), Value::Array(checks));
    map.insert("at".to_string(), Value::String(receipt.at.clone()));
    map.insert("clean".to_string(), Value::Bool(receipt.clean));
    Value::Object(map)
}

static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);

fn create_temp_file(root: &Path, target_name: &str) -> io::Result<(File, PathBuf)> {
    let pid = std::process::id();
    for _ in 0..1000 {
        let seq = TEMP_COUNTER.fetch_add(1, Ordering::Relaxed);
        let name = format!(".{target_name}.{pid}.{seq}.tmp");
        let path = root.join(name);
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
        {
            Ok(file) => return Ok((file, path)),
            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err),
        }
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "could not allocate a temporary receipt file",
    ))
}

/// Persist `receipt` atomically under `root` and return its path.
pub fn save(
    root: &Path,
    task_id: &str,
    receipt: &Receipt,
    secret: Option<&str>,
) -> io::Result<PathBuf> {
    fs::create_dir_all(root)?;
    let path = root.join(receipt_filename(task_id));
    let payload = receipt_payload(receipt);
    let document = match secret {
        Some(secret) => signed_document(secret, &payload),
        None => payload,
    };
    let mut rendered = serde_json::to_string_pretty(&document)
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    rendered.push('\n');

    let name = path
        .file_name()
        .and_then(OsStr::to_str)
        .unwrap_or("receipt.json");
    let (mut file, tmp_path) = create_temp_file(root, name)?;
    let result = (|| -> io::Result<()> {
        file.write_all(rendered.as_bytes())?;
        file.flush()?;
        file.sync_all()?;
        file.set_permissions(fs::Permissions::from_mode(0o600))?;
        fs::rename(&tmp_path, &path)?;
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(&tmp_path);
    }
    result.map(|()| path)
}

fn load_checks(raw: Option<&Value>) -> Option<Vec<(String, String)>> {
    let items = match raw? {
        Value::Array(items) => items,
        _ => return None,
    };
    let mut checks = Vec::new();
    for item in items.iter().take(MAX_CHECKS) {
        let pair = match item {
            Value::Array(pair) if pair.len() == 2 => (&pair[0], &pair[1]),
            _ => return None,
        };
        let command = pair.0.as_str()?;
        let result = pair.1.as_str()?;
        checks.push((
            truncate_chars(command, CHECK_TEXT_LIMIT),
            truncate_chars(result, CHECK_TEXT_LIMIT),
        ));
    }
    Some(checks)
}

fn verified_envelope(raw: &Value, secret: Option<&str>) -> Option<Value> {
    match secret {
        None => raw.is_object().then(|| raw.clone()),
        Some(secret) => verified_payload(secret, raw),
    }
}

/// Load a receipt for `task_id` if it is valid for the current tree.
pub fn load(root: &Path, task_id: &str, cwd: &Path, secret: Option<&str>) -> Option<Receipt> {
    let path = root.join(receipt_filename(task_id));
    let text = fs::read_to_string(path).ok()?;
    let raw: Value = serde_json::from_str(&text).ok()?;
    let data = verified_envelope(&raw, secret)?;
    let map = data.as_object()?;
    let tree = map.get("tree")?.as_str()?;
    let at = map.get("at")?.as_str()?;
    let clean = map.get("clean")?.as_bool()?;
    let checks = load_checks(map.get("checks"))?;
    if tree.is_empty() {
        return None;
    }
    let (current, _) = tree_digest(cwd)?;
    if current != tree {
        return None;
    }
    Some(Receipt {
        tree: tree.to_string(),
        checks,
        at: at.to_string(),
        clean,
    })
}

/// Remove the stored receipt for `task_id` from `root` (best effort).
pub fn clear(root: &Path, task_id: &str) -> bool {
    let path = root.join(receipt_filename(task_id));
    match fs::remove_file(&path) {
        Ok(()) => true,
        Err(err) if err.kind() == io::ErrorKind::NotFound => false,
        Err(err) => {
            tracing::warn!(path = %path.display(), %err, "verification: could not remove receipt");
            false
        }
    }
}

/// Return the markdown prompt block for `receipt` (`""` when `None`).
pub fn prompt_block(receipt: Option<&Receipt>) -> String {
    match receipt {
        None => String::new(),
        Some(receipt) => receipt.prompt_block(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const PAYLOAD_SIG: &str = "9d9a859eea9b71963f1762b5fbd0c4aa6974dca9b248fdd11901f811b1cd16e1";

    fn receipt_payload() -> Value {
        json!({
            "tree": "abc123",
            "checks": [["cargo test", "ok"], ["lint", "0 warnings"]],
            "at": "2026-01-02T03:04:05+00:00",
            "clean": false,
        })
    }

    #[test]
    fn canonical_json_is_sorted_compact_utf8() {
        let payload = receipt_payload();
        assert_eq!(
            String::from_utf8(canonical_bytes(&payload)).unwrap(),
            r#"{"at":"2026-01-02T03:04:05+00:00","checks":[["cargo test","ok"],["lint","0 warnings"]],"clean":false,"tree":"abc123"}"#
        );

        let nested = json!({
            "z": "é😀工具",
            "a": "line\n\t\"quote\"\\back\u{0001}\u{001f}",
            "arr": [3, {"b": true, "a": null}],
            "nested": {"y": "", "x": "ok"},
        });
        assert_eq!(
            String::from_utf8(canonical_bytes(&nested)).unwrap(),
            "{\"a\":\"line\\n\\t\\\"quote\\\"\\\\back\\u0001\\u001f\",\"arr\":[3,{\"a\":null,\"b\":true}],\"nested\":{\"x\":\"ok\",\"y\":\"\"},\"z\":\"é😀工具\"}"
        );
    }

    #[test]
    fn signs_full_hex_and_verifies_strictly() {
        let payload = receipt_payload();
        let sig = sign_payload("s3cr3t", &payload);
        assert_eq!(sig.len(), 64);
        assert_eq!(sig, PAYLOAD_SIG);
        assert!(verify_payload("s3cr3t", &payload, &sig));

        let mut tampered = payload.clone();
        tampered["clean"] = json!(true);
        assert!(!verify_payload("s3cr3t", &tampered, &sig));
        assert!(!verify_payload("wrong", &payload, &sig));
        assert!(!verify_payload("s3cr3t", &payload, &sig[..32]));
        assert!(!verify_payload("s3cr3t", &payload, &sig.to_uppercase()));
    }

    #[test]
    fn signed_document_round_trips_and_rejects_unsigned_or_bad() {
        let payload = receipt_payload();
        let doc = signed_document("s3cr3t", &payload);
        let keys: Vec<&str> = doc
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(keys, vec!["payload", "sig"]);
        assert_eq!(verified_payload("s3cr3t", &doc), Some(payload.clone()));
        assert_eq!(verified_payload("wrong", &doc), None);
        assert_eq!(verified_payload("s3cr3t", &payload), None);

        let mut bad = doc.clone();
        bad["sig"] = json!(PAYLOAD_SIG[..32].to_string());
        assert_eq!(verified_payload("s3cr3t", &bad), None);

        let mut missing = doc.clone();
        missing.as_object_mut().unwrap().remove("sig");
        assert_eq!(verified_payload("s3cr3t", &missing), None);
    }

    #[test]
    fn receipt_filename_sanitizes_and_caps() {
        assert_eq!(receipt_filename("task-1.a_b"), "task-1.a_b.json");
        assert_eq!(receipt_filename("a/b\\c d"), "a_b_c_d.json");
        assert_eq!(receipt_filename(""), "task.json");
        assert_eq!(receipt_filename("."), "task.json");
        assert_eq!(receipt_filename(".."), "task.json");
        assert_eq!(receipt_filename(&"x".repeat(200)).len(), 128 + 5);
    }

    #[test]
    fn parse_reply_prefers_outside_fence_last_valid_and_skips_bad_pairs() {
        let reply = "Example:\n~~~text\nVERIFICATION: [[\"fake\", \"skip\"]]\n~~~\n\n**VERIFICATION: [[\"cargo fmt\", \"ok\"]]**\n- VERIFICATION: [[\"cargo test\", \"10 passed\"], [\"bad\"]]";
        assert_eq!(
            parse_reply(reply),
            Some(vec![("cargo test".to_string(), "10 passed".to_string())])
        );
        let stripped = strip_verification_lines(reply);
        assert!(stripped.contains("fake"));
        assert!(!stripped.contains("cargo fmt"));
        assert!(!stripped.contains("cargo test"));
    }
}
