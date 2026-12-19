//! Pure parsing/formatting helpers for agent output.
//!
//! Handles status lines, `BRANCH:`/`TITLE:`/`CHECKLIST:`/`ATTACH:`/`ACCESS_REQUEST:`
//! directives, done-command matching, and the small text helpers the runner needs.
//! Implemented without the optional `regex` crate.

pub const SUBTASK_LIST_NAME: &str = "Subagents & Tasks";
pub const FOLLOWUPS_LIST_NAME: &str = "Follow-ups";
pub const RESERVED_CHECKLIST_NAMES: [&str; 2] = [SUBTASK_LIST_NAME, FOLLOWUPS_LIST_NAME];
pub const ACCESS_REQUEST_MARKER: &str = "ACCESS_REQUEST:";
pub const ATTACHMENTS_DIR_NAME: &str = ".kanban-attachments";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StatusQuality {
    Ok,
    Missing,
    Malformed,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StatusParse {
    pub body: String,
    pub status: String,
    pub quality: StatusQuality,
    pub raw_status: String,
}

/// Split text on the common line breaks: LF, CR, VT, FF, FS–RS, NEL, LS and PS.
pub(crate) fn split_lines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0usize;
    let mut iter = text.char_indices().peekable();
    while let Some((idx, ch)) = iter.next() {
        let is_break = matches!(
            ch,
            '\n' | '\r'
                | '\u{000b}'
                | '\u{000c}'
                | '\u{001c}'
                | '\u{001d}'
                | '\u{001e}'
                | '\u{0085}'
                | '\u{2028}'
                | '\u{2029}'
        );
        if !is_break {
            continue;
        }
        lines.push(&text[start..idx]);
        if ch == '\r' && matches!(iter.peek(), Some(&(_, '\n'))) {
            iter.next();
        }
        start = iter.peek().map_or(text.len(), |&(next_idx, _)| next_idx);
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// Collapse runs of three or more newlines to two, then trim surrounding whitespace.
pub(crate) fn collapse_blank_lines(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut run = 0usize;
    for ch in s.chars() {
        if ch == '\n' {
            run += 1;
            if run <= 2 {
                out.push('\n');
            }
        } else {
            run = 0;
            out.push(ch);
        }
    }
    out.trim().to_string()
}

/// Tracks fenced code blocks (```` ``` ```` and `~~~`), respecting fence
/// character, length >= 3, and CommonMark closing rules.
#[derive(Debug, Clone, Copy, Default)]
pub(crate) struct FenceTracker {
    fence: Option<(char, usize)>,
}

impl FenceTracker {
    pub(crate) fn new() -> Self {
        Self { fence: None }
    }

    pub(crate) fn in_fence(&self) -> bool {
        self.fence.is_some()
    }

    /// Inspect `line` and update fence state. Returns `true` if `line` is
    /// itself an opening or closing fence line.
    pub(crate) fn step(&mut self, line: &str) -> bool {
        let trimmed = line.trim_start_matches([' ', '\t']);
        let Some(first) = trimmed.chars().next() else {
            return false;
        };
        if first != '`' && first != '~' {
            return false;
        }
        let len = trimmed.chars().take_while(|&c| c == first).count();
        if len < 3 {
            return false;
        }
        let rest = &trimmed[len * first.len_utf8()..];
        match self.fence {
            None => {
                if first == '`' && rest.contains('`') {
                    return false;
                }
                self.fence = Some((first, len));
                true
            }
            Some((open_ch, open_len)) => {
                if first == open_ch && len >= open_len && rest.trim().is_empty() {
                    self.fence = None;
                    true
                } else {
                    false
                }
            }
        }
    }
}

fn skip_ws(s: &str, mut i: usize) -> usize {
    while i < s.len() {
        let ch = s[i..].chars().next().unwrap();
        if !ch.is_whitespace() {
            break;
        }
        i += ch.len_utf8();
    }
    i
}

/// Strip leading markdown quote/heading/list prefixes and surrounding wrapper
/// chars (`*`, `_`, `` ` ``) from a directive line, returning `(inner, stripped_wrappers)`.
fn unwrap_directive_line(line: &str) -> (&str, bool) {
    let mut s = line.trim();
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
    let had_wrapper = s.starts_with(['*', '_', '`']);
    if had_wrapper {
        s = s.trim_start_matches(['*', '_', '`']).trim_start();
        s = s.trim_end_matches(['*', '_', '`']).trim_end();
    }
    (s, had_wrapper)
}

/// Byte index right after `STATUS:` when the line matches `_STATUS_PREFIX_RE`.
fn status_after_colon(line: &str) -> Option<usize> {
    let mut i = skip_ws(line, 0);
    while i < line.len() {
        let ch = line[i..].chars().next().unwrap();
        if matches!(ch, '*' | '_' | '`' | '"' | '\'' | '>' | '#') {
            i += ch.len_utf8();
        } else if ch == '-'
            && line[i + 1..]
                .chars()
                .next()
                .is_some_and(char::is_whitespace)
        {
            i += 1;
        } else {
            break;
        }
    }
    i = skip_ws(line, i);
    let rest = &line[i..];
    if rest.len() < 6 || !rest.as_bytes()[..6].eq_ignore_ascii_case(b"STATUS") {
        return None;
    }
    i += 6;
    i = skip_ws(line, i);
    if line[i..].starts_with(':') {
        Some(i + 1)
    } else {
        None
    }
}

/// Full `_STATUS_LINE_RE` match, returning the raw token.
fn parse_status_line_token(line: &str) -> Option<String> {
    let mut i = status_after_colon(line)?;
    i = skip_ws(line, i);
    while i < line.len() {
        let ch = line[i..].chars().next().unwrap();
        if matches!(ch, '*' | '_' | '`' | '"' | '\'') {
            i += ch.len_utf8();
        } else {
            break;
        }
    }
    let token_start = i;
    while i < line.len() {
        let ch = line[i..].chars().next().unwrap();
        if ch.is_ascii_alphabetic() || ch == '_' {
            i += 1;
        } else {
            break;
        }
    }
    if i == token_start {
        return None;
    }
    let token = line[token_start..i].to_string();
    while i < line.len() {
        let ch = line[i..].chars().next().unwrap();
        if matches!(ch, '*' | '_' | '`' | '"' | '\'' | '.') {
            i += ch.len_utf8();
        } else {
            break;
        }
    }
    let after_token = skip_ws(line, i);
    if after_token == line.len() {
        return Some(token);
    }
    // Allow trailing parenthetical or dash note after whitespace, e.g. `STATUS: DONE (all green)`
    if after_token > i {
        let next = line[after_token..].chars().next().unwrap();
        if matches!(next, '(' | '-' | '—' | '–') {
            return Some(token);
        }
    }
    None
}

fn is_fence_line(line: &str) -> bool {
    let s = line.trim();
    let Some(first) = s.chars().next() else {
        return false;
    };
    if first != '`' && first != '~' {
        return false;
    }
    let len = s.chars().take_while(|&c| c == first).count();
    if len < 3 {
        return false;
    }
    let rest = &s[len * first.len_utf8()..];
    rest.chars()
        .all(|ch| ch == '-' || ch == '_' || ch.is_alphanumeric())
}

fn strip_status_body(lines: &[&str]) -> String {
    let mut body: Vec<&str> = lines.to_vec();
    while body.last().is_some_and(|line| line.trim().is_empty()) {
        body.pop();
    }
    let fence_count = body.iter().filter(|line| is_fence_line(line)).count();
    if fence_count % 2 == 1 && body.last().is_some_and(|line| is_fence_line(line)) {
        body.pop();
        while body.last().is_some_and(|line| line.trim().is_empty()) {
            body.pop();
        }
    }
    body.join("\n").trim_end().to_string()
}

fn find_status_line_index(lines: &[&str]) -> Option<usize> {
    let mut fence = FenceTracker::new();
    let mut in_fence = Vec::with_capacity(lines.len());
    for line in lines {
        let is_fence = fence.step(line);
        in_fence.push(is_fence || fence.in_fence());
    }
    if let Some(idx) = (0..lines.len())
        .rev()
        .find(|&i| !in_fence[i] && status_after_colon(lines[i]).is_some())
    {
        return Some(idx);
    }
    // Fallback: allow a final fenced `STATUS:` block when only blank/fence lines follow.
    (0..lines.len()).rev().find(|&i| {
        status_after_colon(lines[i]).is_some()
            && lines[i + 1..]
                .iter()
                .all(|line| line.trim().is_empty() || is_fence_line(line))
    })
}

/// Remove the last `STATUS:` line (preserving any lines after it) so downstream
/// directive extractors can still inspect the rest of the reply.
pub fn strip_status_line(text: &str) -> String {
    let lines = split_lines(text);
    let Some(idx) = find_status_line_index(&lines) else {
        return text.to_string();
    };
    let mut out: Vec<&str> = Vec::with_capacity(lines.len());
    out.extend_from_slice(&lines[..idx]);
    out.extend_from_slice(&lines[idx + 1..]);
    collapse_blank_lines(&out.join("\n"))
}

/// Locate the last `STATUS:` line and report quality explicitly.
pub fn parse_status_detail(text: &str) -> StatusParse {
    let lines = split_lines(text);
    let Some(idx) = find_status_line_index(&lines) else {
        return StatusParse {
            body: text.to_string(),
            status: "NEEDS_INPUT".to_string(),
            quality: StatusQuality::Missing,
            raw_status: String::new(),
        };
    };

    let token = parse_status_line_token(lines[idx]);
    let trailing_ok = lines[idx + 1..]
        .iter()
        .all(|line| line.trim().is_empty() || is_fence_line(line));
    let body = strip_status_body(&lines[..idx]);
    let Some(token) = token.filter(|_| trailing_ok) else {
        return StatusParse {
            body,
            status: "NEEDS_INPUT".to_string(),
            quality: StatusQuality::Malformed,
            raw_status: String::new(),
        };
    };

    let raw = token.to_ascii_uppercase();
    let mapped = match raw.as_str() {
        "DONE" => Some("DONE"),
        "NEEDS_INPUT" => Some("NEEDS_INPUT"),
        "BLOCKED" => Some("NEEDS_INPUT"),
        _ => None,
    };
    match mapped {
        Some(status) => StatusParse {
            body,
            status: status.to_string(),
            quality: StatusQuality::Ok,
            raw_status: raw,
        },
        None => StatusParse {
            body,
            status: "NEEDS_INPUT".to_string(),
            quality: StatusQuality::Malformed,
            raw_status: raw,
        },
    }
}

pub fn parse_status(text: &str) -> (String, String, StatusQuality) {
    let parsed = parse_status_detail(text);
    (parsed.body, parsed.status, parsed.quality)
}

pub fn split_status(text: &str) -> (String, String) {
    let parsed = parse_status_detail(text);
    (parsed.body, parsed.status)
}

fn parse_branch_line(line: &str) -> Option<String> {
    let (s, _) = unwrap_directive_line(line);
    if s.len() < 7 || !s.as_bytes()[..7].eq_ignore_ascii_case(b"branch:") {
        return None;
    }
    let rest = s[7..].trim().trim_matches(['`', '*', '_']);
    if rest.is_empty() || rest.chars().any(char::is_whitespace) {
        return None;
    }
    Some(rest.to_string())
}

/// Extract the last `BRANCH: <slug>` directive outside fenced code blocks.
pub fn extract_branch_directive(text: &str) -> (String, Option<String>) {
    let mut kept: Vec<&str> = Vec::new();
    let mut slug: Option<String> = None;
    let mut fence = FenceTracker::new();
    for line in split_lines(text) {
        if fence.step(line) || fence.in_fence() {
            kept.push(line);
            continue;
        }
        if let Some(found) = parse_branch_line(line) {
            slug = Some(found);
            continue;
        }
        kept.push(line);
    }
    (kept.join("\n"), slug)
}

fn parse_repos_line(line: &str) -> Option<Vec<String>> {
    let (s, _) = unwrap_directive_line(line);
    if s.len() < 6 || !s.as_bytes()[..6].eq_ignore_ascii_case(b"repos:") {
        return None;
    }
    let rest = s[6..].trim();
    if rest.is_empty() {
        return None;
    }
    let repos: Vec<String> = rest
        .split(',')
        .map(|part| part.trim().trim_matches(['`', '*', '_']))
        .filter(|name| !name.is_empty())
        .map(str::to_string)
        .collect();
    if repos.is_empty() {
        return None;
    }
    Some(repos)
}

/// Extract the last `REPOS: a, b` directive outside fenced code blocks.
pub fn extract_repos_directive(text: &str) -> (String, Option<Vec<String>>) {
    let mut kept: Vec<&str> = Vec::new();
    let mut repos: Option<Vec<String>> = None;
    let mut fence = FenceTracker::new();
    for line in split_lines(text) {
        if fence.step(line) || fence.in_fence() {
            kept.push(line);
            continue;
        }
        if let Some(found) = parse_repos_line(line) {
            repos = Some(found);
            continue;
        }
        kept.push(line);
    }
    (kept.join("\n"), repos)
}

fn parse_title_line(line: &str) -> Option<String> {
    let (s, _) = unwrap_directive_line(line);
    if s.len() < 6 || !s.as_bytes()[..6].eq_ignore_ascii_case(b"title:") {
        return None;
    }
    let collapsed = s[6..].split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.is_empty() {
        return None;
    }
    if collapsed.chars().count() > 120 {
        let truncated: String = collapsed.chars().take(120).collect();
        return Some(truncated.trim_end().to_string());
    }
    Some(collapsed)
}

/// Extract the last `TITLE: <title>` directive outside fenced code blocks.
pub fn extract_title_directive(text: &str) -> (String, Option<String>) {
    let mut kept: Vec<&str> = Vec::new();
    let mut title: Option<String> = None;
    let mut fence = FenceTracker::new();
    for line in split_lines(text) {
        if fence.step(line) || fence.in_fence() {
            kept.push(line);
            continue;
        }
        if let Some(found) = parse_title_line(line) {
            title = Some(found);
            continue;
        }
        kept.push(line);
    }
    (kept.join("\n"), title)
}

fn parse_pr_url_line(line: &str) -> Option<String> {
    let (s, _) = unwrap_directive_line(line);
    if s.len() < 7 || !s.as_bytes()[..7].eq_ignore_ascii_case(b"pr_url:") {
        return None;
    }
    let rest = s[7..].trim().trim_matches(['`', '*', '_', '<', '>']);
    if rest.is_empty() || rest.chars().any(char::is_whitespace) {
        return None;
    }
    Some(rest.to_string())
}

/// Extract `PR_URL: <url>` directives outside fenced code blocks.
pub fn extract_pr_url_directive(text: &str) -> (String, Vec<String>) {
    let mut kept: Vec<&str> = Vec::new();
    let mut urls: Vec<String> = Vec::new();
    let mut fence = FenceTracker::new();
    for line in split_lines(text) {
        if fence.step(line) || fence.in_fence() {
            kept.push(line);
            continue;
        }
        if let Some(url) = parse_pr_url_line(line) {
            urls.push(url);
            continue;
        }
        kept.push(line);
    }
    (collapse_blank_lines(&kept.join("\n")), urls)
}

fn parse_checklist_head(line: &str) -> Option<String> {
    let (s, _) = unwrap_directive_line(line);
    if s.len() < 10 || !s.as_bytes()[..10].eq_ignore_ascii_case(b"checklist:") {
        return None;
    }
    let rest = s[10..].trim().trim_matches(['`', '*', '_']).trim();
    if rest.is_empty() {
        return None;
    }
    Some(rest.to_string())
}

fn parse_checklist_item(line: &str) -> Option<(String, bool)> {
    let s = line.trim_start();
    let first = s.chars().next()?;
    if first != '-' && first != '*' {
        return None;
    }
    let after = &s[1..];
    let ws = after.chars().next()?;
    if !ws.is_whitespace() {
        return None;
    }
    let after = after.trim_start();
    let bytes = after.as_bytes();
    if bytes.len() < 4 || bytes[0] != b'[' || bytes[2] != b']' {
        return None;
    }
    let state = bytes[1];
    if state != b' ' && state != b'x' && state != b'X' {
        return None;
    }
    let rest = &after[3..];
    let first_rest = rest.chars().next()?;
    if !first_rest.is_whitespace() || rest.chars().count() < 2 {
        return None;
    }
    Some((rest.trim().to_string(), state == b'x' || state == b'X'))
}

pub fn is_reserved_checklist(name: &str) -> bool {
    let low = name.trim().to_lowercase();
    RESERVED_CHECKLIST_NAMES
        .iter()
        .any(|reserved| reserved.to_lowercase() == low)
}

/// Extract `CHECKLIST: <name>` blocks with `- [x]` / `- [ ]` items.
#[allow(clippy::type_complexity)]
pub fn extract_checklists(text: &str) -> (String, Vec<(String, Vec<(String, bool)>)>) {
    let lines = split_lines(text);
    let mut kept: Vec<&str> = Vec::new();
    let mut checklists: Vec<(String, Vec<(String, bool)>)> = Vec::new();
    let mut fence = FenceTracker::new();
    let mut i = 0usize;
    while i < lines.len() {
        if fence.step(lines[i]) || fence.in_fence() {
            kept.push(lines[i]);
            i += 1;
            continue;
        }
        if let Some(name) = parse_checklist_head(lines[i]) {
            let mut items: Vec<(String, bool)> = Vec::new();
            let mut j = i + 1;
            while j < lines.len() {
                if is_fence_line(lines[j]) {
                    break;
                }
                if let Some(item) = parse_checklist_item(lines[j]) {
                    items.push(item);
                    j += 1;
                } else if lines[j].trim().is_empty()
                    && j + 1 < lines.len()
                    && parse_checklist_item(lines[j + 1]).is_some()
                {
                    j += 1;
                } else {
                    break;
                }
            }
            if !items.is_empty() {
                checklists.push((name, items));
                i = j;
                continue;
            }
        }
        kept.push(lines[i]);
        i += 1;
    }
    (collapse_blank_lines(&kept.join("\n")), checklists)
}

fn strip_chars<'a>(s: &'a str, chars: &str) -> &'a str {
    s.trim_matches(|ch| chars.contains(ch))
}

fn parse_attach_line(line: &str) -> Option<(String, Option<String>)> {
    let (s, _) = unwrap_directive_line(line);
    if s.len() < 7 || !s.as_bytes()[..7].eq_ignore_ascii_case(b"attach:") {
        return None;
    }
    let rest = s[7..].trim();
    if rest.is_empty() {
        return None;
    }
    let (path_raw, disp) = match rest.find('|') {
        Some(idx) => {
            let name = rest[idx + 1..].trim();
            (
                &rest[..idx],
                if name.is_empty() {
                    None
                } else {
                    Some(name.to_string())
                },
            )
        }
        None => (rest, None),
    };
    let path = strip_chars(path_raw.trim(), "`'\"<>");
    Some((path.to_string(), disp))
}

/// Extract `ATTACH: <path>` / `ATTACH: <path> | <name>` lines outside fences.
pub fn extract_attachments(text: &str) -> (String, Vec<(String, Option<String>)>) {
    let mut kept: Vec<&str> = Vec::new();
    let mut out: Vec<(String, Option<String>)> = Vec::new();
    let mut fence = FenceTracker::new();
    for line in split_lines(text) {
        if fence.step(line) || fence.in_fence() {
            kept.push(line);
            continue;
        }
        if let Some((path, disp)) = parse_attach_line(line)
            && !path.is_empty()
        {
            out.push((path, disp));
            continue;
        }
        kept.push(line);
    }
    (collapse_blank_lines(&kept.join("\n")), out)
}

pub fn first_paragraph(md_text: &str) -> String {
    // Fenced blocks (code, ```openui widgets, inline SVG) are never prose: a
    // reply that opens with one must not summarize as its info string.
    let mut prose = String::with_capacity(md_text.len());
    let mut fence: Option<&str> = None;
    for line in md_text.lines() {
        let trimmed = line.trim_start();
        let marker = if trimmed.starts_with("```") {
            Some("```")
        } else if trimmed.starts_with("~~~") {
            Some("~~~")
        } else {
            None
        };
        match (fence, marker) {
            (None, Some(open)) => fence = Some(open),
            (Some(open), Some(close)) if open == close => {
                fence = None;
                prose.push('\n');
            }
            (None, None) => {
                prose.push_str(line);
                prose.push('\n');
            }
            _ => {}
        }
    }
    let cleaned: String = prose
        .chars()
        .filter(|ch| !matches!(ch, '`' | '*' | '_' | '#' | '>'))
        .collect();
    cleaned
        .trim()
        .split("\n\n")
        .next()
        .unwrap_or("")
        .chars()
        .take(400)
        .collect()
}

fn eat_word(s: &str, i: usize, word: &str) -> Option<usize> {
    let rest = &s[i..];
    if rest.len() < word.len() {
        return None;
    }
    if !rest.as_bytes()[..word.len()].eq_ignore_ascii_case(word.as_bytes()) {
        return None;
    }
    Some(i + word.len())
}

fn eat_optional(s: &str, i: usize, word: &str) -> usize {
    if let Some(j) = eat_word(s, i, word) {
        let k = skip_ws(s, j);
        if k > j {
            return k;
        }
    }
    i
}

/// Matches `DONE_CMD_RE.match(text)` (`done`, `close`, `mark done`, ...).
pub fn is_done_command(text: &str) -> bool {
    let mut i = skip_ws(text, 0);
    i = eat_optional(text, i, "please");
    if let Some(j) = eat_word(text, i, "mark") {
        let k = skip_ws(text, j);
        if k > j {
            let mut p = k;
            for opt in ["this", "card", "as"] {
                p = eat_optional(text, p, opt);
            }
            i = p;
        }
    }
    if let Some(j) = eat_word(text, i, "move") {
        let k = skip_ws(text, j);
        if k > j {
            let mut p = k;
            for opt in ["this", "card"] {
                p = eat_optional(text, p, opt);
            }
            if let Some(q) = eat_word(text, p, "to") {
                let r = skip_ws(text, q);
                if r > q {
                    i = r;
                }
            }
        }
    }
    let Some(j) = eat_word(text, i, "done").or_else(|| eat_word(text, i, "close")) else {
        return false;
    };
    let mut k = skip_ws(text, j);
    if let Some(ch) = text[k..].chars().next()
        && (ch == '.' || ch == '!')
    {
        k += 1;
    }
    k = skip_ws(text, k);
    k == text.len()
}

fn access_request_raw(line: &str) -> Option<&str> {
    let (s, _) = unwrap_directive_line(line);
    if s.len() < ACCESS_REQUEST_MARKER.len()
        || !s.as_bytes()[..ACCESS_REQUEST_MARKER.len()]
            .eq_ignore_ascii_case(ACCESS_REQUEST_MARKER.as_bytes())
    {
        return None;
    }
    let rest = s[ACCESS_REQUEST_MARKER.len()..].trim();
    if rest.is_empty() {
        return None;
    }
    Some(rest)
}

/// Find the first `ACCESS_REQUEST:` line outside fences, returning `(line_index, raw_items)`.
pub fn find_access_request(text: &str) -> Option<(usize, String)> {
    let mut fence = FenceTracker::new();
    for (idx, line) in split_lines(text).into_iter().enumerate() {
        if fence.step(line) || fence.in_fence() {
            continue;
        }
        if let Some(raw) = access_request_raw(line) {
            return Some((idx, raw.to_string()));
        }
    }
    None
}

/// Remove every `ACCESS_REQUEST:` directive line outside fences and return the first raw line.
pub fn extract_access_request(text: &str) -> (String, Option<String>) {
    let lines = split_lines(text);
    let mut first: Option<String> = None;
    let mut kept: Vec<&str> = Vec::with_capacity(lines.len());
    let mut fence = FenceTracker::new();
    for line in &lines {
        if !fence.step(line)
            && !fence.in_fence()
            && let Some(raw) = access_request_raw(line)
        {
            if first.is_none() {
                first = Some(raw.to_string());
            }
            kept.push("");
            continue;
        }
        kept.push(line);
    }
    if first.is_none() {
        return (text.to_string(), None);
    }
    (kept.join("\n").trim_end().to_string(), first)
}

fn is_access_body_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-')
}

fn match_access_body(s: &str) -> Option<usize> {
    let bytes = s.as_bytes();
    if !bytes.first().is_some_and(|b| b.is_ascii_alphanumeric()) {
        return None;
    }
    let mut i = 1usize;
    let mut last = 1usize;
    while i < bytes.len() && is_access_body_char(bytes[i]) {
        i += 1;
        if bytes[i - 1].is_ascii_alphanumeric() {
            last = i;
        }
    }
    Some(last)
}

fn match_access_token_at(s: &str) -> Option<(usize, String)> {
    let bytes = s.as_bytes();
    let mut pos = 0usize;
    if bytes.first() == Some(&b'`') {
        pos = 1;
    }
    let body_start = pos;
    let len1 = match_access_body(&s[pos..])?;
    let mut end = pos + len1;
    if bytes.get(end) == Some(&b':')
        && let Some(len2) = match_access_body(&s[end + 1..])
    {
        end += 1 + len2;
    }
    let token = s[body_start..end].to_string();
    let mut next = end;
    if bytes.get(next) == Some(&b'`') {
        next += 1;
    }
    Some((next, token))
}

/// Extract leading comma-separated item tokens from an `ACCESS_REQUEST:` value.
///
/// Registry validation (`normalize_access_item`) happens in approvals; this
/// returns bare tokens only.
pub fn parse_access_request_items(raw: &str) -> Vec<String> {
    let text =
        raw.trim_start_matches(|c: char| c.is_whitespace() || matches!(c, '*' | '>' | '_' | '~'));
    let mut tokens: Vec<String> = Vec::new();
    let mut pos = 0usize;
    loop {
        let Some((consumed, token)) = match_access_token_at(&text[pos..]) else {
            return Vec::new();
        };
        tokens.push(token);
        pos += consumed;
        let bytes = text.as_bytes();
        let mut j = pos;
        while j < bytes.len() && (bytes[j] == b' ' || bytes[j] == b'\t') {
            j += 1;
        }
        if j < bytes.len() && bytes[j] == b',' {
            pos = j + 1;
            while pos < bytes.len() && (bytes[pos] == b' ' || bytes[pos] == b'\t') {
                pos += 1;
            }
            continue;
        }
        if j >= bytes.len() {
            return tokens;
        }
        let ch = text[j..].chars().next().unwrap();
        if matches!(
            ch,
            '\n' | '\r' | '.' | ';' | '!' | ')' | ']' | '}' | '(' | '—' | '–' | '-' | ':'
        ) || j > pos
        {
            return tokens;
        }
        return Vec::new();
    }
}

// ---------- attachments ----------

fn expand_user_path(text: &str) -> String {
    if text == "~" {
        return std::env::var("HOME").unwrap_or_else(|_| text.to_string());
    }
    if let Some(rest) = text.strip_prefix("~/")
        && let Ok(home) = std::env::var("HOME")
    {
        return format!("{home}/{rest}");
    }
    text.to_string()
}

fn lexical_normalize(path: &std::path::Path) -> std::path::PathBuf {
    use std::path::Component;
    let mut out = std::path::PathBuf::new();
    for component in path.components() {
        match component {
            Component::Prefix(prefix) => out.push(prefix.as_os_str()),
            Component::RootDir => out.push(Component::RootDir.as_os_str()),
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            Component::Normal(part) => out.push(part),
        }
    }
    out
}

fn contains_dot_git(path: &std::path::Path) -> bool {
    path.components()
        .any(|component| component.as_os_str() == ".git")
}

/// Resolve an attachable path, returning either a readable path within limits
/// or a rejection reason.
pub fn resolve_attachable_path(
    raw_path: &str,
    cwd: &std::path::Path,
    session_id: Option<&str>,
    agent_cwd: Option<&std::path::Path>,
    max_bytes: i64,
) -> (Option<std::path::PathBuf>, Option<String>) {
    use std::path::PathBuf;
    let mut p_str = raw_path.trim().to_string();
    if let Some(rest) = p_str.strip_prefix("file://") {
        p_str = rest.to_string();
    }
    let mut p = PathBuf::from(expand_user_path(&p_str));
    if p.is_absolute()
        && let Some(agent_cwd) = agent_cwd
    {
        let norm_p = lexical_normalize(&p);
        let norm_agent = lexical_normalize(agent_cwd);
        let host_cwd = cwd
            .canonicalize()
            .unwrap_or_else(|_| lexical_normalize(cwd));
        if norm_agent != host_cwd
            && let Ok(rel) = norm_p.strip_prefix(&norm_agent)
        {
            p = cwd.join(rel);
        }
    }
    if !p.is_absolute() {
        p = cwd.join(p);
    }
    let resolved = match p.canonicalize() {
        Ok(path) => path,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            return (None, Some(format!("`{raw_path}`: file not found")));
        }
        Err(err) => {
            return (None, Some(format!("`{raw_path}`: invalid path ({err})")));
        }
    };
    if !resolved.is_file() {
        return (None, Some(format!("`{raw_path}`: not a regular file")));
    }
    let mut allowed_roots = vec![
        cwd.canonicalize()
            .unwrap_or_else(|_| lexical_normalize(cwd)),
    ];
    if let Some(session_id) = session_id.filter(|sid| {
        !sid.is_empty()
            && sid
                .chars()
                .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-'))
    }) && let Ok(home) = std::env::var("HOME")
    {
        let brain = PathBuf::from(home)
            .join(".gemini")
            .join("antigravity-cli")
            .join("brain")
            .join(session_id);
        if brain.exists()
            && let Ok(canonical) = brain.canonicalize()
        {
            allowed_roots.push(canonical);
        }
    }
    let inside = allowed_roots
        .iter()
        .any(|root| resolved == *root || resolved.starts_with(root));
    if !inside {
        return (
            None,
            Some(format!("`{raw_path}`: outside allowed workspace")),
        );
    }
    if contains_dot_git(&resolved) {
        return (
            None,
            Some(format!(
                "`{raw_path}`: files inside `.git` cannot be attached"
            )),
        );
    }
    let lower_name = resolved
        .file_name()
        .map(|name| name.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    let forbidden_names = [
        ".env",
        ".netrc",
        "credentials",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
    ];
    let forbidden_suffixes = [".pem", ".key", ".p12", ".pfx", ".kdbx"];
    if forbidden_names.contains(&lower_name.as_str())
        || lower_name.starts_with(".env.")
        || forbidden_suffixes
            .iter()
            .any(|suffix| lower_name.ends_with(suffix))
    {
        return (
            None,
            Some(format!(
                "`{}`: sensitive file type blocked",
                resolved
                    .file_name()
                    .map(|name| name.to_string_lossy().into_owned())
                    .unwrap_or_default()
            )),
        );
    }
    let size = resolved.metadata().map(|meta| meta.len()).unwrap_or(0);
    if size as i64 > max_bytes {
        return (
            None,
            Some(format!(
                "`{}`: exceeds {} MB limit",
                resolved
                    .file_name()
                    .map(|name| name.to_string_lossy().into_owned())
                    .unwrap_or_default(),
                max_bytes / (1024 * 1024)
            )),
        );
    }
    (Some(resolved), None)
}

/// One synced card attachment for the inbound prompt block.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InboundAttachment {
    pub id: String,
    pub name: String,
    /// `"file"` or `"link"`.
    pub kind: String,
    pub url: String,
    pub mime_type: String,
    pub size_bytes: i64,
    pub is_image: bool,
    pub local_path: Option<std::path::PathBuf>,
}

/// Format inbound attachments as prompt-list lines.
pub fn format_inbound_attachments(
    attachments: &[InboundAttachment],
    host_cwd: Option<&std::path::Path>,
    agent_cwd: Option<&std::path::Path>,
    intro: &str,
) -> String {
    if attachments.is_empty() {
        return String::new();
    }
    let host_root = host_cwd.map(|path| {
        path.canonicalize()
            .unwrap_or_else(|_| lexical_normalize(path))
    });
    let mut lines: Vec<String> = Vec::new();
    for att in attachments {
        if att.kind == "link" {
            lines.push(format!("- [link] {}: {}", att.name, att.url));
        } else if let Some(local_path) = &att.local_path {
            let mut display_path = local_path.clone();
            if let (Some(host_root), Some(agent_cwd)) = (host_root.as_ref(), agent_cwd) {
                let resolved_agent = agent_cwd
                    .canonicalize()
                    .unwrap_or_else(|_| lexical_normalize(agent_cwd));
                if resolved_agent != *host_root
                    && let Ok(resolved) = local_path.canonicalize()
                    && let Ok(rel) = resolved.strip_prefix(host_root)
                {
                    display_path = agent_cwd.join(rel);
                }
            }
            let kind_tag = if att.is_image {
                "image".to_string()
            } else if !att.mime_type.is_empty() {
                att.mime_type.clone()
            } else {
                "file".to_string()
            };
            let size_kb = if att.size_bytes > 0 {
                ((att.size_bytes + 1023) / 1024).max(1)
            } else {
                0
            };
            let size_note = if size_kb > 0 {
                format!(", {size_kb} KB")
            } else {
                String::new()
            };
            lines.push(format!(
                "- `{}` ({}; {}{})",
                display_path.display(),
                att.name,
                kind_tag,
                size_note
            ));
        } else {
            lines.push(format!(
                "- {} (could not be downloaded / exceeds size limit)",
                att.name
            ));
        }
    }
    format!("{intro}\n{}", lines.join("\n"))
}

// ---------- access reason ----------

fn splitline_spans(text: &str) -> Vec<(usize, usize)> {
    let mut spans = Vec::new();
    let mut start = 0usize;
    let mut iter = text.char_indices().peekable();
    while let Some((idx, ch)) = iter.next() {
        let is_break = matches!(
            ch,
            '\n' | '\r'
                | '\u{000b}'
                | '\u{000c}'
                | '\u{001c}'
                | '\u{001d}'
                | '\u{001e}'
                | '\u{0085}'
                | '\u{2028}'
                | '\u{2029}'
        );
        if !is_break {
            continue;
        }
        spans.push((start, idx));
        if ch == '\r' && matches!(iter.peek(), Some(&(_, '\n'))) {
            iter.next();
        }
        start = iter.peek().map_or(text.len(), |&(next_idx, _)| next_idx);
    }
    if start < text.len() {
        spans.push((start, text.len()));
    }
    spans
}

/// First `ACCESS_REQUEST:` line with its byte span and raw item remainder.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AccessRequestMatch {
    pub line_index: usize,
    pub raw: String,
    pub end_byte: usize,
}

pub fn find_access_request_span(text: &str) -> Option<AccessRequestMatch> {
    let mut fence = FenceTracker::new();
    for (idx, (start, end)) in splitline_spans(text).into_iter().enumerate() {
        let line = &text[start..end];
        if fence.step(line) || fence.in_fence() {
            continue;
        }
        if let Some(raw) = access_request_raw(line) {
            return Some(AccessRequestMatch {
                line_index: idx,
                raw: raw.to_string(),
                end_byte: end,
            });
        }
    }
    None
}

fn clean_reason_line(line: &str) -> String {
    line.chars()
        .filter(|ch| !matches!(ch, '`' | '*' | '_' | '#' | '>'))
        .collect::<String>()
        .trim()
        .to_string()
}

fn is_tldr_label(line: &str) -> bool {
    let trimmed = line.trim();
    let without_stars = trimmed.trim_matches('*').trim();
    let lowered = without_stars.to_lowercase();
    if lowered == "tl;dr" {
        return true;
    }
    let rest = lowered
        .strip_prefix("tl;dr")
        .map(|rest| rest.trim().trim_end_matches(':').trim().to_string())
        .unwrap_or_default();
    rest.is_empty() && without_stars.to_lowercase().starts_with("tl;dr")
}

fn is_control_line(line: &str) -> bool {
    let trimmed = line.trim_start();
    let after_stars = trimmed.trim_start_matches('*').trim_start();
    let lower = after_stars.to_lowercase();
    for token in [
        "status",
        "checklist",
        "attach",
        "branch",
        "access_request",
        "title",
        "repos",
        "pr_url",
        "verification",
        "questions",
    ] {
        if let Some(rest) = lower.strip_prefix(token) {
            let rest = rest.trim_start();
            if rest.starts_with(':') {
                return true;
            }
        }
    }
    false
}

fn reason_suitable(line: &str) -> bool {
    let text = line.trim();
    if text.is_empty() {
        return false;
    }
    if ["#", "```", "~~~", "|", "![", "<"]
        .iter()
        .any(|noise| text.starts_with(noise))
    {
        return false;
    }
    if is_tldr_label(text) || is_control_line(text) {
        return false;
    }
    true
}

fn reason_prose<'a>(lines: impl IntoIterator<Item = &'a str>) -> Option<String> {
    let mut fenced = false;
    for line in lines {
        let text = line.trim();
        if text.starts_with("```") || text.starts_with("~~~") {
            fenced = !fenced;
            continue;
        }
        if fenced || !reason_suitable(text) {
            continue;
        }
        let cleaned = clean_reason_line(text);
        if !cleaned.is_empty() {
            return Some(cleaned.chars().take(400).collect());
        }
    }
    None
}

fn inline_access_reason(raw: &str) -> String {
    let text =
        raw.trim_start_matches(|c: char| c.is_whitespace() || matches!(c, '*' | '>' | '_' | '~'));
    let bytes = text.as_bytes();
    let mut pos = 0usize;
    loop {
        let rest = &text[pos..];
        let mut probe = rest;
        if let Some(stripped) = probe.strip_prefix('`') {
            probe = stripped;
        }
        let Some(first_len) = match_access_body(probe) else {
            break;
        };
        let mut consumed = match_access_body(probe).unwrap_or(0);
        let mut after = &probe[first_len..];
        if let Some(after_colon) = after.strip_prefix(':')
            && let Some(second_len) = match_access_body(after_colon)
        {
            consumed = first_len + 1 + second_len;
            after = &after_colon[second_len..];
        }
        if after.starts_with('`') {
            consumed += 1;
        }
        let backtick_prefix = rest.len() - probe.len();
        pos += backtick_prefix + consumed;
        let b = text.as_bytes();
        while pos < b.len() && matches!(b[pos], b' ' | b'\t') {
            pos += 1;
        }
        if pos < b.len() && b[pos] == b',' {
            pos += 1;
            while pos < b.len() && matches!(b[pos], b' ' | b'\t') {
                pos += 1;
            }
            continue;
        }
        break;
    }
    let _ = bytes;
    text[pos..]
        .trim_matches(|c: char| " \t\r\n.;!)]}(—–-".contains(c))
        .chars()
        .take(400)
        .collect()
}

/// Human-readable "why" for an access footer, or `""` when there is none.
pub fn access_reason(reply: &str, marker: Option<&AccessRequestMatch>) -> String {
    if let Some(marker) = marker {
        let after = reply.get(marker.end_byte..).unwrap_or("");
        if let Some(found) = reason_prose(after.lines()) {
            return found;
        }
        let inline = inline_access_reason(&marker.raw);
        if !inline.is_empty() {
            return inline;
        }
    }
    reason_prose(reply.lines()).unwrap_or_default()
}

/// True when `text` contains an opening fenced `mermaid` block (backticks or tildes).
pub fn contains_mermaid_fence(text: &str) -> bool {
    for line in split_lines(text) {
        let s = line.trim_start_matches([' ', '\t']);
        let Some(fence) = s.chars().next() else {
            continue;
        };
        if fence != '`' && fence != '~' {
            continue;
        }
        let mut count = 0usize;
        let mut rest = s;
        while rest.starts_with(fence) {
            count += 1;
            rest = &rest[fence.len_utf8()..];
        }
        if count < 3 {
            continue;
        }
        let rest = rest.trim_start_matches([' ', '\t']);
        if rest.len() >= 7 && rest.as_bytes()[..7].eq_ignore_ascii_case(b"mermaid") {
            let boundary = match rest.as_bytes().get(7) {
                None => true,
                Some(&b) => !(b.is_ascii_alphanumeric() || b == b'_' || b == b'-'),
            };
            if boundary {
                return true;
            }
        }
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_status_basics() {
        assert_eq!(
            split_status("Body\n\nSTATUS: DONE\n\n"),
            ("Body".to_string(), "DONE".to_string())
        );
        assert_eq!(
            split_status("Body\n\nSTATUS: DONE.\n"),
            ("Body".to_string(), "DONE".to_string())
        );
        assert_eq!(
            split_status("Body\nSTATUS: BLOCKED"),
            ("Body".to_string(), "NEEDS_INPUT".to_string())
        );
        assert_eq!(
            split_status("Body only"),
            ("Body only".to_string(), "NEEDS_INPUT".to_string())
        );
        assert_eq!(
            split_status("Line one\n\nLine two\n\nSTATUS: NEEDS_INPUT"),
            (
                "Line one\n\nLine two".to_string(),
                "NEEDS_INPUT".to_string()
            )
        );
    }

    #[test]
    fn status_parse_quality_matches_contract() {
        let parsed = parse_status_detail("Body\n\nSTATUS: DONE");
        assert_eq!(parsed.body, "Body");
        assert_eq!(parsed.status, "DONE");
        assert_eq!(parsed.raw_status, "DONE");
        assert_eq!(parsed.quality, StatusQuality::Ok);

        assert_eq!(
            parse_status("Body\n\nSTATUS: DONE"),
            ("Body".to_string(), "DONE".to_string(), StatusQuality::Ok)
        );

        let parsed = parse_status_detail("Body only");
        assert_eq!(parsed.body, "Body only");
        assert_eq!(parsed.status, "NEEDS_INPUT");
        assert_eq!(parsed.raw_status, "");
        assert_eq!(parsed.quality, StatusQuality::Missing);

        let parsed = parse_status_detail("Body\n\nSTATUS: MAYBE");
        assert_eq!(
            (parsed.body.as_str(), parsed.status.as_str()),
            ("Body", "NEEDS_INPUT")
        );
        assert_eq!(parsed.quality, StatusQuality::Malformed);
        assert_eq!(parsed.raw_status, "MAYBE");

        let parsed = parse_status_detail("Body\n\nSTATUS:");
        assert_eq!(parsed.status, "NEEDS_INPUT");
        assert_eq!(parsed.quality, StatusQuality::Malformed);

        let parsed = parse_status_detail("Body\nSTATUS: BLOCKED");
        assert_eq!(parsed.status, "NEEDS_INPUT");
        assert_eq!(parsed.raw_status, "BLOCKED");
        assert_eq!(parsed.quality, StatusQuality::Ok);
    }

    #[test]
    fn status_markdown_wrappers_and_fences() {
        for line in [
            "**STATUS: DONE**",
            "`STATUS: DONE`",
            "\"STATUS: DONE\"",
            "> STATUS: DONE",
            "STATUS: DONE.",
            "**STATUS: NEEDS_INPUT**",
        ] {
            let parsed = parse_status_detail(&format!("Body\n\n{line}"));
            assert_eq!(parsed.body, "Body", "line={line}");
            assert_eq!(parsed.quality, StatusQuality::Ok, "line={line}");
            assert!(!parsed.body.contains("STATUS:"), "line={line}");
        }

        let parsed = parse_status_detail("Body\n\nSTATUS: DONE\n```\n");
        assert_eq!(
            (parsed.body.as_str(), parsed.status.as_str()),
            ("Body", "DONE")
        );
        assert_eq!(parsed.quality, StatusQuality::Ok);

        let parsed = parse_status_detail("Body\n\n```text\nSTATUS: DONE\n```\n");
        assert_eq!(
            (parsed.body.as_str(), parsed.status.as_str()),
            ("Body", "DONE")
        );
        assert_eq!(parsed.quality, StatusQuality::Ok);

        let parsed = parse_status_detail("Body\n\nSTATUS: NEEDS_INPUT\n\nSTATUS: DONE");
        assert_eq!(parsed.status, "DONE");
        assert_eq!(parsed.quality, StatusQuality::Ok);

        let parsed = parse_status_detail("Body\n\nSTATUS: DONE\n\nThanks!");
        assert_eq!(parsed.status, "NEEDS_INPUT");
        assert_eq!(parsed.quality, StatusQuality::Malformed);
    }

    #[test]
    fn branch_directive_extracts_and_strips() {
        let raw = "Plan.\nBRANCH: fix-attachment-preview\nAfter.";
        let (cleaned, slug) = extract_branch_directive(raw);
        assert_eq!(slug.as_deref(), Some("fix-attachment-preview"));
        assert_eq!(cleaned, "Plan.\nAfter.");
        assert!(!cleaned.contains("BRANCH:"));
    }

    #[test]
    fn branch_directive_ignores_fences_and_keeps_last() {
        let raw = "Example:\n```markdown\nBRANCH: example-in-fence\n```\nBRANCH: real-slug\nDone.";
        let (cleaned, slug) = extract_branch_directive(raw);
        assert_eq!(slug.as_deref(), Some("real-slug"));
        assert!(cleaned.contains("BRANCH: example-in-fence"));
        assert!(!cleaned.contains("BRANCH: real-slug"));
        assert!(cleaned.contains("Done."));

        let raw = "First.\nBRANCH: first-slug\nMiddle.\nBRANCH: second-slug\nEnd.";
        let (cleaned, slug) = extract_branch_directive(raw);
        assert_eq!(slug.as_deref(), Some("second-slug"));
        assert_eq!(cleaned, "First.\nMiddle.\nEnd.");
    }

    #[test]
    fn branch_directive_rejects_malformed_and_is_case_insensitive() {
        let raw = "Plan.\nBRANCH:\nBRANCH:   \nStatus.";
        let (cleaned, slug) = extract_branch_directive(raw);
        assert_eq!(slug, None);
        assert_eq!(cleaned, raw);

        let raw = "Plan.\nbranch: fix-it\nStatus.";
        let (cleaned, slug) = extract_branch_directive(raw);
        assert_eq!(slug.as_deref(), Some("fix-it"));
        assert_eq!(cleaned, "Plan.\nStatus.");
    }

    #[test]
    fn repos_directive_extracts_and_strips_with_last_winning() {
        let raw = "Plan.\nREPOS: api, web\nMiddle.\nrepos:  api , worker,, db \nEnd.";
        let (cleaned, repos) = extract_repos_directive(raw);
        assert_eq!(
            repos,
            Some(vec![
                "api".to_string(),
                "worker".to_string(),
                "db".to_string()
            ])
        );
        assert_eq!(cleaned, "Plan.\nMiddle.\nEnd.");
        assert!(!cleaned.contains("REPOS:"));
        assert!(!cleaned.contains("repos:"));
    }

    #[test]
    fn repos_directive_ignores_fences_and_malformed() {
        let raw = "Example:\n```text\nREPOS: example-in-fence\n```\nREPOS: real-repo\nDone.";
        let (cleaned, repos) = extract_repos_directive(raw);
        assert_eq!(repos, Some(vec!["real-repo".to_string()]));
        assert!(cleaned.contains("REPOS: example-in-fence"));
        assert!(!cleaned.contains("REPOS: real-repo"));
        assert!(cleaned.contains("Done."));

        let raw = "Plan.\nREPOS:\nREPOS:   \nREPOS: , , \nStatus.";
        let (cleaned, repos) = extract_repos_directive(raw);
        assert_eq!(repos, None);
        assert_eq!(cleaned, raw);
    }

    #[test]
    fn title_directive_extracts_strips_and_collapses_whitespace() {
        let raw = "Plan.\nTITLE:   Add   card\trename  \nAfter.";
        let (cleaned, title) = extract_title_directive(raw);
        assert_eq!(title.as_deref(), Some("Add card rename"));
        assert_eq!(cleaned, "Plan.\nAfter.");
        assert!(!cleaned.contains("TITLE:"));
    }

    #[test]
    fn title_directive_ignores_fences_and_keeps_last_valid() {
        let raw = "Example:\n```markdown\nTITLE: example-in-fence\n```\nTITLE: Real Title\nDone.";
        let (cleaned, title) = extract_title_directive(raw);
        assert_eq!(title.as_deref(), Some("Real Title"));
        assert!(cleaned.contains("TITLE: example-in-fence"));
        assert!(!cleaned.contains("TITLE: Real Title"));
        assert!(cleaned.contains("Done."));

        let raw = "First.\nTITLE: First Title\nMiddle.\nTITLE: Second Title\nEnd.";
        let (cleaned, title) = extract_title_directive(raw);
        assert_eq!(title.as_deref(), Some("Second Title"));
        assert_eq!(cleaned, "First.\nMiddle.\nEnd.");
    }

    #[test]
    fn title_directive_is_case_insensitive_and_truncates_overlong() {
        let raw = "Plan.\ntitle: fix-it\nStatus.";
        let (cleaned, title) = extract_title_directive(raw);
        assert_eq!(title.as_deref(), Some("fix-it"));
        assert_eq!(cleaned, "Plan.\nStatus.");

        let raw = "Plan.\nTITLE:\nTITLE:   \nStatus.";
        let (cleaned, title) = extract_title_directive(raw);
        assert_eq!(title, None);
        assert_eq!(cleaned, raw);

        let overlong = "x".repeat(121);
        let raw = format!("Plan.\nTITLE: {overlong}\nStatus.");
        let (cleaned, title) = extract_title_directive(&raw);
        assert_eq!(title, Some("x".repeat(120)));
        assert_eq!(cleaned, "Plan.\nStatus.");

        let raw = format!("Plan.\nTITLE: {}\nStatus.", "x".repeat(120));
        let (cleaned, title) = extract_title_directive(&raw);
        assert_eq!(title, Some("x".repeat(120)));
        assert_eq!(cleaned, "Plan.\nStatus.");
    }

    #[test]
    fn checklists_extract_and_reserved_helpers() {
        let raw = "Summary of work.\n\nCHECKLIST: Implementation\n- [x] Add the parser\n- [X] Cover it with tests\n- [ ] Update the docs\n\nAll ready for your review.";
        let (cleaned, checklists) = extract_checklists(raw);
        assert_eq!(
            checklists,
            vec![(
                "Implementation".to_string(),
                vec![
                    ("Add the parser".to_string(), true),
                    ("Cover it with tests".to_string(), true),
                    ("Update the docs".to_string(), false),
                ]
            )]
        );
        assert!(!cleaned.contains("CHECKLIST:"));
        assert!(!cleaned.contains("- [x]"));
        assert!(cleaned.contains("Summary of work."));
        assert!(cleaned.contains("All ready for your review."));

        for name in [
            "Follow-ups",
            "follow-ups",
            "  FOLLOW-UPS  ",
            "Subagents & Tasks",
        ] {
            assert!(is_reserved_checklist(name), "name={name}");
        }
        assert!(!is_reserved_checklist("Implementation"));
    }

    #[test]
    fn done_command_accepts_phrases_and_rejects_prose() {
        for ok_msg in [
            "done",
            "Done.",
            "mark done",
            "move to done",
            "please mark this card as done!",
            "close",
        ] {
            assert!(is_done_command(ok_msg), "should match: {ok_msg:?}");
        }
        for no_msg in [
            "done with step 1, now add tests",
            "not done yet",
            "close the modal after click",
        ] {
            assert!(!is_done_command(no_msg), "should NOT match: {no_msg:?}");
        }
    }

    #[test]
    fn attachments_skip_fences() {
        let raw = "Here is the chart and example:\n\n```markdown\nATTACH: example_inside_code_block.png\n```\n\nATTACH: `out/diagram.png` | Architecture Diagram\nATTACH: report.txt\nAll done.";
        let (cleaned, specs) = extract_attachments(raw);
        assert_eq!(
            specs,
            vec![
                (
                    "out/diagram.png".to_string(),
                    Some("Architecture Diagram".to_string())
                ),
                ("report.txt".to_string(), None),
            ]
        );
        assert!(cleaned.contains("ATTACH: example_inside_code_block.png"));
        assert!(!cleaned.contains("ATTACH: report.txt"));
        assert!(cleaned.contains("All done."));
    }

    #[test]
    fn first_paragraph_strips_markdown_and_limits() {
        assert_eq!(first_paragraph("## **Title** `x`\n\nSecond"), "Title x");
        let long = "a".repeat(500);
        assert_eq!(first_paragraph(&long).chars().count(), 400);
        assert_eq!(
            first_paragraph("```openui\n{\"a\": 1}\n```\n\nFound 3 public ALBs."),
            "Found 3 public ALBs."
        );
    }

    #[test]
    fn access_request_extract_and_items() {
        let text =
            "Need AWS to deploy.\n\nACCESS_REQUEST: `gh`, deploy — why\n\nSTATUS: NEEDS_INPUT";
        let (cleaned, raw) = extract_access_request(text);
        assert_eq!(raw.as_deref(), Some("`gh`, deploy — why"));
        assert!(!cleaned.contains("ACCESS_REQUEST"));
        assert_eq!(
            parse_access_request_items("`gh`, deploy — why"),
            vec!["gh".to_string(), "deploy".to_string()]
        );
        assert_eq!(
            parse_access_request_items("gh, foo:bar\nmore"),
            vec!["gh".to_string(), "foo:bar".to_string()]
        );
        assert_eq!(
            find_access_request(text),
            Some((2, "`gh`, deploy — why".to_string()))
        );
        let (same, missing) = extract_access_request("plain body\n");
        assert_eq!(same, "plain body\n");
        assert_eq!(missing, None);
    }

    #[test]
    fn mermaid_fence_detection() {
        assert!(contains_mermaid_fence("x\n```mermaid\nflowchart LR\n```\n"));
        assert!(contains_mermaid_fence("~~~ Mermaid extra\n"));
        assert!(!contains_mermaid_fence("mentions mermaid in prose"));
        assert!(!contains_mermaid_fence("```mermaidjs\n```"));
    }

    #[test]
    fn fence_tracker_handles_tildes_and_fence_lengths() {
        let raw = "~~~~markdown\n```\nBRANCH: fake-branch\nTITLE: fake-title\nREPOS: fake\nCHECKLIST: Fake\n- [ ] item\nATTACH: fake.png\nACCESS_REQUEST: gh\nPR_URL: https://github.com/a/b/pull/1\n~~~~\n\nBRANCH: real-branch";
        let (cleaned, branch) = extract_branch_directive(raw);
        assert_eq!(branch.as_deref(), Some("real-branch"));
        assert!(cleaned.contains("BRANCH: fake-branch"));

        let (_, title) = extract_title_directive(raw);
        assert_eq!(title, None);
        let (_, repos) = extract_repos_directive(raw);
        assert_eq!(repos, None);
        let (_, checklists) = extract_checklists(raw);
        assert!(checklists.is_empty());
        let (_, atts) = extract_attachments(raw);
        assert!(atts.is_empty());
        assert_eq!(find_access_request(raw), None);
        assert_eq!(find_access_request_span(raw), None);
        let (_, ar) = extract_access_request(raw);
        assert_eq!(ar, None);
        let (_, pr_urls) = extract_pr_url_directive(raw);
        assert!(pr_urls.is_empty());
    }

    #[test]
    fn markdown_wrappers_and_status_notes() {
        let (cleaned, branch) = extract_branch_directive("Body\n**BRANCH: fix-bug**\nEnd");
        assert_eq!(branch.as_deref(), Some("fix-bug"));
        assert_eq!(cleaned, "Body\nEnd");

        let (cleaned, title) = extract_title_directive("Body\n`TITLE: My Title`\nEnd");
        assert_eq!(title.as_deref(), Some("My Title"));
        assert_eq!(cleaned, "Body\nEnd");

        let (cleaned, checklists) =
            extract_checklists("Body\n**CHECKLIST: Tasks**\n- [x] One\nEnd");
        assert_eq!(checklists.len(), 1);
        assert_eq!(checklists[0].0, "Tasks");
        assert!(!cleaned.contains("CHECKLIST:"));

        let (cleaned, empty_cl) = extract_checklists("Body\nCHECKLIST: Empty\n\nEnd");
        assert!(empty_cl.is_empty());
        assert!(cleaned.contains("CHECKLIST: Empty"));

        let (cleaned, ar) = extract_access_request("Body\n- ACCESS_REQUEST: gh to push\nEnd");
        assert_eq!(ar.as_deref(), Some("gh to push"));
        assert!(!cleaned.contains("ACCESS_REQUEST:"));
        assert_eq!(
            parse_access_request_items("gh to push"),
            vec!["gh".to_string()]
        );

        for status_line in [
            "STATUS: DONE (all tests pass)",
            "STATUS: DONE - ready for review",
            "- STATUS: DONE",
            "**STATUS: NEEDS_INPUT (need key)**",
        ] {
            let parsed = parse_status_detail(&format!("Body\n\n{status_line}"));
            assert_eq!(parsed.quality, StatusQuality::Ok, "line={status_line}");
            assert_eq!(parsed.body, "Body", "line={status_line}");
        }
    }

    #[test]
    fn pr_url_directive_extracts_and_strips() {
        let raw = "Opened PR.\nPR_URL: https://github.com/org/repo/pull/42\n**PR_URL: <https://github.com/org/repo/pull/43>**\n";
        let (cleaned, urls) = extract_pr_url_directive(raw);
        assert_eq!(
            urls,
            vec![
                "https://github.com/org/repo/pull/42".to_string(),
                "https://github.com/org/repo/pull/43".to_string()
            ]
        );
        assert_eq!(cleaned, "Opened PR.");
    }
}
