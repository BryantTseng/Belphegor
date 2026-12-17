//! Signed access/proceed links and ACCESS_REQUEST block formatting.
//!
//! Mirrors `belphegor/approvals.py`: item parsing (`ACCESS_REQUEST:` remainder),
//! reason normalization, HMAC-signed `/access` + `/proceed` links, and the
//! canonical access-request / proceed blocks. The public block builders resolve
//! the approval base URL and `WEBHOOK_SECRET` from the process environment at
//! call time, matching the runner's other signed links.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use crate::preview_support::CommentRow;
use crate::repository::report_store::{constant_time_eq, form_urlencode, hmac_sha256_hex};

pub const ACCESS_REQUEST_HEAD: &str = "🔐 Access requested:";
pub const ACCESS_COLOR: &str = "7e57c2";

// ---------- environment ----------

/// Approval base URL from env, falling back to the configured public URL and
/// then `http://localhost:<port>` (`approvals.py:234-236`).
pub fn approval_base_for_env(env: &HashMap<String, String>, config_public_url: &str) -> String {
    for key in ["BELPHEGOR_APPROVAL_BASE", "BELPHEGOR_PUBLIC_URL"] {
        if let Some(value) = env.get(key) {
            let value = value.trim();
            if !value.is_empty() {
                return value.to_string();
            }
        }
    }
    let public_url = config_public_url.trim();
    if !public_url.is_empty() {
        return public_url.to_string();
    }
    let port = env
        .get("BELPHEGOR_PORT")
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| "8787".to_string());
    format!("http://localhost:{port}")
}

/// `runtime.SECRET` (`WEBHOOK_SECRET`, empty when unset).
pub fn webhook_secret_for(env: &HashMap<String, String>) -> String {
    env.get("WEBHOOK_SECRET").cloned().unwrap_or_default()
}

/// `runtime.ENV["BELPHEGOR_PUBLIC_URL"]` (with the runner's approval override).
fn approval_base() -> String {
    let env: HashMap<String, String> = std::env::vars().collect();
    approval_base_for_env(&env, "")
}

fn webhook_secret() -> String {
    std::env::var("WEBHOOK_SECRET").unwrap_or_default()
}

/// Kinds declared in `[tools.<name>]` and available on this machine.
fn available_access_kinds() -> Vec<String> {
    available_access_kinds_for(&config_file_path())
}

/// Available declared access kinds for an explicit config file.
pub fn available_access_kinds_for(config_file: &Path) -> Vec<String> {
    crate::tools::available_tool_specs(config_file)
        .into_iter()
        .map(|tool| tool.kind)
        .collect()
}

fn config_file_path() -> PathBuf {
    let raw = std::env::var("BELPHEGOR_CONFIG_FILE")
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| "~/.config/belphegor/config.toml".to_string());
    if let Some(rest) = raw.strip_prefix("~/")
        && let Ok(home) = std::env::var("HOME")
    {
        return PathBuf::from(home).join(rest);
    }
    PathBuf::from(raw)
}

// ---------- item parsing ----------

/// Parse the remainder of an `ACCESS_REQUEST:` line into items/errors.
pub fn parse_access_items(raw: &str) -> (Vec<String>, Vec<String>) {
    parse_access_items_known(raw, &available_access_kinds())
}

/// Like [`parse_access_items`] using an explicit config file (runtime env).
pub fn parse_access_items_for_config(raw: &str, config_file: &Path) -> (Vec<String>, Vec<String>) {
    parse_access_items_known(raw, &available_access_kinds_for(config_file))
}

pub fn parse_access_items_known(raw: &str, known: &[String]) -> (Vec<String>, Vec<String>) {
    let Some(tokens) = leading_access_items(raw) else {
        return scan_known_access_items(raw, known);
    };
    let mut items: Vec<String> = Vec::new();
    let mut errors: Vec<String> = Vec::new();
    for token in tokens {
        match normalize_access_item(&token, known) {
            Ok(item) => items.push(item),
            Err(error) => errors.push(error),
        }
    }
    (items, errors)
}

fn normalize_access_item(item: &str, known: &[String]) -> Result<String, String> {
    let item = item.trim().trim_matches('`').to_lowercase();
    if let Some((kind, _)) = item.split_once(':') {
        return Err(format!(
            "`{item}`: access items are bare tool kinds; `{kind}:<variant>` is not supported"
        ));
    }
    if !known.iter().any(|candidate| candidate == &item) {
        return Err(format!("`{item}`: unknown or disabled access type"));
    }
    Ok(item)
}

fn leading_access_items(raw: &str) -> Option<Vec<String>> {
    let text =
        raw.trim_start_matches(|c: char| c.is_whitespace() || matches!(c, '*' | '>' | '_' | '~'));
    let bytes = text.as_bytes();
    let mut tokens: Vec<String> = Vec::new();
    let mut pos = 0;
    loop {
        let Some((token, end)) = access_token_at(text, pos) else {
            return if tokens.is_empty() {
                None
            } else {
                Some(tokens)
            };
        };
        tokens.push(token);
        pos = end;
        let mut j = pos;
        while j < bytes.len() && matches!(bytes[j], b' ' | b'\t') {
            j += 1;
        }
        if j < bytes.len() && bytes[j] == b',' {
            pos = j + 1;
            while pos < bytes.len() && matches!(bytes[pos], b' ' | b'\t') {
                pos += 1;
            }
            continue;
        }
        if j >= bytes.len() {
            return Some(tokens);
        }
        let next = text[j..].chars().next()?;
        if "\n\r.;!)]}(—–-".contains(next) {
            return Some(tokens);
        }
        return None;
    }
}

fn access_token_at(text: &str, pos: usize) -> Option<(String, usize)> {
    let mut rest = &text[pos..];
    if let Some(stripped) = rest.strip_prefix('`') {
        rest = stripped;
    }
    let (body, consumed) = take_access_body(rest)?;
    let mut token = body.to_string();
    rest = &rest[consumed..];
    if let Some(after_colon) = rest.strip_prefix(':')
        && let Some((variant, variant_len)) = take_access_body(after_colon)
    {
        token.push(':');
        token.push_str(variant);
        rest = &after_colon[variant_len..];
    }
    if let Some(stripped) = rest.strip_prefix('`') {
        rest = stripped;
    }
    Some((token, text.len() - rest.len()))
}

/// One `<kind>` / `<kind>:<variant>` body: alnum first+last, inner `[A-Za-z0-9_.-]`.
fn take_access_body(text: &str) -> Option<(&str, usize)> {
    let first = text.chars().next()?;
    if !first.is_ascii_alphanumeric() {
        return None;
    }
    let mut end = 0;
    for (index, ch) in text.char_indices() {
        if !(ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '-')) {
            break;
        }
        end = index + ch.len_utf8();
    }
    let body = text[..end].trim_end_matches(|c: char| !c.is_ascii_alphanumeric());
    if body.is_empty() {
        return None;
    }
    Some((body, body.len()))
}

/// Fallback: known tool kinds anywhere in `raw` (word-bounded).
fn scan_known_access_items(raw: &str, known: &[String]) -> (Vec<String>, Vec<String>) {
    let haystack = raw.to_ascii_lowercase();
    let bytes = haystack.as_bytes();
    let mut found: Vec<(usize, String)> = Vec::new();
    for kind in known {
        let needle = kind.to_ascii_lowercase();
        if needle.is_empty() {
            continue;
        }
        let mut from = 0;
        while let Some(offset) = haystack[from..].find(&needle) {
            let start = from + offset;
            let end = start + needle.len();
            let before_ok = start == 0
                || !{
                    let previous = bytes[start - 1];
                    previous.is_ascii_alphanumeric() || matches!(previous, b'_' | b':' | b'-')
                };
            let after_ok = match bytes.get(end) {
                None => true,
                Some(byte) => !(byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-')),
            };
            if before_ok && after_ok {
                found.push((start, kind.to_string()));
                break;
            }
            from = start + needle.len().max(1);
        }
    }
    found.sort_by_key(|(position, _)| *position);
    let mut items: Vec<String> = Vec::new();
    let mut errors: Vec<String> = Vec::new();
    for (_position, kind) in found {
        match normalize_access_item(&kind, known) {
            Ok(item) => items.push(item),
            Err(error) => errors.push(error),
        }
    }
    (items, errors)
}

// ---------- user access decisions ----------

/// Parsed `approve` / `deny` user comment command.
pub fn parse_access_command(text: &str) -> Option<(String, Vec<String>)> {
    let trimmed = text.trim_start();
    for action in ["approve", "deny"] {
        if let Some(head) = trimmed.get(..action.len())
            && head.eq_ignore_ascii_case(action)
        {
            let rest = &trimmed[action.len()..];
            let boundary = rest
                .chars()
                .next()
                .is_none_or(|ch| !(ch.is_alphanumeric() || ch == '_'));
            if !boundary {
                continue;
            }
            let items = rest
                .split(|ch: char| ch == ',' || ch.is_whitespace())
                .filter(|token| !token.is_empty())
                .map(str::to_string)
                .collect();
            return Some((action.to_string(), items));
        }
    }
    None
}

/// Items advertised by the newest bot access-request comment.
pub fn latest_access_request(comments: &[CommentRow], marker: &str) -> Vec<String> {
    latest_access_request_at(comments, marker)
        .map(|(_, items)| items)
        .unwrap_or_default()
}

fn latest_access_request_at(comments: &[CommentRow], marker: &str) -> Option<(usize, Vec<String>)> {
    for (index, comment) in comments.iter().enumerate().rev() {
        if !comment.is_bot {
            continue;
        }
        let Some((_, rest)) = comment.body_text.split_once(marker) else {
            continue;
        };
        let line = rest.lines().next().unwrap_or("");
        let items = if let Some(tokens) = leading_access_items(line) {
            tokens
        } else {
            line.split(',')
                .map(str::trim)
                .filter(|token| !token.is_empty())
                .map(str::to_string)
                .collect()
        };
        let items = items
            .into_iter()
            .map(|item| item.trim().trim_matches('`').trim().to_lowercase())
            .filter(|item| !item.is_empty())
            .collect();
        return Some((index, items));
    }
    None
}

fn looks_like_pr_link_body(body: &str) -> bool {
    body.lines().any(|line| {
        let text = line.trim();
        text.starts_with('🔗') || text.to_ascii_lowercase().starts_with("pull request:")
    })
}

fn access_request_open(comments: &[CommentRow], request_index: usize) -> bool {
    comments[request_index + 1..].iter().all(|comment| {
        if comment.is_bot {
            looks_like_pr_link_body(&comment.body_text)
        } else {
            parse_access_command(&comment.body_text).is_some()
        }
    })
}

/// Result of applying pending access commands: items to grant and prompt notes.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct AccessDecisions {
    pub notes: Vec<String>,
    pub granted: Vec<String>,
}

fn push_note(notes: &mut Vec<String>, note: String) {
    if !notes.contains(&note) {
        notes.push(note);
    }
}

/// Apply pending `approve` / `deny` user comments against the latest open request.
pub fn apply_access_decisions(
    comments: &[CommentRow],
    pending: &[String],
    known: &[String],
) -> AccessDecisions {
    let mut decisions = AccessDecisions::default();
    let latest = latest_access_request_at(comments, ACCESS_REQUEST_HEAD);
    let latest_items = latest
        .as_ref()
        .map(|(_, items)| items.clone())
        .unwrap_or_default();
    let open = latest
        .as_ref()
        .is_some_and(|(index, _)| access_request_open(comments, *index));

    for text in pending {
        let Some((action, explicit)) = parse_access_command(text) else {
            continue;
        };
        let raw_items: Vec<String> = if explicit.is_empty() {
            latest_items.clone()
        } else {
            explicit
        };
        if action == "deny" {
            if raw_items.is_empty() {
                if latest.is_none() {
                    push_note(
                        &mut decisions.notes,
                        "The user DENIED access: the request. Continue without it or explain what you can't do."
                            .to_string(),
                    );
                }
                continue;
            }
            if !open {
                continue;
            }
            let denied: Vec<String> = raw_items
                .iter()
                .map(|item| item.trim().trim_matches('`').trim().to_lowercase())
                .filter(|item| !item.is_empty() && latest_items.contains(item))
                .collect();
            if denied.is_empty() {
                continue;
            }
            push_note(
                &mut decisions.notes,
                format!(
                    "The user DENIED access: {}. Continue without it or explain what you can't do.",
                    denied.join(", ")
                ),
            );
            continue;
        }

        if raw_items.is_empty() && latest.is_none() {
            continue;
        }
        let mut errors: Vec<String> = Vec::new();
        if !open {
            push_note(
                &mut decisions.notes,
                "These approvals were rejected by the bridge: the access request was already answered or superseded"
                    .to_string(),
            );
            continue;
        }
        let mut granted_now: Vec<String> = Vec::new();
        for raw in &raw_items {
            match normalize_access_item(raw, known) {
                Err(error) => errors.push(error),
                Ok(item) => {
                    if !latest_items.contains(&item) {
                        errors.push(format!("`{item}`: not part of the latest access request"));
                    } else if !granted_now.contains(&item) {
                        granted_now.push(item);
                    }
                }
            }
        }
        if !granted_now.is_empty() {
            push_note(
                &mut decisions.notes,
                format!(
                    "The user APPROVED access: {}. It is available in this run.",
                    granted_now.join(", ")
                ),
            );
            for item in granted_now {
                if !decisions.granted.contains(&item) {
                    decisions.granted.push(item);
                }
            }
        }
        if !errors.is_empty() {
            push_note(
                &mut decisions.notes,
                format!(
                    "These approvals were rejected by the bridge: {}",
                    errors.join("; ")
                ),
            );
        }
    }
    decisions
}

/// Collapse whitespace and truncate an access reason to 300 characters.
pub fn normalize_access_reason(reason: &str) -> String {
    reason
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(300)
        .collect()
}

// ---------- signed links ----------

/// Explicit-secret access signature (first 32 hex chars).
pub fn sign_access(
    secret: &str,
    task_id: &str,
    request_comment_id: &str,
    action: &str,
    items: &[String],
) -> String {
    let msg = format!(
        "{task_id}|{request_comment_id}|{action}|{}",
        items.join(",")
    );
    hmac_sha256_hex(secret, &msg)[..32].to_string()
}

/// Constant-time verification of an access signature.
pub fn verify_access_sig(
    secret: &str,
    task_id: &str,
    request_comment_id: &str,
    action: &str,
    items: &[String],
    sig: &str,
) -> bool {
    constant_time_eq(
        sig.as_bytes(),
        sign_access(secret, task_id, request_comment_id, action, items).as_bytes(),
    )
}

pub fn access_link_with(
    base: &str,
    secret: &str,
    task_id: &str,
    request_comment_id: &str,
    action: &str,
    items: &[String],
) -> String {
    let joined = items.join(",");
    let signature = sign_access(secret, task_id, request_comment_id, action, items);
    let query = form_urlencode(&[
        ("t", task_id),
        ("c", request_comment_id),
        ("a", action),
        ("i", &joined),
        ("s", &signature),
    ]);
    format!("{base}/access?{query}")
}

/// Build a signed `/access` link from the process environment.
pub fn access_link(
    task_id: &str,
    request_comment_id: &str,
    action: &str,
    items: &[String],
) -> String {
    access_link_with(
        &approval_base(),
        &webhook_secret(),
        task_id,
        request_comment_id,
        action,
        items,
    )
}

/// Build the canonical ACCESS_REQUEST block (links resolved from the env).
pub fn access_request_block(
    task_id: &str,
    request_comment_id: &str,
    items: &[String],
    reason: Option<&str>,
) -> String {
    access_request_block_with(
        &approval_base(),
        &webhook_secret(),
        task_id,
        request_comment_id,
        items,
        reason.unwrap_or(""),
    )
}

/// Canonical ACCESS_REQUEST block signed from the runtime env/config snapshot.
pub fn access_request_block_for_env(
    env: &HashMap<String, String>,
    config_public_url: &str,
    task_id: &str,
    request_comment_id: &str,
    items: &[String],
    reason: Option<&str>,
) -> String {
    access_request_block_with(
        &approval_base_for_env(env, config_public_url),
        &webhook_secret_for(env),
        task_id,
        request_comment_id,
        items,
        reason.unwrap_or(""),
    )
}

fn access_request_block_with(
    base: &str,
    secret: &str,
    task_id: &str,
    request_comment_id: &str,
    items: &[String],
    reason: &str,
) -> String {
    let mut links = vec![format!(
        "[✅ Approve all]({})",
        access_link_with(base, secret, task_id, request_comment_id, "approve", items)
    )];
    if items.len() > 1 {
        for item in items {
            links.push(format!(
                "[✅ Approve `{item}`]({})",
                access_link_with(
                    base,
                    secret,
                    task_id,
                    request_comment_id,
                    "approve",
                    std::slice::from_ref(item)
                )
            ));
        }
    }
    links.push(format!(
        "[❌ Deny]({})",
        access_link_with(base, secret, task_id, request_comment_id, "deny", items)
    ));

    let display = items
        .iter()
        .map(|item| format!("`{item}`"))
        .collect::<Vec<_>>()
        .join(", ");
    let mut block = format!("\n\n---\n### {ACCESS_REQUEST_HEAD} {display}");
    let reason = normalize_access_reason(reason);
    if !reason.is_empty() {
        block.push_str(&format!("\n\n_Why:_ {reason}"));
    }
    block.push_str("\n\n");
    block.push_str(&links.join(" · "));
    block.push_str("\n\n*or reply `approve`, `approve <item>`, `deny`*");
    block
}

/// Explicit-secret proceed signature (first 32 hex chars).
pub fn sign_proceed(secret: &str, task_id: &str, plan_comment_id: &str) -> String {
    let msg = format!("{task_id}|{plan_comment_id}|proceed");
    hmac_sha256_hex(secret, &msg)[..32].to_string()
}

/// Constant-time verification of a proceed signature.
pub fn verify_proceed_sig(secret: &str, task_id: &str, plan_comment_id: &str, sig: &str) -> bool {
    constant_time_eq(
        sig.as_bytes(),
        sign_proceed(secret, task_id, plan_comment_id).as_bytes(),
    )
}

/// Explicit-secret signed `/proceed` link.
pub fn proceed_link_with(base: &str, secret: &str, task_id: &str, plan_comment_id: &str) -> String {
    let signature = sign_proceed(secret, task_id, plan_comment_id);
    let query = form_urlencode(&[("t", task_id), ("c", plan_comment_id), ("s", &signature)]);
    format!("{base}/proceed?{query}")
}

/// Explicit-secret setup signature (first 32 hex chars).
pub fn sign_setup(secret: &str, task_id: &str) -> String {
    let msg = format!("setup|{task_id}");
    hmac_sha256_hex(secret, &msg)[..32].to_string()
}

/// Constant-time verification of a setup signature.
pub fn verify_setup_sig(secret: &str, task_id: &str, sig: &str) -> bool {
    constant_time_eq(sig.as_bytes(), sign_setup(secret, task_id).as_bytes())
}

/// Explicit-secret signed `/setup` link.
pub fn setup_link_with(base: &str, secret: &str, task_id: &str) -> String {
    let signature = sign_setup(secret, task_id);
    let query = form_urlencode(&[("t", task_id), ("s", &signature)]);
    format!("{base}/setup?{query}")
}

/// Alias for [`setup_link_with`].
pub fn setup_link(base: &str, secret: &str, task_id: &str) -> String {
    setup_link_with(base, secret, task_id)
}

fn proceed_block_with(base: &str, secret: &str, task_id: &str, plan_comment_id: &str) -> String {
    let url = proceed_link_with(base, secret, task_id, plan_comment_id);
    format!("\n\n---\n**Ready to implement?** [🚀 Do it]({url})\n\n*or reply `do it`*")
}

/// Build the plan-approval block (links resolved from the process environment).
pub fn proceed_block(task_id: &str, plan_comment_id: &str) -> String {
    proceed_block_with(
        &approval_base(),
        &webhook_secret(),
        task_id,
        plan_comment_id,
    )
}

/// Plan-approval block signed from the runtime env/config snapshot.
pub fn proceed_block_for_env(
    env: &HashMap<String, String>,
    config_public_url: &str,
    task_id: &str,
    plan_comment_id: &str,
) -> String {
    proceed_block_with(
        &approval_base_for_env(env, config_public_url),
        &webhook_secret_for(env),
        task_id,
        plan_comment_id,
    )
}

// ---------- automatic pre-PR request ----------

/// Gates for the bridge's automatic pre-PR access request.
pub struct AutoPrAccessGate {
    pub status: String,
    pub plan_only: bool,
    pub has_repo: bool,
    pub commits_ahead: Option<i64>,
    pub pr_present: bool,
    pub granted: Vec<String>,
    pub available: bool,
    pub prior_request: bool,
    pub branch: String,
}

/// Reason to auto-request `item` for an unpushed DONE implementation run.
pub fn auto_pr_access_reason(item: &str, gate: &AutoPrAccessGate) -> Option<String> {
    if gate.status.trim().to_uppercase() != "DONE" {
        return None;
    }
    if gate.plan_only || !gate.has_repo {
        return None;
    }
    let commits = gate.commits_ahead.filter(|count| *count > 0)?;
    if gate.pr_present {
        return None;
    }
    let target = item.trim().trim_matches('`').to_lowercase();
    if gate
        .granted
        .iter()
        .any(|granted| granted.trim().trim_matches('`').to_lowercase() == target)
    {
        return None;
    }
    if !gate.available || gate.prior_request {
        return None;
    }
    let branch = gate.branch.trim().trim_matches('`');
    let label = if branch.is_empty() { "HEAD" } else { branch };
    let noun = if commits == 1 { "commit" } else { "commits" };
    Some(format!(
        "Push `{label}` and open the PR for {commits} {noun}."
    ))
}

/// True when a bot access-request body already asked for `item`.
pub fn has_prior_access_request(bot_bodies: &[&str], item: &str, known: &[String]) -> bool {
    let target = item.trim().trim_matches('`').to_lowercase();
    if target.is_empty() {
        return false;
    }
    for body in bot_bodies {
        for remainder in body.split(ACCESS_REQUEST_HEAD).skip(1) {
            let (items, _errors) = parse_access_items_known(remainder, known);
            if items
                .iter()
                .any(|candidate| candidate.trim().trim_matches('`').to_lowercase() == target)
            {
                return true;
            }
        }
    }
    false
}

// ---------- granted credentials / gh fence ----------

/// `approvals.pr_access_tool(env)`: first declared+available tool with `opens_pr`.
pub fn pr_access_tool(config_file: &Path) -> Option<String> {
    crate::tools::available_tool_specs(config_file)
        .into_iter()
        .find(|tool| tool.opens_pr)
        .map(|tool| tool.kind)
}

/// `approvals.credentials_for` (`approvals.py:518-532`): turn granted access
/// items into env vars using the declared tools. Returns `(env, errors)`.
pub fn credentials_for(
    granted: &[String],
    tmpdir: &Path,
    config_file: &Path,
) -> (HashMap<String, String>, Vec<String>) {
    let tools = crate::tools::available_tool_specs(config_file);
    let mut env: HashMap<String, String> = HashMap::new();
    let mut errors: Vec<String> = Vec::new();
    for item in granted {
        let normalized = item.trim().trim_matches('`').to_lowercase();
        let kind = normalized.split(':').next().unwrap_or("");
        let Some(tool) = tools.iter().find(|tool| tool.kind == kind) else {
            errors.push(format!("`{item}`: disabled on this machine"));
            continue;
        };
        match tool.credentials(tmpdir) {
            Ok(values) => {
                for (key, value) in values {
                    env.insert(key, value);
                }
            }
            Err(err) => {
                let message = format!("`{item}`: {}", err.trim());
                errors.push(message.trim().chars().take(300).collect());
            }
        }
    }
    (env, errors)
}

/// `approvals.gh_fence_env` (`approvals.py:535-556`): blank `gh` credentials
/// unless a `gh`/`opens_pr` tool was granted.
pub fn gh_fence_env(
    granted: &[String],
    tmpdir: &Path,
    config_file: &Path,
) -> HashMap<String, String> {
    let mut pr_kinds: HashSet<String> = ["gh".to_string()].into_iter().collect();
    for tool in crate::tools::available_tool_specs(config_file) {
        if tool.opens_pr {
            pr_kinds.insert(tool.kind);
        }
    }
    for item in granted {
        let normalized = item.trim().trim_matches('`').to_lowercase();
        let kind = normalized.split(':').next().unwrap_or("");
        if pr_kinds.contains(kind) {
            return HashMap::new();
        }
    }
    HashMap::from([
        (
            "GH_CONFIG_DIR".to_string(),
            tmpdir.to_string_lossy().to_string(),
        ),
        ("GH_TOKEN".to_string(), String::new()),
        ("GITHUB_TOKEN".to_string(), String::new()),
        ("GH_ENTERPRISE_TOKEN".to_string(), String::new()),
    ])
}

#[cfg(test)]
mod tests {
    use super::*;

    fn known() -> Vec<String> {
        ["gh", "deploy", "azure"]
            .iter()
            .map(|kind| kind.to_string())
            .collect()
    }

    fn strings(items: &[&str]) -> Vec<String> {
        items.iter().map(|item| item.to_string()).collect()
    }

    #[test]
    fn parses_leading_lists_and_ignores_trailing_prose() {
        assert_eq!(
            parse_access_items_known("gh — to push `kanban/x` and open the fix pr.", &known()),
            (strings(&["gh"]), Vec::new())
        );
        assert_eq!(
            parse_access_items_known("gh, deploy — deploy the stack", &known()),
            (strings(&["gh", "deploy"]), Vec::new())
        );
        assert_eq!(
            parse_access_items_known("`gh` (to open a PR)", &known()),
            (strings(&["gh"]), Vec::new())
        );
        assert_eq!(
            parse_access_items_known("`gh`, `deploy`", &known()),
            (strings(&["gh", "deploy"]), Vec::new())
        );
        assert_eq!(
            parse_access_items_known("** `gh`", &known()),
            (strings(&["gh"]), Vec::new())
        );
    }

    #[test]
    fn unknown_and_variant_tokens_are_errors() {
        let (items, errors) = parse_access_items_known("foo", &known());
        assert!(items.is_empty());
        assert_eq!(errors.len(), 1);
        assert!(errors[0].contains("foo"));

        let (items, errors) = parse_access_items_known("gh, nope — do it", &known());
        assert_eq!(items, strings(&["gh"]));
        assert_eq!(errors.len(), 1);
        assert!(errors[0].contains("nope"));

        let (items, errors) = parse_access_items_known("aws:prod", &known());
        assert!(items.is_empty());
        assert!(errors[0].contains("bare tool kinds"));
    }

    #[test]
    fn falls_back_to_scanning_known_kinds() {
        assert_eq!(
            parse_access_items_known("please grant me gh access", &known()),
            (strings(&["gh"]), Vec::new())
        );
        assert_eq!(
            parse_access_items_known("push through the build", &known()),
            (Vec::new(), Vec::new())
        );
    }

    #[test]
    fn reason_is_collapsed_and_truncated() {
        assert_eq!(
            normalize_access_reason("  Push\n\t the   branch  "),
            "Push the branch"
        );
        assert_eq!(normalize_access_reason(&"x".repeat(400)).len(), 300);
        assert_eq!(
            normalize_access_reason(&format!("{} ", "word".repeat(100))).len(),
            300
        );
    }

    #[test]
    fn access_link_is_signed_and_quote_plus_encoded() {
        let items = strings(&["gh", "deploy"]);
        let link = access_link_with("http://b", "s", "t 1", "c1", "approve", &items);
        let signature = sign_access("s", "t 1", "c1", "approve", &items);
        assert_eq!(signature.len(), 32);
        assert_eq!(
            link,
            format!("http://b/access?t=t+1&c=c1&a=approve&i=gh%2Cdeploy&s={signature}")
        );
    }

    #[test]
    fn access_block_marker_reason_and_links() {
        let items = strings(&["deploy"]);
        let block = access_request_block_with("http://b", "s", "t1", "c1", &items, "");
        let head = block
            .lines()
            .find(|line| line.contains(ACCESS_REQUEST_HEAD))
            .unwrap();
        assert_eq!(head, "### 🔐 Access requested: `deploy`");
        assert_eq!(block.matches(ACCESS_REQUEST_HEAD).count(), 1);
        assert!(!block.contains("_Why:_"));
        assert!(block.contains("[✅ Approve all](http://b/access?"));
        assert!(block.contains("[❌ Deny](http://b/access?"));
        assert!(block.ends_with("*or reply `approve`, `approve <item>`, `deny`*"));

        let block = access_request_block_with(
            "http://b",
            "s",
            "t1",
            "c1",
            &strings(&["gh", "deploy"]),
            "Need it.",
        );
        assert!(block.contains("\n\n_Why:_ Need it."));
        assert!(block.contains("[✅ Approve `gh`]("));
        assert!(block.contains("[✅ Approve `deploy`]("));
        assert_eq!(block.matches("[✅ Approve").count(), 3);
    }

    #[test]
    fn priority_reason_truncates_after_normalization() {
        let block = access_request_block_with(
            "http://b",
            "s",
            "t1",
            "c1",
            &strings(&["gh"]),
            &"word ".repeat(100),
        );
        let why = block
            .lines()
            .find(|line| line.starts_with("_Why:_"))
            .unwrap();
        assert!(why.len() <= "_Why:_ ".len() + 300);
    }

    #[test]
    fn proceed_block_is_signed() {
        let block = proceed_block_with("http://b", "s", "t1", "ph1");
        let signature = sign_proceed("s", "t1", "ph1");
        assert!(block.contains(&format!(
            "**Ready to implement?** [🚀 Do it](http://b/proceed?t=t1&c=ph1&s={signature})"
        )));
        assert!(block.ends_with("*or reply `do it`*"));
    }

    #[test]
    fn automatic_reason_requires_every_gate() {
        let gate = |status: &str,
                    commits: Option<i64>,
                    granted: Vec<String>,
                    available: bool,
                    prior: bool| AutoPrAccessGate {
            status: status.to_string(),
            plan_only: false,
            has_repo: true,
            commits_ahead: commits,
            pr_present: false,
            granted,
            available,
            prior_request: prior,
            branch: "fix/x".to_string(),
        };
        assert_eq!(
            auto_pr_access_reason("gh", &gate("DONE", Some(1), vec![], true, false)),
            Some("Push `fix/x` and open the PR for 1 commit.".to_string())
        );
        assert_eq!(
            auto_pr_access_reason("gh", &gate("DONE", Some(2), vec![], true, false)),
            Some("Push `fix/x` and open the PR for 2 commits.".to_string())
        );
        for blocked in [
            gate("NEEDS_INPUT", Some(1), vec![], true, false),
            gate("DONE", None, vec![], true, false),
            gate("DONE", Some(0), vec![], true, false),
            gate("DONE", Some(1), strings(&["gh"]), true, false),
            gate("DONE", Some(1), vec![], false, false),
            gate("DONE", Some(1), vec![], true, true),
        ] {
            assert!(auto_pr_access_reason("gh", &blocked).is_none());
        }
    }

    fn comment_row(body: &str, is_bot: bool) -> CommentRow {
        CommentRow {
            body_text: body.to_string(),
            is_bot,
        }
    }

    fn request_row(items: &[&str]) -> CommentRow {
        let display = items
            .iter()
            .map(|item| format!("`{item}`"))
            .collect::<Vec<_>>()
            .join(", ");
        comment_row(&format!("report\n{ACCESS_REQUEST_HEAD} {display}"), true)
    }

    #[test]
    fn access_decisions_apply_approve_deny_subset_and_stale() {
        let known = known();
        let comments = vec![
            comment_row("earlier", true),
            request_row(&["gh", "deploy"]),
            comment_row("approve", false),
        ];
        let decisions = apply_access_decisions(&comments, &["approve".to_string()], &known);
        assert_eq!(decisions.granted, strings(&["gh", "deploy"]));
        assert!(
            decisions.notes[0].contains("The user APPROVED access: gh, deploy"),
            "{:?}",
            decisions.notes
        );

        let decisions = apply_access_decisions(&comments, &["approve gh".to_string()], &known);
        assert_eq!(decisions.granted, strings(&["gh"]));

        let decisions = apply_access_decisions(&comments, &["deny".to_string()], &known);
        assert!(decisions.granted.is_empty());
        assert!(
            decisions.notes[0].contains("The user DENIED access: gh, deploy"),
            "{:?}",
            decisions.notes
        );

        let decisions = apply_access_decisions(&comments, &["approve azure".to_string()], &known);
        assert!(decisions.granted.is_empty());
        assert!(
            decisions
                .notes
                .iter()
                .any(|note| note.contains("not part of"))
        );

        let stale = vec![
            request_row(&["gh"]),
            comment_row("approve gh", false),
            comment_row("never mind", false),
        ];
        let decisions = apply_access_decisions(&stale, &["approve gh".to_string()], &known);
        assert!(decisions.granted.is_empty());
        assert!(
            decisions
                .notes
                .iter()
                .any(|note| note.contains("superseded"))
        );
    }

    #[test]
    fn access_command_requires_word_boundary_and_dedupes() {
        assert_eq!(
            parse_access_command("  Approve gh, deploy"),
            Some(("approve".to_string(), strings(&["gh", "deploy"])))
        );
        assert!(parse_access_command("approved the plan").is_none());
        assert!(parse_access_command("please approve").is_none());
        let known = known();
        let comments = vec![request_row(&["gh"])];
        let decisions = apply_access_decisions(
            &comments,
            &["approve gh".to_string(), "approve gh".to_string()],
            &known,
        );
        assert_eq!(decisions.granted, strings(&["gh"]));
        assert_eq!(decisions.notes.len(), 1);
    }

    #[test]
    fn prior_request_scans_every_marker_occurrence() {
        let known = known();
        assert!(has_prior_access_request(
            &["prose\n🔐 Access requested: `gh`, `deploy`\n"],
            "gh",
            &known
        ));
        assert!(!has_prior_access_request(
            &["🔐 Access requested: `deploy`"],
            "gh",
            &known
        ));
        assert!(!has_prior_access_request(&["just a report"], "gh", &known));
    }
}
