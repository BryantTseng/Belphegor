//! Compact board summaries and the PR/follow-up extras block: mermaid-fence
//! detection, fence balancing, safe http(s) URLs, the consolidated PR/follow-up
//! block, the short/long board summary (with TL;DR / first-paragraph excerpt),
//! and `extract_excerpt`. Rendering Markdown to HTML lives in `markdown.rs`.

use serde_json::Value;

const FALLBACK_TLDR: &str = "See the full report for details.";
const EXCERPT_LIMIT: usize = 320;
const LONG_LINE_THRESHOLD: usize = 24;
const LONG_CHAR_THRESHOLD: usize = 1400;

// ---------- fences ----------

#[derive(Clone, Copy, PartialEq, Eq)]
struct Fence {
    ch: char,
    len: usize,
}

fn parse_fence_open(line: &str) -> Option<(Fence, &str)> {
    let stripped = line.trim();
    let ch = if stripped.starts_with('`') {
        '`'
    } else if stripped.starts_with('~') {
        '~'
    } else {
        return None;
    };
    let len = stripped.chars().take_while(|&c| c == ch).count();
    if len < 3 {
        return None;
    }
    let info = stripped[len..].trim();
    if ch == '`' && info.contains('`') {
        return None;
    }
    Some((Fence { ch, len }, info))
}

fn is_fence_close(line: &str, open: Fence) -> bool {
    let stripped = line.trim();
    let len = stripped.chars().take_while(|&c| c == open.ch).count();
    len >= open.len && stripped[len..].trim().is_empty()
}

fn strip_openui_blocks(markdown: &str) -> String {
    let lines: Vec<&str> = markdown.lines().collect();
    let mut kept: Vec<&str> = Vec::new();
    let mut i = 0usize;
    while i < lines.len() {
        let Some((fence, info)) = parse_fence_open(lines[i]) else {
            kept.push(lines[i]);
            i += 1;
            continue;
        };
        let is_openui = info
            .split_whitespace()
            .next()
            .is_some_and(|tag| tag.eq_ignore_ascii_case("openui"));
        let start = i;
        i += 1;
        while i < lines.len() {
            if is_fence_close(lines[i], fence) {
                i += 1;
                break;
            }
            i += 1;
        }
        if !is_openui {
            kept.extend_from_slice(&lines[start..i]);
        }
    }
    kept.join("\n")
}

/// Return `true` when `text` opens a fenced `mermaid` block.
pub fn contains_mermaid_fence(text: &str) -> bool {
    text.lines().any(mermaid_fence_line)
}

fn mermaid_fence_line(line: &str) -> bool {
    let stripped = line.trim_start_matches([' ', '\t']);
    let marker = if stripped.starts_with("```") {
        '`'
    } else if stripped.starts_with("~~~") {
        '~'
    } else {
        return false;
    };
    let run = stripped.chars().take_while(|c| *c == marker).count();
    let rest = &stripped[run..];
    let rest = rest.trim_start_matches([' ', '\t']);
    let Some(tag) = rest.get(..7) else {
        return false;
    };
    if !tag.eq_ignore_ascii_case("mermaid") {
        return false;
    }
    match rest[7..].chars().next() {
        None => true,
        Some(next) => !(next.is_ascii_alphanumeric() || next == '_' || next == '-'),
    }
}

/// Append a matching closing fence when `text` ends inside an open block.
pub fn ensure_balanced_fences(text: &str) -> String {
    let mut open: Option<Fence> = None;
    for line in text.lines() {
        match open {
            None => {
                if let Some((fence, _)) = parse_fence_open(line) {
                    open = Some(fence);
                }
            }
            Some(current) => {
                if is_fence_close(line, current) {
                    open = None;
                }
            }
        }
    }
    match open {
        Some(fence) => {
            let closing: String = std::iter::repeat_n(fence.ch, fence.len).collect();
            format!("{}\n{closing}", text.trim_end())
        }
        None => text.to_string(),
    }
}

// ---------- whitespace / truncation ----------

fn collapse_whitespace(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn truncate(text: &str, limit: usize) -> String {
    let text = text.trim();
    if limit == 0 || text.chars().count() <= limit {
        return text.to_string();
    }
    let head: String = text.chars().take(limit - 1).collect();
    format!("{}…", head.trim_end())
}

// ---------- safe urls, PR links, follow-ups ----------

/// Return a normalized absolute `http(s)://` URL, or `None`.
pub fn safe_http_url(raw: &str) -> Option<String> {
    let candidate = raw.trim();
    if candidate.is_empty()
        || candidate
            .chars()
            .any(|c| matches!(c, '\0' | '\t' | '\r' | '\n'))
    {
        return None;
    }
    let lowered = candidate.to_ascii_lowercase();
    let host = lowered
        .strip_prefix("https://")
        .or_else(|| lowered.strip_prefix("http://"))?;
    let host = &candidate[candidate.len() - host.len()..];
    let first = host.chars().next()?;
    if first == '/' || first == '?' || first == '#' || first.is_whitespace() {
        return None;
    }
    Some(candidate.to_string())
}

fn link_url(item: &Value) -> Option<String> {
    match item {
        Value::String(text) => safe_http_url(text),
        Value::Object(map) => ["url", "href"].iter().find_map(|key| {
            map.get(*key)
                .and_then(Value::as_str)
                .and_then(safe_http_url)
        }),
        _ => None,
    }
}

fn normalize_pr_links(raw: &[Value]) -> Vec<Value> {
    let mut links: Vec<Value> = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    for item in raw {
        let Some(url) = link_url(item) else {
            continue;
        };
        if seen.iter().any(|seen| seen == &url) {
            continue;
        }
        seen.push(url.clone());
        let mut link = serde_json::Map::new();
        link.insert("url".into(), Value::String(url));
        if let Value::Object(map) = item {
            for key in [
                "label",
                "repo",
                "branch",
                "title",
                "state",
                "source",
                "first_seen_at",
            ] {
                if let Some(text) = map.get(key).and_then(Value::as_str) {
                    let text = text.trim();
                    if !text.is_empty() {
                        link.insert(key.into(), Value::String(text.to_string()));
                    }
                }
            }
            if let Some(number) = map.get("number") {
                match number {
                    Value::Number(number) if number.is_i64() || number.is_u64() => {
                        link.insert("number".into(), Value::Number(number.clone()));
                    }
                    Value::String(text) if !text.trim().is_empty() => {
                        link.insert("number".into(), Value::String(text.trim().to_string()));
                    }
                    _ => {}
                }
            }
            if let Some(Value::Bool(announced)) = map.get("announced") {
                link.insert("announced".into(), Value::Bool(*announced));
            }
        }
        links.push(Value::Object(link));
    }
    links
}

fn normalize_followups(raw: &[String]) -> Vec<String> {
    raw.iter()
        .map(|item| truncate(&collapse_whitespace(item), 160))
        .filter(|text| !text.is_empty())
        .collect()
}

fn pr_link_label(link: &Value) -> String {
    let field = |key: &str| {
        link.get(key)
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|text| !text.is_empty())
    };
    if let Some(label) = field("label") {
        return label.to_string();
    }
    let repo = field("repo");
    let number = link.get("number").filter(|value| !value.is_null());
    if let Some(repo) = repo {
        if let Some(number) = number {
            let number = match number {
                Value::String(text) => text.clone(),
                other => other.to_string(),
            };
            return format!("{repo} #{number}");
        }
        return repo.to_string();
    }
    field("title")
        .map(str::to_string)
        .unwrap_or_else(|| link["url"].as_str().unwrap_or("").to_string())
}

fn summary_link_label(link: &Value) -> String {
    let label = collapse_whitespace(&pr_link_label(link));
    label.replace('[', "(").replace(']', ")")
}

/// Public formatter for the consolidated PR / follow-up block.
pub fn format_extras_block(pr_links: &[Value], followups: &[String]) -> String {
    let mut blocks: Vec<String> = Vec::new();
    let links = normalize_pr_links(pr_links);
    if !links.is_empty() {
        let mut lines = vec!["🔗 **Pull requests**".to_string()];
        for link in links.iter().take(3) {
            lines.push(format!(
                "- [{}]({})",
                summary_link_label(link),
                link["url"].as_str().unwrap_or("")
            ));
        }
        let remaining = links.len().saturating_sub(3);
        if remaining > 0 {
            lines.push(format!("- … and {remaining} more"));
        }
        blocks.push(lines.join("\n"));
    }
    let items = normalize_followups(followups);
    if !items.is_empty() {
        let mut lines = vec!["**Follow-ups**".to_string()];
        for item in items.iter().take(5) {
            lines.push(format!("- {item}"));
        }
        let remaining = items.len().saturating_sub(5);
        if remaining > 0 {
            lines.push(format!("- … and {remaining} more"));
        }
        blocks.push(lines.join("\n"));
    }
    blocks.join("\n\n")
}

fn with_extras(body: &str, link: &str, extras: &str) -> String {
    let mut parts = vec![body.trim_end().to_string()];
    if !extras.is_empty() {
        parts.push(extras.to_string());
    }
    parts.push(link.to_string());
    let joined = parts
        .iter()
        .filter(|part| !part.is_empty())
        .cloned()
        .collect::<Vec<_>>()
        .join("\n\n");
    ensure_balanced_fences(&joined)
}

// ---------- board summary ----------

/// Build the compact, link-first board comment for a run reply.
pub fn format_board_summary(
    reply: &str,
    questions: &[Value],
    url: &str,
    status: &str,
    pr_links: &[Value],
    followups: &[String],
) -> String {
    let cleaned = strip_openui_blocks(reply);
    let reply = cleaned.as_str();
    let extras = format_extras_block(pr_links, followups);
    let is_long =
        reply.lines().count() > LONG_LINE_THRESHOLD || reply.chars().count() > LONG_CHAR_THRESHOLD;

    if questions.is_empty() && !is_long {
        let body = if reply.trim().is_empty() {
            FALLBACK_TLDR
        } else {
            reply.trim_end()
        };
        return with_extras(body, &format!("[📊 Open report]({url})"), &extras);
    }

    let excerpt = {
        let text = extract_excerpt(reply);
        if text.is_empty() {
            FALLBACK_TLDR.to_string()
        } else {
            text
        }
    };

    if !questions.is_empty() {
        let count = questions.len();
        let noun = if count == 1 { "question" } else { "questions" };
        let mut lines = vec![
            format!("### 📊 Report ready — {count} {noun}"),
            String::new(),
            excerpt,
            String::new(),
        ];
        for (index, question) in questions.iter().take(3).enumerate() {
            let prompt = truncate(
                &collapse_whitespace(question["prompt"].as_str().unwrap_or("")),
                140,
            );
            lines.push(format!("- {}. {prompt}", index + 1));
        }
        if count > 3 {
            lines.push(format!("- … and {} more", count - 3));
        }
        return with_extras(
            &lines.join("\n"),
            &format!("[📝 Answer {count} {noun}]({url})"),
            &extras,
        );
    }

    let header = if status == "DONE" {
        "### ✅ DONE — full report ready for review"
    } else {
        "### 📄 Report ready"
    };
    with_extras(
        &format!("{header}\n\n{excerpt}"),
        &format!("[📊 Open report]({url})"),
        &extras,
    )
}

// ---------- excerpt helpers ----------

/// Compact, safe prose excerpt (TL;DR preferred, else first paragraph).
pub fn extract_excerpt(reply: &str) -> String {
    extract_excerpt_limit(reply, EXCERPT_LIMIT)
}

fn extract_excerpt_limit(reply: &str, limit: usize) -> String {
    let lines: Vec<&str> = reply.lines().collect();
    let mut fence: Option<Fence> = None;
    for (index, line) in lines.iter().enumerate() {
        match fence {
            None => {
                if let Some((opened, _)) = parse_fence_open(line) {
                    fence = Some(opened);
                    continue;
                }
            }
            Some(open) => {
                if is_fence_close(line, open) {
                    fence = None;
                }
                continue;
            }
        }
        let Some(raw_inline) = tldr_inline(line) else {
            continue;
        };
        let inline = raw_inline.trim().to_string();
        if !inline.is_empty() && is_excerpt_prose_line(&inline) {
            let text = excerpt_text(&[inline.as_str()]);
            if !text.is_empty() {
                return truncate(&text, limit);
            }
        }
        let text = collect_paragraph(&lines, index + 1);
        if !text.is_empty() {
            return truncate(&text, limit);
        }
        break;
    }
    let text = first_prose_paragraph(&lines);
    if text.is_empty() {
        String::new()
    } else {
        truncate(&text, limit)
    }
}

fn excerpt_text(lines: &[&str]) -> String {
    let joined = lines.join(" ");
    let without_images = remove_inline_images(&joined);
    let without_links = remove_inline_links(&without_images);
    let text = collapse_whitespace(&strip_markdown_wrappers(&without_links));
    if text.is_empty() || url_only(&text) {
        String::new()
    } else {
        text
    }
}

fn collect_paragraph(lines: &[&str], start: usize) -> String {
    let mut parts: Vec<&str> = Vec::new();
    let mut fence: Option<Fence> = None;
    for line in &lines[start.min(lines.len())..] {
        match fence {
            None => {
                if let Some((opened, _)) = parse_fence_open(line) {
                    fence = Some(opened);
                    continue;
                }
            }
            Some(open) => {
                if is_fence_close(line, open) {
                    fence = None;
                }
                continue;
            }
        }
        let stripped = line.trim();
        if stripped.is_empty() {
            if !parts.is_empty() {
                break;
            }
            continue;
        }
        if heading_line(stripped) {
            break;
        }
        if !is_excerpt_prose_line(stripped) {
            if !parts.is_empty() {
                break;
            }
            continue;
        }
        parts.push(stripped);
    }
    excerpt_text(&parts)
}

fn first_prose_paragraph(lines: &[&str]) -> String {
    let mut para: Vec<&str> = Vec::new();
    let mut fence: Option<Fence> = None;
    for line in lines {
        match fence {
            None => {
                if let Some((opened, _)) = parse_fence_open(line) {
                    fence = Some(opened);
                    continue;
                }
            }
            Some(open) => {
                if is_fence_close(line, open) {
                    fence = None;
                }
                continue;
            }
        }
        let stripped = line.trim();
        let non_prose = tldr_marker_is_bare(stripped) || !is_excerpt_prose_line(stripped);
        if non_prose {
            if !para.is_empty() {
                let text = excerpt_text(&para);
                if !text.is_empty() {
                    return text;
                }
                para.clear();
            }
            continue;
        }
        para.push(stripped);
    }
    if para.is_empty() {
        String::new()
    } else {
        excerpt_text(&para)
    }
}

fn tldr_marker_is_bare(stripped: &str) -> bool {
    let Some(inline) = tldr_inline(stripped) else {
        return false;
    };
    let inline = inline.trim();
    if inline.is_empty() {
        return true;
    }
    !is_excerpt_prose_line(inline) || excerpt_text(&[inline]).is_empty()
}

fn tldr_inline(line: &str) -> Option<String> {
    let mut rest = line.trim_start();
    let hashes = rest.chars().take_while(|c| *c == '#').count();
    if hashes > 0 {
        let take = hashes.min(6);
        rest = rest[take..].trim_start();
    }
    for marker in ["**", "__"] {
        if let Some(stripped) = rest.strip_prefix(marker) {
            rest = stripped;
            break;
        }
    }
    rest = rest.trim_start();
    let tag = rest.get(..5)?;
    if !tag.eq_ignore_ascii_case("TL;DR") {
        return None;
    }
    rest = &rest[5..];
    rest = rest.trim_start();
    for marker in ["**", "__"] {
        if let Some(stripped) = rest.strip_prefix(marker) {
            rest = stripped;
            break;
        }
    }
    rest = rest.trim_start();
    if let Some(stripped) = rest.strip_prefix(':') {
        rest = stripped;
    }
    Some(rest.trim().to_string())
}

fn is_excerpt_prose_line(stripped: &str) -> bool {
    if stripped.is_empty() || parse_fence_open(stripped).is_some() {
        return false;
    }
    if rule_line(stripped) || heading_line(stripped) {
        return false;
    }
    if excerpt_table_line(stripped) {
        return false;
    }
    if html_only(stripped) || image_only(stripped) {
        return false;
    }
    !url_only(stripped)
}

fn heading_line(stripped: &str) -> bool {
    let hashes = stripped.chars().take_while(|c| *c == '#').count();
    if !(1..=6).contains(&hashes) {
        return false;
    }
    match stripped[hashes..].chars().next() {
        None => true,
        Some(next) => next.is_whitespace(),
    }
}

fn rule_line(stripped: &str) -> bool {
    ["---", "***", "___"].iter().any(|marker| {
        stripped
            .strip_prefix(marker)
            .map(|rest| rest.trim().is_empty())
            .unwrap_or(false)
    })
}

fn is_table_sep(stripped: &str) -> bool {
    if !stripped.contains('|') {
        return false;
    }
    let trimmed = stripped.trim_matches('|');
    let cells: Vec<&str> = trimmed.split('|').map(str::trim).collect();
    !cells.is_empty()
        && cells.iter().all(|cell| {
            let cell = cell.strip_prefix(':').unwrap_or(cell);
            let cell = cell.strip_suffix(':').unwrap_or(cell);
            cell.len() >= 2 && cell.chars().all(|c| c == '-')
        })
}

fn excerpt_table_line(stripped: &str) -> bool {
    if !stripped.contains('|') {
        return false;
    }
    stripped.starts_with('|')
        || stripped.ends_with('|')
        || stripped.matches('|').count() >= 2
        || is_table_sep(stripped)
}

fn html_only(text: &str) -> bool {
    let mut rest = text.trim_start();
    let mut any = false;
    loop {
        if !rest.starts_with('<') {
            break;
        }
        let Some(close) = rest.find('>') else {
            return false;
        };
        rest = rest[close + 1..].trim_start();
        any = true;
    }
    any && rest.is_empty()
}

fn image_only(text: &str) -> bool {
    let mut rest = text;
    let mut any = false;
    loop {
        rest = rest.trim_start();
        if rest.is_empty() {
            return any;
        }
        let Some(after) = rest.strip_prefix("![") else {
            return false;
        };
        let Some(close) = after.find(']') else {
            return false;
        };
        let Some(tail) = after[close + 1..].strip_prefix('(') else {
            return false;
        };
        let Some(end) = tail.find(')') else {
            return false;
        };
        rest = &tail[end + 1..];
        any = true;
    }
}

fn url_only(text: &str) -> bool {
    let candidate = text.strip_prefix('<').unwrap_or(text);
    let lowered = candidate.to_ascii_lowercase();
    let rest = lowered
        .strip_prefix("https://")
        .or_else(|| lowered.strip_prefix("http://"));
    let Some(rest) = rest else {
        return false;
    };
    !rest.is_empty() && !candidate.chars().any(char::is_whitespace)
}

fn strip_markdown_wrappers(text: &str) -> String {
    let mut text = text.trim().to_string();
    while let Some(rest) = text.strip_prefix('>') {
        text = rest.trim_start().to_string();
    }
    let hashes = text.chars().take_while(|c| *c == '#').count();
    if hashes > 0 {
        text = text[hashes.min(6)..].trim_start().to_string();
    }
    text = strip_list_prefix(&text).to_string();
    for _ in 0..4 {
        text = text.trim().to_string();
        if let Some((consumed, inner, after)) = wrapped_emphasis(&text) {
            text = format!("{inner}{}", &text[consumed..]);
            let _ = after;
            continue;
        }
        let without = text.trim_start_matches(['*', '_', '`']).trim().to_string();
        if without == text {
            break;
        }
        text = without;
    }
    text
}

fn strip_list_prefix(text: &str) -> &str {
    if let Some(rest) = text
        .strip_prefix("- ")
        .or_else(|| text.strip_prefix("* "))
        .or_else(|| text.strip_prefix("+ "))
    {
        return rest;
    }
    let digits = text.chars().take_while(|c| c.is_ascii_digit()).count();
    if digits > 0 {
        let rest = &text[digits..];
        if let Some(rest) = rest.strip_prefix(". ").or_else(|| rest.strip_prefix(") ")) {
            return rest;
        }
    }
    text
}

/// Match the leading emphasis wrapper: returns `(consumed_bytes, inner)`.
fn wrapped_emphasis(text: &str) -> Option<(usize, String, String)> {
    for marker in ["**", "__", "*", "_"] {
        let Some(inner_start) = text.strip_prefix(marker) else {
            continue;
        };
        let Some(end) = inner_start.find(marker) else {
            continue;
        };
        if end == 0 {
            continue;
        }
        let inner = &inner_start[..end];
        let after = &inner_start[end + marker.len()..];
        let next_ok = match after.chars().next() {
            None => true,
            Some(next) => next.is_whitespace() || ":;,.!?—–-".contains(next),
        };
        if !next_ok {
            continue;
        }
        let consumed = marker.len() + end + marker.len();
        return Some((consumed, inner.to_string(), after.to_string()));
    }
    None
}

fn find_balanced_paren_end(tail: &str) -> Option<usize> {
    let mut depth = 1usize;
    for (idx, ch) in tail.char_indices() {
        match ch {
            '(' => depth += 1,
            ')' => {
                depth -= 1;
                if depth == 0 {
                    return Some(idx);
                }
            }
            _ => {}
        }
    }
    None
}

fn remove_inline_images(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(start) = rest.find("![") {
        let after = &rest[start + 2..];
        let Some(close) = after.find(']') else {
            break;
        };
        let tail = &after[close + 1..];
        let Some(tail) = tail.strip_prefix('(') else {
            out.push_str(&rest[..start + 2]);
            rest = after;
            continue;
        };
        let Some(end) = find_balanced_paren_end(tail) else {
            out.push_str(&rest[..start + 2]);
            rest = after;
            continue;
        };
        if tail[..end].is_empty() {
            out.push_str(&rest[..start + 2]);
            rest = after;
            continue;
        }
        out.push_str(&rest[..start]);
        rest = &tail[end + 1..];
    }
    out.push_str(rest);
    out
}

fn remove_inline_links(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(start) = rest.find('[') {
        let after = &rest[start + 1..];
        let Some(close) = after.find(']') else {
            break;
        };
        if close == 0 {
            out.push_str(&rest[..start + 1]);
            rest = after;
            continue;
        }
        let label = &after[..close];
        let tail = &after[close + 1..];
        let Some(tail) = tail.strip_prefix('(') else {
            out.push_str(&rest[..start + 1]);
            rest = after;
            continue;
        };
        let Some(end) = find_balanced_paren_end(tail) else {
            out.push_str(&rest[..start + 1]);
            rest = after;
            continue;
        };
        if tail[..end].is_empty() {
            out.push_str(&rest[..start + 1]);
            rest = after;
            continue;
        }
        out.push_str(&rest[..start]);
        out.push_str(label);
        rest = &tail[end + 1..];
    }
    out.push_str(rest);
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn long_reply(tldr: &str, tail: usize) -> String {
        let mut body = vec![
            "## TL;DR".to_string(),
            tldr.to_string(),
            String::new(),
            "## Details".to_string(),
        ];
        for i in 0..tail {
            body.push(format!("Detail line {i}."));
        }
        body.join("\n")
    }

    fn questions(n: usize) -> Vec<Value> {
        (1..=n)
            .map(|i| json!({"id": format!("q{i}"), "prompt": format!("Question number {i}?"), "options": [], "multi": false}))
            .collect()
    }

    #[test]
    fn short_reply_keeps_inline_text_and_link() {
        let out = format_board_summary("All good.", &[], "http://r/1", "DONE", &[], &[]);
        assert_eq!(out, "All good.\n\n[📊 Open report](http://r/1)");
    }

    #[test]
    fn empty_reply_is_never_a_bare_link() {
        let out = format_board_summary("", &[], "http://r/empty", "DONE", &[], &[]);
        assert!(out.contains("[📊 Open report](http://r/empty)"));
        assert_ne!(out.trim(), "[📊 Open report](http://r/empty)");
        assert!(out.contains("See the full report"));
    }

    #[test]
    fn questions_branch_has_header_excerpt_previews_and_action() {
        let reply = "## TL;DR\nWe should ship the fix behind a flag.\n\n## Details\nLong detail.";
        let out = format_board_summary(reply, &questions(2), "http://r/2", "NEEDS_INPUT", &[], &[]);
        let lines: Vec<&str> = out.lines().collect();
        assert_eq!(lines[0], "### 📊 Report ready — 2 questions");
        assert_eq!(lines[1], "");
        assert_eq!(lines[2], "We should ship the fix behind a flag.");
        assert_eq!(lines[3], "");
        assert!(out.contains("- 1. Question number 1?"));
        assert!(out.contains("- 2. Question number 2?"));
        assert!(out.contains("[📝 Answer 2 questions](http://r/2)"));
        assert!(out.find("We should ship") < out.find("- 1. Question"));
        assert!(!out.contains("Long detail."));
        assert!(!out.contains("TL;DR"));
    }

    #[test]
    fn questions_branch_singular_and_three_item_cap() {
        let one = format_board_summary(
            "short",
            &questions(1),
            "http://r/12",
            "NEEDS_INPUT",
            &[],
            &[],
        );
        assert_eq!(
            one.lines().next().unwrap(),
            "### 📊 Report ready — 1 question"
        );
        assert!(one.contains("[📝 Answer 1 question](http://r/12)"));

        let five = format_board_summary(
            "## TL;DR\nFive decisions are needed.\n",
            &questions(5),
            "http://r/3",
            "NEEDS_INPUT",
            &[],
            &[],
        );
        assert!(five.contains("- 3. Question number 3?"));
        assert!(!five.contains("- 4. Question number 4?"));
        assert!(five.contains("- … and 2 more"));
        assert!(five.contains("Answer 5 questions"));
    }

    #[test]
    fn long_done_and_plain_headers() {
        let reply = long_reply("Ship the guarded change.", 40);
        assert_eq!(
            format_board_summary(&reply, &[], "http://r/5", "DONE", &[], &[]),
            "### ✅ DONE — full report ready for review\n\nShip the guarded change.\n\n[📊 Open report](http://r/5)"
        );
        assert_eq!(
            format_board_summary(&reply, &[], "http://r/6", "NEEDS_INPUT", &[], &[]),
            "### 📄 Report ready\n\nShip the guarded change.\n\n[📊 Open report](http://r/6)"
        );
        assert!(
            !format_board_summary(&reply, &[], "http://r/5", "DONE", &[], &[])
                .contains("Detail line 0.")
        );
    }

    #[test]
    fn long_reply_falls_back_to_first_paragraph() {
        let mut reply = "Ship it now.\n\n".to_string();
        for i in 0..40 {
            reply.push_str(&format!("Filler line {i}.\n"));
        }
        let out = format_board_summary(&reply, &[], "http://r/7", "DONE", &[], &[]);
        assert!(out.contains("Ship it now."));
        assert!(!out.contains("Filler line 0."));
    }

    #[test]
    fn fences_are_balanced_around_appended_links() {
        let reply = format!(
            "{}\n```mermaid\nflowchart LR\n A --> B",
            long_reply("Done.", 30)
        );
        let out = format_board_summary(&reply, &[], "http://r/8", "DONE", &[], &[]);
        assert_eq!(out.matches("```").count() % 2, 0);

        let short = "Here:\n```mermaid\nflowchart LR\n A --> B";
        let out = format_board_summary(short, &[], "http://r/11", "DONE", &[], &[]);
        assert_eq!(out.matches("```").count() % 2, 0);
        assert!(out.trim_end().ends_with("```"));
    }

    #[test]
    fn mermaid_fence_detection() {
        assert!(contains_mermaid_fence("```mermaid\nflow\n```"));
        assert!(contains_mermaid_fence("  ~~~~MERMAID extra\n"));
        assert!(contains_mermaid_fence("````mermaid\n"));
        assert!(!contains_mermaid_fence("prose mentions mermaid only"));
        assert!(!contains_mermaid_fence("```mermaidjs\n"));
        assert!(!contains_mermaid_fence("```svg\n"));
        assert!(!contains_mermaid_fence("``mermaid\n"));
    }

    #[test]
    fn safe_http_url_allows_only_absolute_http() {
        assert_eq!(
            safe_http_url(" https://x.test/a "),
            Some("https://x.test/a".into())
        );
        assert_eq!(safe_http_url("http://x.test"), Some("http://x.test".into()));
        for bad in [
            "",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "//evil.test/x",
            "data:text/html,x",
            "https://\tx.test",
            "https:// x.test",
            "https:///x",
        ] {
            assert!(safe_http_url(bad).is_none(), "{bad}");
        }
    }

    #[test]
    fn extras_render_one_labelled_pr_block_and_followups() {
        let url = "https://github.com/o/r/pull/1";
        let out = format_extras_block(
            &[
                json!(url),
                json!({"url": url, "repo": "o/r", "number": 1}),
                json!({"url": "javascript:alert(1)"}),
            ],
            &["Rotate the deploy key".to_string()],
        );
        assert_eq!(out.matches("🔗 **Pull requests**").count(), 1);
        assert_eq!(out.matches(format!("]({url})").as_str()).count(), 1);
        assert!(out.contains("- [https://github.com/o/r/pull/1]"));
        assert!(out.contains("**Follow-ups**"));
        assert!(!out.contains("javascript:"));
    }

    #[test]
    fn extras_cap_pr_links_at_three_with_more_line() {
        let links: Vec<Value> = (1..=5)
            .map(|n| json!(format!("https://github.com/o/r/pull/{n}")))
            .collect();
        let out = format_extras_block(&links, &[]);
        assert!(out.contains("](https://github.com/o/r/pull/1)"));
        assert!(out.contains("](https://github.com/o/r/pull/3)"));
        assert!(!out.contains("pull/4"));
        assert!(!out.contains("pull/5"));
        assert!(out.contains("- … and 2 more"));
    }

    #[test]
    fn extras_summarize_followups_beyond_five() {
        let items: Vec<String> = (1..=7).map(|i| format!("Item {i}")).collect();
        let out = format_extras_block(&[], &items);
        assert!(out.contains("- Item 5"));
        assert!(!out.contains("- Item 6"));
        assert!(out.contains("- … and 2 more"));
    }

    #[test]
    fn summary_places_extras_before_the_report_link() {
        let pr = "https://github.com/o/r/pull/9";
        let out = format_board_summary(
            "All good.",
            &[],
            "http://r/pr",
            "DONE",
            &[json!(pr)],
            &["Merge the PR".to_string()],
        );
        let extras = out.find("🔗 **Pull requests**").unwrap();
        let link = out.find("[📊 Open report]").unwrap();
        assert!(extras < link);
        assert!(out.contains("**Follow-ups**"));
        assert_eq!(
            format_board_summary("All good.", &[], "http://r/n", "DONE", &[], &[]),
            "All good.\n\n[📊 Open report](http://r/n)"
        );
    }

    #[test]
    fn excerpt_prefers_tldr_and_strips_wrappers() {
        let reply = "First paragraph that should not win.\n\n## TL;DR\n**Ship the guarded change.**\n\n## Details\nMore.\n";
        assert_eq!(extract_excerpt(reply), "Ship the guarded change.");
        assert_eq!(extract_excerpt("TL;DR: inline summary."), "inline summary.");
        assert_eq!(extract_excerpt("**TL;DR:** bold summary."), "bold summary.");
        assert_eq!(
            extract_excerpt("**Done:** shipped the fix."),
            "Done: shipped the fix."
        );
        assert_eq!(
            extract_excerpt("**Shipped.** More detail follows."),
            "Shipped. More detail follows."
        );
    }

    #[test]
    fn excerpt_skips_code_tables_images_and_bare_urls() {
        assert_eq!(
            extract_excerpt("```\nTL;DR: fake from code\n```\n\nReal finding."),
            "Real finding."
        );
        assert_eq!(
            extract_excerpt("~~~\ncode only\n~~~\n\nProse after the tilde fence."),
            "Prose after the tilde fence."
        );
        assert_eq!(
            extract_excerpt(
                "TL;DR:\n\n| File | Status |\n| --- | --- |\n| a.py | OK |\n\n## Details\n\nLater paragraph finding."
            ),
            "Later paragraph finding."
        );
        assert_eq!(
            extract_excerpt("TL;DR:\n\n| File | Status |\n| --- | --- |\n| a.py | OK |"),
            ""
        );
        assert_eq!(
            extract_excerpt(
                "<div class=\"note\"></div>\n\nhttps://x.example/only-url\n\nThe real finding is here."
            ),
            "The real finding is here."
        );
        assert_eq!(
            extract_excerpt(
                "![diagram](https://x.example/diagram.png)\n\nSee [the release notes](https://x.example/notes) for the details."
            ),
            "See the release notes for the details."
        );
        assert_eq!(
            extract_excerpt("TL;DR: ![diagram](https://x.example/d.png)\n\nReal prose finding."),
            "Real prose finding."
        );
        for empty in ["", "   \n\n", "```\ncode\n```", "| a | b |\n| --- | --- |"] {
            assert_eq!(extract_excerpt(empty), "");
        }
    }

    #[test]
    fn excerpt_takes_paragraph_after_bare_marker_and_caps() {
        assert_eq!(
            extract_excerpt(
                "Summary.\n\n## TL;DR\n\nA compact conclusion on the next line.\n\nDetails."
            ),
            "A compact conclusion on the next line."
        );
        let words = vec!["word"; 200].join(" ");
        let excerpt = truncate(&words, 80);
        assert!(excerpt.chars().count() <= 80);
        assert!(excerpt.ends_with('…'));
    }

    #[test]
    fn short_reply_strips_openui_blocks_and_handles_fence_lengths_and_balanced_parens() {
        let short_with_openui =
            "Short prose.\n```openui\nroot = Report(\"x\", \"DONE\", [])\n```\nDone.";
        let out = format_board_summary(short_with_openui, &[], "http://r/1", "DONE", &[], &[]);
        assert!(out.contains("Short prose."));
        assert!(out.contains("Done."));
        assert!(!out.contains("openui"));
        assert!(!out.contains("Report("));

        let only_openui = "~~~openui\nroot = Card()\n~~~";
        let out_only = format_board_summary(only_openui, &[], "http://r/2", "DONE", &[], &[]);
        assert!(out_only.contains(FALLBACK_TLDR));
        assert!(!out_only.contains("openui"));

        // Four-backtick fence containing three backticks does not close early.
        let nested_fence =
            "````markdown\n```\nTL;DR: inside outer fence\n```\n````\n\nReal summary.";
        assert_eq!(extract_excerpt(nested_fence), "Real summary.");
        let balanced = ensure_balanced_fences("````\n```\nhello");
        assert!(balanced.ends_with("\n````"));

        // Balanced parentheses in inline link URLs.
        let wiki = "See [Foo](https://en.wikipedia.org/wiki/Foo_(bar)) for details.";
        assert_eq!(extract_excerpt(wiki), "See Foo for details.");
    }
}
