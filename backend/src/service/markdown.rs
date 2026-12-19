//! Markdown -> HTML, Q&A replies, PR helpers and inline SVG hardening.

use std::collections::HashMap;

use serde_json::{Map, Value};

// ---------- escaping / small helpers ----------

/// Escape HTML text, including single and double quotes.
pub fn html_escape(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#x27;"),
            other => out.push(other),
        }
    }
    out
}

pub fn collapse_whitespace(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

pub fn truncate_text(text: &str, limit: usize) -> String {
    let text = text.trim();
    if limit == 0 || text.chars().count() <= limit {
        return text.to_string();
    }
    let head: String = text.chars().take(limit - 1).collect();
    format!("{}…", head.trim_end())
}

/// Split text on the common line separators: LF, CR, VT, FF, FS–RS, NEL, LS and PS.
fn split_lines(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0usize;
    let mut iter = text.char_indices().peekable();
    while let Some((idx, ch)) = iter.next() {
        let is_break = matches!(
            ch,
            '\n' | '\r'
                | '\u{0b}'
                | '\u{0c}'
                | '\u{1c}'
                | '\u{1d}'
                | '\u{1e}'
                | '\u{85}'
                | '\u{2028}'
                | '\u{2029}'
        );
        if !is_break {
            continue;
        }
        out.push(&text[start..idx]);
        if ch == '\r'
            && let Some((next_idx, '\n')) = iter.peek().copied()
        {
            start = next_idx + 1;
            iter.next();
            continue;
        }
        start = idx + ch.len_utf8();
    }
    if start < text.len() {
        out.push(&text[start..]);
    }
    out
}

/// Truthiness for a JSON value.
fn is_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

/// Convert a JSON value to its text form (common cases).
fn value_to_string(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(number) => number.to_string(),
        Value::String(text) => text.clone(),
        Value::Array(items) => {
            let inner = items.iter().map(value_repr).collect::<Vec<_>>().join(", ");
            format!("[{inner}]")
        }
        Value::Object(map) => {
            let inner = map
                .iter()
                .map(|(k, v)| format!("{}: {}", repr_string(k), value_repr(v)))
                .collect::<Vec<_>>()
                .join(", ");
            format!("{{{inner}}}")
        }
    }
}

fn value_repr(value: &Value) -> String {
    match value {
        Value::String(text) => repr_string(text),
        other => value_to_string(other),
    }
}

fn repr_string(text: &str) -> String {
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
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn str_or_empty(map: Option<&Value>) -> String {
    match map {
        Some(value) if is_truthy(value) => value_to_string(value),
        _ => String::new(),
    }
}

// ---------- URL safety / PR links / follow-ups ----------

pub fn safe_http_url(raw: &str) -> Option<String> {
    let candidate = raw.trim();
    if candidate.is_empty()
        || candidate
            .chars()
            .any(|ch| matches!(ch, '\0' | '\t' | '\r' | '\n'))
    {
        return None;
    }
    let bytes = candidate.as_bytes();
    let rest = if bytes.len() >= 8 && candidate[..8].eq_ignore_ascii_case("https://") {
        &candidate[8..]
    } else if bytes.len() >= 7 && candidate[..7].eq_ignore_ascii_case("http://") {
        &candidate[7..]
    } else {
        return None;
    };
    let first = rest.chars().next()?;
    if first == '/' || first == '?' || first == '#' || first.is_whitespace() {
        return None;
    }
    Some(candidate.to_string())
}

fn safe_http_url_value(raw: Option<&Value>) -> Option<String> {
    match raw {
        None | Some(Value::Null) => None,
        Some(Value::Bool(false)) => None,
        Some(Value::Number(number)) if number.as_f64() == Some(0.0) => None,
        Some(Value::String(text)) => safe_http_url(text),
        Some(value) if is_truthy(value) => safe_http_url(&value_to_string(value)),
        _ => None,
    }
}

fn link_url(item: &Value) -> Option<String> {
    match item {
        Value::String(text) => safe_http_url(text),
        Value::Object(map) => {
            for key in ["url", "href"] {
                if let Some(url) = safe_http_url_value(map.get(key)) {
                    return Some(url);
                }
            }
            None
        }
        _ => None,
    }
}

/// Normalize PR links from an arbitrary JSON value.
pub fn normalize_pr_links(raw: &Value) -> Vec<Value> {
    let items: Vec<&Value> = match raw {
        Value::Null => Vec::new(),
        Value::String(_) => vec![raw],
        Value::Array(items) => items.iter().collect(),
        Value::Object(map) => match map.get("links") {
            Some(Value::Array(items)) => items.iter().collect(),
            _ => vec![raw],
        },
        _ => Vec::new(),
    };
    let mut links: Vec<Value> = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    for item in items {
        let obj: Option<&Map<String, Value>> = match item {
            Value::String(_) => None,
            Value::Object(map) => Some(map),
            _ => continue,
        };
        let Some(url) = link_url(item) else {
            continue;
        };
        if seen.iter().any(|existing| existing == &url) {
            continue;
        }
        seen.push(url.clone());
        let mut link = Map::new();
        link.insert("url".into(), Value::String(url));
        if let Some(map) = obj {
            for key in [
                "label",
                "repo",
                "branch",
                "title",
                "state",
                "source",
                "first_seen_at",
            ] {
                let Some(value) = map.get(key) else { continue };
                if value.is_null() {
                    continue;
                }
                let text = value_to_string(value).trim().to_string();
                if !text.is_empty() {
                    link.insert(key.into(), Value::String(text));
                }
            }
            if let Some(number) = map.get("number") {
                match number {
                    Value::Number(n) if n.is_i64() || n.is_u64() => {
                        link.insert("number".into(), Value::Number(n.clone()));
                    }
                    Value::Bool(flag) => {
                        link.insert("number".into(), Value::Bool(*flag));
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

fn followup_text(item: &Value) -> String {
    let text = match item {
        Value::String(text) => text.clone(),
        Value::Object(map) => {
            let mut chosen = String::new();
            for key in ["text", "title", "label"] {
                if let Some(value) = map.get(key)
                    && is_truthy(value)
                {
                    chosen = value_to_string(value);
                    break;
                }
            }
            chosen
        }
        Value::Null => String::new(),
        Value::Bool(false) => String::new(),
        Value::Number(number) if number.as_f64() == Some(0.0) => String::new(),
        other => value_to_string(other),
    };
    truncate_text(&collapse_whitespace(&text), 160)
}

/// Normalize follow-up items from an arbitrary JSON value.
pub fn normalize_followups(raw: &Value) -> Vec<String> {
    let items: Vec<&Value> = match raw {
        Value::Null => Vec::new(),
        Value::String(_) | Value::Object(_) => vec![raw],
        Value::Array(items) => items.iter().collect(),
        _ => Vec::new(),
    };
    let mut out = Vec::new();
    for item in items {
        let text = followup_text(item);
        if !text.is_empty() {
            out.push(text);
        }
    }
    out
}

pub fn pr_link_label(link: &Value) -> String {
    let field = |key: &str| -> String {
        link.get(key)
            .filter(|value| is_truthy(value))
            .map(value_to_string)
            .map(|text| text.trim().to_string())
            .unwrap_or_default()
    };
    let label = field("label");
    if !label.is_empty() {
        return label;
    }
    let repo = field("repo");
    let number = link.get("number").filter(|value| {
        !value.is_null() && !(matches!(value, Value::String(text) if text.is_empty()))
    });
    if !repo.is_empty() {
        if let Some(number) = number {
            let number = match number {
                Value::String(text) => text.clone(),
                other => value_to_string(other),
            };
            return format!("{repo} #{number}");
        }
        return repo;
    }
    let title = field("title");
    if !title.is_empty() {
        return title;
    }
    str_or_empty(link.get("url"))
}

// ---------- Q&A formatting ----------

fn form_first(form: &HashMap<String, Vec<String>>, key: &str) -> Option<String> {
    form.get(key).and_then(|values| values.first()).cloned()
}

fn numbered_answers(questions: &[Value], form: &HashMap<String, Vec<String>>) -> Vec<String> {
    let mut lines = Vec::new();
    for (idx, q) in questions.iter().enumerate() {
        let idx1 = idx + 1;
        let qid = match q.get("id") {
            Some(value) if is_truthy(value) => value_to_string(value),
            _ => format!("q{idx1}"),
        };
        let chosen: Vec<String> = form
            .get(&qid)
            .map(|values| {
                values
                    .iter()
                    .filter(|v| !v.trim().is_empty())
                    .map(|v| collapse_whitespace(v))
                    .collect()
            })
            .unwrap_or_default();
        let note_key = format!("{qid}_note");
        let custom = collapse_whitespace(&form_first(form, &note_key).unwrap_or_default());
        let mut parts: Vec<String> = Vec::new();
        if !chosen.is_empty() {
            parts.push(chosen.join(", "));
        }
        if !custom.is_empty() {
            parts.push(custom);
        }
        if !parts.is_empty() {
            lines.push(format!("{idx1}. {}", parts.join(" — ")));
        }
    }
    lines
}

/// Format a Q&A form submission as a reply.
pub fn format_qa_reply(questions: &[Value], form: &HashMap<String, Vec<String>>) -> String {
    let action = form_first(form, "action").unwrap_or_else(|| "submit".to_string());
    match action.as_str() {
        "proceed" => {
            let answers = numbered_answers(questions, form);
            if answers.is_empty() {
                "do it".to_string()
            } else {
                format!("do it\n\n{}", answers.join("\n"))
            }
        }
        "proceed_defaults" => {
            let mut lines = Vec::new();
            for (idx, q) in questions.iter().enumerate() {
                let recs: Vec<String> = q
                    .get("options")
                    .and_then(Value::as_array)
                    .map(|options| {
                        options
                            .iter()
                            .filter(|o| o.get("recommended").is_some_and(is_truthy))
                            .filter_map(|o| o.get("label"))
                            .map(|v| match v {
                                Value::String(text) => text.clone(),
                                Value::Null => "None".to_string(),
                                Value::Bool(true) => "True".to_string(),
                                Value::Bool(false) => "False".to_string(),
                                Value::Number(n) => n.to_string(),
                                other => value_to_string(other),
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                if !recs.is_empty() {
                    lines.push(format!("{}. {}", idx + 1, recs.join(", ")));
                }
            }
            if lines.is_empty() {
                "do it\n\nUse the recommended defaults.".to_string()
            } else {
                format!("do it\n\nUse defaults:\n{}", lines.join("\n"))
            }
        }
        "free_reply" => {
            let note = form_first(form, "free_reply_text")
                .unwrap_or_default()
                .trim()
                .to_string();
            if note.is_empty() {
                "continue".to_string()
            } else {
                note
            }
        }
        _ => {
            let answers = numbered_answers(questions, form);
            let body = if answers.is_empty() {
                "No changes.".to_string()
            } else {
                answers.join("\n")
            };
            format!("[bridge:answers]\n{body}")
        }
    }
}

// ---------- inline markdown ----------

fn is_safe_link(href: &str) -> bool {
    let lower = href.to_ascii_lowercase();
    lower.starts_with("http://")
        || lower.starts_with("https://")
        || lower.starts_with("file://")
        || href.starts_with('/')
        || href.starts_with('#')
}

pub fn safe_image_src(src: &str) -> Option<String> {
    let candidate = src.trim();
    if candidate.is_empty()
        || candidate
            .chars()
            .any(|ch| matches!(ch, '\0' | '\t' | '\r' | '\n'))
    {
        return None;
    }
    let lower = candidate.to_ascii_lowercase();
    if lower.starts_with("http://") || lower.starts_with("https://") {
        return Some(candidate.to_string());
    }
    if candidate.starts_with('/') && !candidate.starts_with("//") && !candidate.starts_with("/\\") {
        return Some(candidate.to_string());
    }
    None
}

struct InlineTokenizer {
    tokens: Vec<String>,
}

impl InlineTokenizer {
    fn stash(&mut self, snippet: String) -> String {
        let idx = self.tokens.len();
        self.tokens.push(snippet);
        format!("\u{0}TOK{idx}\u{0}")
    }
}

fn find_char(text: &str, from: usize, target: char) -> Option<usize> {
    text[from..].find(target).map(|idx| from + idx)
}

/// Left-to-right substitution over a character pattern.
fn replace_code_spans(text: &str, tok: &mut InlineTokenizer) -> String {
    let mut out = String::new();
    let mut i = 0usize;
    while let Some(open) = find_char(text, i, '`') {
        out.push_str(&text[i..open]);
        // Find closing backtick with at least one non-backtick char.
        let after = open + 1;
        if after < text.len()
            && !text[after..].starts_with('`')
            && let Some(close_rel) = text[after..].find('`')
        {
            let close = after + close_rel;
            if close > after {
                let inner = &text[after..close];
                let snippet = format!("<code>{}</code>", html_escape(inner));
                out.push_str(&tok.stash(snippet));
                i = close + 1;
                continue;
            }
        }
        out.push('`');
        i = after;
    }
    out.push_str(&text[i..]);
    out
}

fn replace_images(text: &str, tok: &mut InlineTokenizer) -> String {
    let mut out = String::new();
    let mut i = 0usize;
    while let Some(pos_rel) = text[i..].find("![") {
        let start = i + pos_rel;
        out.push_str(&text[i..start]);
        let alt_start = start + 2;
        let Some(close_bracket_rel) = text[alt_start..].find(']') else {
            out.push_str("![");
            i = alt_start;
            continue;
        };
        let close_bracket = alt_start + close_bracket_rel;
        if !text[close_bracket + 1..].starts_with('(') {
            out.push_str("![");
            i = alt_start;
            continue;
        }
        let src_start = close_bracket + 2;
        let Some(close_paren_rel) = text[src_start..].find(')') else {
            out.push_str("![");
            i = alt_start;
            continue;
        };
        let close_paren = src_start + close_paren_rel;
        if close_paren == src_start {
            out.push_str("![");
            i = alt_start;
            continue;
        }
        let alt = &text[alt_start..close_bracket];
        let src = &text[src_start..close_paren];
        let snippet = match safe_image_src(src) {
            None => html_escape(alt),
            Some(safe) => format!(
                "<img src=\"{}\" alt=\"{}\" loading=\"lazy\" decoding=\"async\" referrerpolicy=\"no-referrer\">",
                html_escape(&safe),
                html_escape(alt)
            ),
        };
        out.push_str(&tok.stash(snippet));
        i = close_paren + 1;
    }
    out.push_str(&text[i..]);
    out
}

fn replace_links(text: &str, tok: &mut InlineTokenizer) -> String {
    let mut out = String::new();
    let mut i = 0usize;
    while let Some(pos_rel) = text[i..].find('[') {
        let start = i + pos_rel;
        out.push_str(&text[i..start]);
        let label_start = start + 1;
        let Some(close_bracket_rel) = text[label_start..].find(']') else {
            out.push('[');
            i = label_start;
            continue;
        };
        let close_bracket = label_start + close_bracket_rel;
        if close_bracket == label_start || !text[close_bracket + 1..].starts_with('(') {
            out.push('[');
            i = label_start;
            continue;
        }
        let href_start = close_bracket + 2;
        let Some(close_paren_rel) = text[href_start..].find(')') else {
            out.push('[');
            i = label_start;
            continue;
        };
        let close_paren = href_start + close_paren_rel;
        if close_paren == href_start {
            out.push('[');
            i = label_start;
            continue;
        }
        let label = &text[label_start..close_bracket];
        let href = text[href_start..close_paren].trim();
        if !is_safe_link(href) {
            out.push_str(&html_escape(label));
        } else {
            let snippet = format!(
                "<a href=\"{}\" target=\"_blank\" rel=\"noopener\">{}</a>",
                html_escape(href),
                html_escape(label)
            );
            out.push_str(&tok.stash(snippet));
        }
        i = close_paren + 1;
    }
    out.push_str(&text[i..]);
    out
}

fn trim_autolink(url: &str) -> (String, String) {
    let mut chars: Vec<char> = url.chars().collect();
    let mut suffix: Vec<char> = Vec::new();
    while !chars.is_empty() {
        let ch = *chars.last().unwrap();
        if matches!(ch, '.' | ',' | ';' | ':' | '!' | '?') {
            chars.pop();
            suffix.insert(0, ch);
            continue;
        }
        let opener = match ch {
            ')' => Some('('),
            ']' => Some('['),
            '}' => Some('{'),
            _ => None,
        };
        if let Some(opener) = opener {
            let close_count = chars.iter().filter(|c| **c == ch).count();
            let open_count = chars.iter().filter(|c| **c == opener).count();
            if close_count > open_count {
                chars.pop();
                suffix.insert(0, ch);
                continue;
            }
        }
        break;
    }
    (chars.into_iter().collect(), suffix.into_iter().collect())
}

fn autolink_url_match(text: &str, from: usize) -> Option<(usize, usize)> {
    let mut search = from;
    while search < text.len() {
        let start = find_ascii_ci(text, "http", search)?;
        let suffix = &text[start..];
        let lower: String = suffix
            .chars()
            .take(8)
            .collect::<String>()
            .to_ascii_lowercase();
        let scheme_len = if lower.starts_with("https://") {
            8
        } else if lower.starts_with("http://") {
            7
        } else {
            search = start + 1;
            continue;
        };
        let base_end = start + scheme_len;
        let mut end = base_end;
        for (idx, ch) in text[base_end..].char_indices() {
            if ch.is_whitespace()
                || matches!(ch, '<' | '>' | '"' | '\'' | '`' | '*' | '|' | '[' | ']')
            {
                break;
            }
            end = base_end + idx + ch.len_utf8();
        }
        if end > base_end {
            return Some((start, end));
        }
        search = start + 1;
    }
    None
}

fn autolink_host_ok(url: &str) -> bool {
    let lower = url.to_ascii_lowercase();
    let rest = if lower.starts_with("https://") {
        &url[8..]
    } else if lower.starts_with("http://") {
        &url[7..]
    } else {
        return false;
    };
    let Some(first) = rest.chars().next() else {
        return false;
    };
    !(first == '/' || first == '?' || first.is_whitespace())
}

fn replace_autolinks(text: &str, tok: &mut InlineTokenizer) -> String {
    let mut out = String::new();
    let mut i = 0usize;
    while let Some((start, end)) = autolink_url_match(text, i) {
        out.push_str(&text[i..start]);
        let raw = &text[start..end];
        let (url, suffix) = trim_autolink(raw);
        if !autolink_host_ok(&url) {
            out.push_str(raw);
        } else {
            let escaped = html_escape(&url);
            let snippet =
                format!("<a href=\"{escaped}\" target=\"_blank\" rel=\"noopener\">{escaped}</a>");
            out.push_str(&tok.stash(snippet));
            out.push_str(&suffix);
        }
        i = end;
    }
    out.push_str(&text[i..]);
    out
}

fn prev_char(text: &str, idx: usize) -> Option<char> {
    text[..idx].chars().next_back()
}

fn next_char(text: &str, idx: usize) -> Option<char> {
    text[idx..].chars().next()
}

fn replace_bold(text: &str) -> String {
    let mut out = String::new();
    let mut i = 0usize;
    while i < text.len() {
        if text[i..].starts_with("**") {
            let content_start = i + 2;
            let mut end = None;
            for (off, ch) in text[content_start..].char_indices() {
                if ch == '*' {
                    end = Some(content_start + off);
                    break;
                }
            }
            if let Some(close) = end
                && close > content_start
                && text[close..].starts_with("**")
            {
                out.push_str("<strong>");
                out.push_str(&text[content_start..close]);
                out.push_str("</strong>");
                i = close + 2;
                continue;
            }
        }
        let ch = text[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn replace_star_italic(text: &str) -> String {
    let mut out = String::new();
    let mut i = 0usize;
    while i < text.len() {
        let ch = text[i..].chars().next().unwrap();
        if ch == '*' {
            let prev_star = prev_char(text, i) == Some('*');
            if !prev_star {
                let content_start = i + 1;
                let mut end = None;
                for (off, c) in text[content_start..].char_indices() {
                    if c == '*' {
                        end = Some(content_start + off);
                        break;
                    }
                }
                if let Some(close) = end {
                    let after = next_char(text, close + 1);
                    if close > content_start && after != Some('*') {
                        out.push_str("<em>");
                        out.push_str(&text[content_start..close]);
                        out.push_str("</em>");
                        i = close + 1;
                        continue;
                    }
                }
            }
        }
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn is_ascii_word(ch: char) -> bool {
    ch.is_ascii_alphanumeric() || ch == '_'
}

fn replace_underscore_italic(text: &str) -> String {
    let mut out = String::new();
    let mut i = 0usize;
    while i < text.len() {
        let ch = text[i..].chars().next().unwrap();
        if ch == '_' {
            let prev_ok = prev_char(text, i).is_none_or(|c| !is_ascii_word(c));
            if prev_ok {
                let content_start = i + 1;
                let mut end = None;
                for (off, c) in text[content_start..].char_indices() {
                    if c == '_' {
                        end = Some(content_start + off);
                        break;
                    }
                    if c == '\n' {
                        break;
                    }
                }
                if let Some(close) = end {
                    let after = next_char(text, close + 1);
                    if close > content_start && after.is_none_or(|c| !is_ascii_word(c)) {
                        out.push_str("<em>");
                        out.push_str(&text[content_start..close]);
                        out.push_str("</em>");
                        i = close + 1;
                        continue;
                    }
                }
            }
        }
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Render inline markdown (code spans, images, links, emphasis) to HTML.
pub fn render_inline(text: &str) -> String {
    let mut tok = InlineTokenizer { tokens: Vec::new() };
    let mut work = replace_code_spans(text, &mut tok);
    work = replace_images(&work, &mut tok);
    work = replace_links(&work, &mut tok);
    work = replace_autolinks(&work, &mut tok);
    work = html_escape(&work);
    work = replace_bold(&work);
    work = replace_star_italic(&work);
    work = replace_underscore_italic(&work);
    for idx in (0..tok.tokens.len()).rev() {
        let placeholder = format!("\u{0}TOK{idx}\u{0}");
        work = work.replace(&placeholder, &tok.tokens[idx]);
    }
    work
}

// ---------- fenced SVG / diagram-design ----------

const MAX_DIAGRAM_BYTES: usize = 2 * 1024 * 1024;
const SVG_NS: &str = "http://www.w3.org/2000/svg";
const XLINK_NS: &str = "http://www.w3.org/1999/xlink";
const XML_NS: &str = "http://www.w3.org/XML/1998/namespace";

fn local_name(name: &str) -> &str {
    name.rsplit('}').next().unwrap_or(name)
}

fn find_ascii_ci(haystack: &str, needle: &str, from: usize) -> Option<usize> {
    let h = haystack.as_bytes();
    let n = needle.as_bytes();
    if n.is_empty() || from > h.len() {
        return None;
    }
    let mut i = from;
    while i + n.len() <= h.len() {
        if h[i..i + n.len()]
            .iter()
            .zip(n.iter())
            .all(|(a, b)| a.eq_ignore_ascii_case(b))
        {
            return Some(i);
        }
        i += 1;
    }
    None
}

fn rfind_ascii_ci(haystack: &str, needle: &str) -> Option<usize> {
    let h = haystack.as_bytes();
    let n = needle.as_bytes();
    if n.is_empty() || n.len() > h.len() {
        return None;
    }
    let mut i = h.len() - n.len() + 1;
    while i > 0 {
        i -= 1;
        if h[i..i + n.len()]
            .iter()
            .zip(n.iter())
            .all(|(a, b)| a.eq_ignore_ascii_case(b))
        {
            return Some(i);
        }
    }
    None
}

fn is_word_char(ch: char) -> bool {
    ch.is_alphanumeric() || ch == '_'
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct XmlNode {
    tag: String,
    attrs: Vec<(String, String)>,
    text: String,
    tail: String,
    children: Vec<XmlNode>,
}

fn normalize_xml_line_endings(text: &str) -> Vec<char> {
    let mut out = Vec::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\r' {
            if chars.peek() == Some(&'\n') {
                chars.next();
            }
            out.push('\n');
        } else {
            out.push(ch);
        }
    }
    out
}

fn valid_xml_char(code: u32) -> bool {
    code == 0x9
        || code == 0xA
        || code == 0xD
        || (0x20..=0xD7FF).contains(&code)
        || (0xE000..=0xFFFD).contains(&code)
        || (0x10000..=0x10FFFF).contains(&code)
}

struct XmlParser {
    chars: Vec<char>,
    pos: usize,
    depth_limit: usize,
}

impl XmlParser {
    fn peek(&self) -> Option<char> {
        self.chars.get(self.pos).copied()
    }
    fn bump(&mut self) -> Option<char> {
        let ch = self.chars.get(self.pos).copied()?;
        self.pos += 1;
        Some(ch)
    }
    fn starts_with(&self, s: &str) -> bool {
        for (idx, ch) in (self.pos..).zip(s.chars()) {
            if self.chars.get(idx) != Some(&ch) {
                return false;
            }
        }
        true
    }
    fn skip_ws(&mut self) {
        while let Some(ch) = self.peek() {
            if matches!(ch, ' ' | '\t' | '\n' | '\r') {
                self.pos += 1;
            } else {
                break;
            }
        }
    }
    fn parse_name(&mut self) -> Result<String, String> {
        let start = self.pos;
        while let Some(ch) = self.peek() {
            if ch.is_whitespace() || matches!(ch, '/' | '>' | '=' | '<' | '&' | '"' | '\'') {
                break;
            }
            self.pos += 1;
        }
        if self.pos == start {
            return Err("expected name".into());
        }
        Ok(self.chars[start..self.pos].iter().collect())
    }
    fn parse_reference(&mut self) -> Result<char, String> {
        // self.pos is at '&'
        self.pos += 1;
        let start = self.pos;
        while let Some(ch) = self.peek() {
            if ch == ';' {
                break;
            }
            if ch.is_whitespace() || matches!(ch, '<' | '&') {
                return Err("bad entity".into());
            }
            self.pos += 1;
        }
        if self.peek() != Some(';') {
            return Err("unterminated entity".into());
        }
        let body: String = self.chars[start..self.pos].iter().collect();
        self.pos += 1;
        if let Some(rest) = body.strip_prefix('#') {
            let (radix, digits) = if let Some(hex) = rest.strip_prefix('x') {
                (16, hex)
            } else if let Some(hex) = rest.strip_prefix('X') {
                (16, hex)
            } else {
                (10, rest)
            };
            if digits.is_empty() {
                return Err("bad char ref".into());
            }
            let code =
                u32::from_str_radix(digits, radix).map_err(|_| "bad char ref".to_string())?;
            if !valid_xml_char(code) {
                return Err("invalid char ref".into());
            }
            return char::from_u32(code).ok_or_else(|| "invalid char ref".into());
        }
        match body.as_str() {
            "amp" => Ok('&'),
            "lt" => Ok('<'),
            "gt" => Ok('>'),
            "quot" => Ok('"'),
            "apos" => Ok('\''),
            _ => Err("undefined entity".into()),
        }
    }
    fn parse_text_into(&mut self, target: &mut String, stop_at_lt: bool) -> Result<(), String> {
        while let Some(ch) = self.peek() {
            if stop_at_lt && ch == '<' {
                break;
            }
            if ch == '&' {
                let decoded = self.parse_reference()?;
                target.push(decoded);
                continue;
            }
            self.pos += 1;
            target.push(ch);
        }
        Ok(())
    }
    fn skip_misc(&mut self) -> Result<(), String> {
        loop {
            self.skip_ws();
            if self.starts_with("<!--") {
                self.pos += 4;
                loop {
                    if self.pos >= self.chars.len() {
                        return Err("unterminated comment".into());
                    }
                    if self.starts_with("-->") {
                        self.pos += 3;
                        break;
                    }
                    self.pos += 1;
                }
            } else if self.starts_with("<?") {
                self.pos += 2;
                loop {
                    if self.pos >= self.chars.len() {
                        return Err("unterminated pi".into());
                    }
                    if self.starts_with("?>") {
                        self.pos += 2;
                        break;
                    }
                    self.pos += 1;
                }
            } else {
                break;
            }
        }
        Ok(())
    }
    fn parse_attr_value(&mut self) -> Result<String, String> {
        let quote = self.bump().ok_or_else(|| "missing quote".to_string())?;
        let mut value = String::new();
        loop {
            let Some(ch) = self.bump() else {
                return Err("unterminated attr".into());
            };
            if ch == quote {
                break;
            }
            if ch == '<' {
                return Err("bad attr".into());
            }
            if ch == '&' {
                self.pos -= 1;
                let decoded = self.parse_reference()?;
                value.push(decoded);
                continue;
            }
            if matches!(ch, '\t' | '\n') {
                value.push(' ');
            } else {
                value.push(ch);
            }
        }
        Ok(value)
    }
    fn parse_element(
        &mut self,
        scope: &HashMap<String, String>,
        depth: usize,
    ) -> Result<(XmlNode, String), String> {
        if depth > self.depth_limit {
            return Err("too deep".into());
        }
        if self.bump() != Some('<') {
            return Err("expected tag".into());
        }
        let raw_name = self.parse_name()?;
        let mut raw_attrs: Vec<(String, String)> = Vec::new();
        let mut self_closing = false;
        loop {
            self.skip_ws();
            if self.starts_with("/>") {
                self.pos += 2;
                self_closing = true;
                break;
            }
            if self.peek() == Some('>') {
                self.pos += 1;
                break;
            }
            let name = self.parse_name()?;
            self.skip_ws();
            if self.bump() != Some('=') {
                return Err("expected =".into());
            }
            self.skip_ws();
            let value = self.parse_attr_value()?;
            if raw_attrs.iter().any(|(n, _)| n == &name) {
                return Err("duplicate attribute".into());
            }
            raw_attrs.push((name, value));
        }
        let mut new_scope = scope.clone();
        for (name, value) in &raw_attrs {
            if name == "xmlns" {
                if value.is_empty() {
                    new_scope.remove("");
                } else {
                    new_scope.insert(String::new(), value.clone());
                }
            } else if let Some(prefix) = name.strip_prefix("xmlns:") {
                if value.is_empty() {
                    return Err("empty namespace".into());
                }
                new_scope.insert(prefix.to_string(), value.clone());
            }
        }
        let tag = resolve_name(&raw_name, &new_scope, true)?;
        let mut attrs = Vec::new();
        for (name, value) in raw_attrs {
            if name == "xmlns" || name.starts_with("xmlns:") {
                continue;
            }
            let key = if name.contains(':') {
                resolve_name(&name, &new_scope, false)?
            } else {
                name
            };
            if attrs.iter().any(|(k, _): &(String, String)| k == &key) {
                return Err("duplicate expanded attribute".into());
            }
            attrs.push((key, value));
        }
        let mut node = XmlNode {
            tag,
            attrs,
            text: String::new(),
            tail: String::new(),
            children: Vec::new(),
        };
        if self_closing {
            return Ok((node, raw_name));
        }
        loop {
            if self.pos >= self.chars.len() {
                return Err("unclosed element".into());
            }
            if self.starts_with("</") {
                self.pos += 2;
                let close_name = self.parse_name()?;
                self.skip_ws();
                if self.bump() != Some('>') {
                    return Err("bad close tag".into());
                }
                if close_name != raw_name {
                    return Err("mismatched close tag".into());
                }
                break;
            }
            if self.starts_with("<!--") {
                self.pos += 4;
                loop {
                    if self.pos >= self.chars.len() {
                        return Err("unterminated comment".into());
                    }
                    if self.starts_with("-->") {
                        self.pos += 3;
                        break;
                    }
                    self.pos += 1;
                }
                continue;
            }
            if self.starts_with("<?") {
                self.pos += 2;
                loop {
                    if self.pos >= self.chars.len() {
                        return Err("unterminated pi".into());
                    }
                    if self.starts_with("?>") {
                        self.pos += 2;
                        break;
                    }
                    self.pos += 1;
                }
                continue;
            }
            if self.starts_with("<![CDATA[") {
                self.pos += 9;
                let mut chunk = String::new();
                loop {
                    if self.pos >= self.chars.len() {
                        return Err("unterminated cdata".into());
                    }
                    if self.starts_with("]]>") {
                        self.pos += 3;
                        break;
                    }
                    let Some(ch) = self.bump() else { break };
                    chunk.push(ch);
                }
                append_text(&mut node, &chunk);
                continue;
            }
            if self.peek() == Some('<') {
                let (child, _) = self.parse_element(&new_scope, depth + 1)?;
                node.children.push(child);
                continue;
            }
            if self.starts_with("<!") || self.starts_with("</") {
                return Err("unsupported markup".into());
            }
            let mut chunk = String::new();
            self.parse_text_into(&mut chunk, true)?;
            if chunk.is_empty() {
                return Err("unexpected char".into());
            }
            append_text(&mut node, &chunk);
        }
        Ok((node, raw_name))
    }
}

fn resolve_name(
    raw: &str,
    scope: &HashMap<String, String>,
    is_element: bool,
) -> Result<String, String> {
    if let Some((prefix, local)) = raw.split_once(':') {
        let uri = if prefix == "xml" {
            XML_NS
        } else if prefix == "xmlns" {
            return Err("bad prefix".into());
        } else {
            scope
                .get(prefix)
                .ok_or_else(|| "unbound prefix".to_string())?
                .as_str()
        };
        Ok(format!("{{{uri}}}{local}"))
    } else if is_element {
        if let Some(uri) = scope.get("")
            && !uri.is_empty()
        {
            return Ok(format!("{{{uri}}}{raw}"));
        }
        Ok(raw.to_string())
    } else {
        Ok(raw.to_string())
    }
}

fn append_text(node: &mut XmlNode, chunk: &str) {
    if let Some(child) = node.children.last_mut() {
        child.tail.push_str(chunk);
    } else {
        node.text.push_str(chunk);
    }
}

fn parse_xml(candidate: &str) -> Result<XmlNode, String> {
    let chars = normalize_xml_line_endings(candidate);
    let mut start = 0;
    if chars.first() == Some(&'\u{feff}') {
        start = 1;
    }
    let mut parser = XmlParser {
        chars,
        pos: start,
        depth_limit: 1000,
    };
    parser.skip_misc()?;
    if parser.peek() != Some('<') {
        return Err("missing root".into());
    }
    let mut scope = HashMap::new();
    scope.insert("xml".to_string(), XML_NS.to_string());
    let (root, _) = parser.parse_element(&scope, 0)?;
    parser.skip_misc()?;
    if parser.pos != parser.chars.len() {
        return Err("junk after document element".into());
    }
    Ok(root)
}

fn ensure_svg_namespace(node: &mut XmlNode) {
    if !node.tag.starts_with('{') {
        node.tag = format!("{{{SVG_NS}}}{}", node.tag);
    }
    for child in &mut node.children {
        ensure_svg_namespace(child);
    }
}

fn html_unescape_basic(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::new();
    let mut i = 0;
    while i < chars.len() {
        if chars[i] != '&' {
            out.push(chars[i]);
            i += 1;
            continue;
        }
        let rest_start = i + 1;
        let mut j = rest_start;
        while j < chars.len() && chars[j] != ';' && j - rest_start < 32 && !chars[j].is_whitespace()
        {
            j += 1;
        }
        if j >= chars.len() || chars[j] != ';' {
            out.push('&');
            i += 1;
            continue;
        }
        let body: String = chars[rest_start..j].iter().collect();
        let decoded = if let Some(num) = body.strip_prefix('#') {
            let (radix, digits) = if let Some(hex) = num.strip_prefix('x') {
                (16, hex)
            } else if let Some(hex) = num.strip_prefix('X') {
                (16, hex)
            } else {
                (10, num)
            };
            u32::from_str_radix(digits, radix).ok().and_then(|code| {
                let code = if code == 0 || (0xD800..=0xDFFF).contains(&code) || code > 0x10FFFF {
                    0xFFFD
                } else {
                    code
                };
                char::from_u32(code)
            })
        } else {
            match body.as_str() {
                "amp" => Some('&'),
                "lt" => Some('<'),
                "gt" => Some('>'),
                "quot" => Some('"'),
                "apos" => Some('\''),
                "nbsp" => Some('\u{a0}'),
                "Tab" => Some('\t'),
                "NewLine" => Some('\n'),
                _ => None,
            }
        };
        if let Some(ch) = decoded {
            out.push(ch);
            i = j + 1;
        } else {
            out.push('&');
            i += 1;
        }
    }
    out
}

fn is_svg_event_attr(local: &str) -> bool {
    let lower = local.to_ascii_lowercase();
    if !lower.starts_with("on") || lower.len() <= 2 {
        return false;
    }
    lower[2..].chars().all(is_word_char)
}

fn harden_node(node: &mut XmlNode) {
    node.attrs.retain(|(name, value)| {
        let local = local_name(name).to_lowercase();
        if is_svg_event_attr(&local) {
            return false;
        }
        if local == "href" || local == "src" {
            let unescaped = html_unescape_basic(value);
            let stripped: String = unescaped
                .chars()
                .filter(|ch| !((*ch as u32) <= 0x20))
                .collect();
            return stripped.starts_with('#');
        }
        true
    });
    node.children.retain(|child| {
        !matches!(
            local_name(&child.tag).to_lowercase().as_str(),
            "script" | "foreignobject"
        )
    });
    for child in &mut node.children {
        harden_node(child);
    }
}

fn escape_cdata(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            other => out.push(other),
        }
    }
    out
}

fn escape_attrib(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\r' => out.push_str("&#13;"),
            '\n' => out.push_str("&#10;"),
            '\t' => out.push_str("&#09;"),
            other => out.push(other),
        }
    }
    out
}

struct QNames {
    map: HashMap<String, String>,
    namespaces: Vec<(String, String)>,
}

fn collect_qnames(node: &XmlNode, q: &mut QNames) {
    add_qname(&node.tag, q);
    for (key, _) in &node.attrs {
        add_qname(key, q);
    }
    for child in &node.children {
        collect_qnames(child, q);
    }
}

fn add_qname(name: &str, q: &mut QNames) {
    if q.map.contains_key(name) {
        return;
    }
    if let Some(rest) = name.strip_prefix('{')
        && let Some((uri, tag)) = rest.split_once('}')
    {
        let prefix = if let Some((_, prefix)) = q.namespaces.iter().find(|(u, _)| u == uri) {
            prefix.clone()
        } else if uri == SVG_NS {
            String::new()
        } else if uri == XLINK_NS {
            "xlink".to_string()
        } else if uri == XML_NS {
            "xml".to_string()
        } else {
            format!("ns{}", q.namespaces.len())
        };
        if prefix != "xml" && !q.namespaces.iter().any(|(u, _)| u == uri) {
            q.namespaces.push((uri.to_string(), prefix.clone()));
        }
        let serialized = if prefix.is_empty() {
            tag.to_string()
        } else {
            format!("{prefix}:{tag}")
        };
        q.map.insert(name.to_string(), serialized);
        return;
    }
    q.map.insert(name.to_string(), name.to_string());
}

fn serialize_node(
    node: &XmlNode,
    q: &QNames,
    root_ns: Option<&[(String, String)]>,
    out: &mut String,
) {
    let tag = q
        .map
        .get(&node.tag)
        .cloned()
        .unwrap_or_else(|| node.tag.clone());
    out.push('<');
    out.push_str(&tag);
    if let Some(namespaces) = root_ns {
        let mut sorted: Vec<&(String, String)> = namespaces.iter().collect();
        sorted.sort_by(|a, b| a.1.cmp(&b.1));
        for (uri, prefix) in sorted {
            if prefix.is_empty() {
                out.push_str(&format!(" xmlns=\"{}\"", escape_attrib(uri)));
            } else {
                out.push_str(&format!(" xmlns:{prefix}=\"{}\"", escape_attrib(uri)));
            }
        }
    }
    for (key, value) in &node.attrs {
        let key_q = q.map.get(key).cloned().unwrap_or_else(|| key.clone());
        out.push(' ');
        out.push_str(&key_q);
        out.push_str("=\"");
        out.push_str(&escape_attrib(value));
        out.push('"');
    }
    if !node.text.is_empty() || !node.children.is_empty() {
        out.push('>');
        out.push_str(&escape_cdata(&node.text));
        for child in &node.children {
            serialize_node(child, q, None, out);
        }
        out.push_str("</");
        out.push_str(&tag);
        out.push('>');
    } else {
        out.push_str(" />");
    }
    if !node.tail.is_empty() {
        out.push_str(&escape_cdata(&node.tail));
    }
}

fn base64_encode(bytes: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    let mut i = 0;
    while i < bytes.len() {
        let b0 = bytes[i] as u32;
        let b1 = if i + 1 < bytes.len() {
            bytes[i + 1] as u32
        } else {
            0
        };
        let b2 = if i + 2 < bytes.len() {
            bytes[i + 2] as u32
        } else {
            0
        };
        let triple = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((triple >> 18) & 63) as usize] as char);
        out.push(TABLE[((triple >> 12) & 63) as usize] as char);
        if i + 1 < bytes.len() {
            out.push(TABLE[((triple >> 6) & 63) as usize] as char);
        } else {
            out.push('=');
        }
        if i + 2 < bytes.len() {
            out.push(TABLE[(triple & 63) as usize] as char);
        } else {
            out.push('=');
        }
        i += 3;
    }
    out
}

/// Build an inline SVG data URL for diagram fences when the SVG is safe.
pub fn diagram_img_src(text: &str) -> Option<String> {
    if text.chars().count() > MAX_DIAGRAM_BYTES {
        return None;
    }
    let mut start = find_ascii_ci(text, "<svg", 0);
    while let Some(pos) = start {
        let after = text[pos + 4..].chars().next();
        if after.is_none_or(|ch| !is_word_char(ch)) {
            start = Some(pos);
            break;
        }
        start = find_ascii_ci(text, "<svg", pos + 1);
    }
    let start = start?;
    let end = rfind_ascii_ci(text, "</svg")?;
    if end < start {
        return None;
    }
    let tail_slice = &text[end..];
    let after_close = tail_slice[5..].chars().next();
    if after_close.is_some_and(is_word_char) {
        return None;
    }
    let tail_rel = tail_slice.find('>')?;
    let tail = &tail_slice[..=tail_rel];
    let candidate = format!("{}{}", &text[start..end], tail);
    let mut root = parse_xml(&candidate).ok()?;
    if local_name(&root.tag).to_lowercase() != "svg" {
        return None;
    }
    ensure_svg_namespace(&mut root);
    harden_node(&mut root);
    let mut q = QNames {
        map: HashMap::new(),
        namespaces: Vec::new(),
    };
    q.map.insert("__none__".into(), "__none__".into());
    collect_qnames(&root, &mut q);
    let mut svg = String::new();
    serialize_node(&root, &q, Some(&q.namespaces), &mut svg);
    Some(format!(
        "data:image/svg+xml;base64,{}",
        base64_encode(svg.as_bytes())
    ))
}

// ---------- block markdown ----------

fn is_hr(stripped: &str) -> bool {
    matches!(stripped, "---" | "***" | "___")
}

fn fence_open(stripped: &str) -> Option<(char, usize, &str)> {
    let ch = stripped.chars().next()?;
    if ch != '`' && ch != '~' {
        return None;
    }
    let count = stripped.chars().take_while(|c| *c == ch).count();
    if count < 3 {
        return None;
    }
    Some((ch, count, stripped[count..].trim()))
}

fn is_fence_close(line: &str, ch: char, count: usize) -> bool {
    let stripped = line.trim();
    let run = stripped.chars().take_while(|c| *c == ch).count();
    run >= count && stripped[run..].trim().is_empty()
}

fn heading(stripped: &str) -> Option<(usize, &str)> {
    let level = stripped.chars().take_while(|c| *c == '#').count();
    if !(1..=6).contains(&level) {
        return None;
    }
    let rest = &stripped[level..];
    let mut chars = rest.chars();
    let first = chars.next()?;
    if !first.is_whitespace() {
        return None;
    }
    let ws_len: usize = rest
        .chars()
        .take_while(|c| c.is_whitespace())
        .map(char::len_utf8)
        .sum();
    let text = &rest[ws_len..];
    if text.is_empty() {
        None
    } else {
        Some((level, text))
    }
}

fn is_table_sep(line: &str) -> bool {
    let stripped = line.trim();
    if !stripped.contains('|') {
        return false;
    }
    let inner = stripped.trim_matches('|');
    let cells: Vec<&str> = inner.split('|').map(str::trim).collect();
    if cells.is_empty() {
        return false;
    }
    cells.iter().all(|cell| {
        let bytes = cell.as_bytes();
        if bytes.len() < 2 {
            return false;
        }
        let mut start = 0;
        let mut end = bytes.len();
        if bytes.first() == Some(&b':') {
            start = 1;
        }
        if end > start && bytes[end - 1] == b':' {
            end -= 1;
        }
        end > start && end - start >= 2 && bytes[start..end].iter().all(|b| *b == b'-')
    })
}

fn split_table_row(line: &str) -> Vec<String> {
    line.trim()
        .trim_matches('|')
        .split('|')
        .map(|cell| cell.trim().to_string())
        .collect()
}

fn list_item_match(s: &str) -> Option<String> {
    let rest = if let Some(after) = s.strip_prefix('-').or_else(|| s.strip_prefix('*')) {
        after
    } else {
        let digits = s.chars().take_while(|c| c.is_ascii_digit()).count();
        if digits == 0 {
            return None;
        }
        let after = &s[digits..];
        after
            .strip_prefix('.')
            .or_else(|| after.strip_prefix(')'))?
    };
    if !rest.chars().next().is_some_and(char::is_whitespace) {
        return None;
    }
    let stripped = rest.trim_start();
    if stripped.is_empty() {
        None
    } else {
        Some(stripped.to_string())
    }
}

fn is_list_start(stripped: &str) -> bool {
    if list_item_match(stripped).is_none() {
        return false;
    }
    let mut chars = stripped.chars();
    let first = chars.next().unwrap();
    if first == '-' || first == '*' {
        return stripped[1..]
            .chars()
            .next()
            .is_some_and(char::is_whitespace);
    }
    let digits = stripped.chars().take_while(|c| c.is_ascii_digit()).count();
    let rest = &stripped[digits..];
    if let Some(after) = rest.strip_prefix('.').or_else(|| rest.strip_prefix(')')) {
        return after.chars().next().is_some_and(char::is_whitespace);
    }
    false
}

/// Render markdown to HTML.
pub fn markdown_to_html(md: &str) -> String {
    let lines = split_lines(md);
    let mut out: Vec<String> = Vec::new();
    let mut i = 0usize;
    while i < lines.len() {
        let line = lines[i];
        let stripped = line.trim();
        if stripped.is_empty() {
            i += 1;
            continue;
        }
        if let Some((fence_ch, fence_len, info)) = fence_open(stripped) {
            let lang = info.to_string();
            let mut code_lines: Vec<&str> = Vec::new();
            i += 1;
            while i < lines.len() && !is_fence_close(lines[i], fence_ch, fence_len) {
                code_lines.push(lines[i]);
                i += 1;
            }
            i += 1;
            let code_body = code_lines.join("\n");
            let lower_lang = lang.to_lowercase();
            let lang_tag = lower_lang.split_whitespace().next().unwrap_or("");
            if lower_lang == "mermaid" {
                out.push(format!(
                    "<div class=\"mermaid-wrap\"><pre class=\"mermaid\">{}</pre></div>",
                    html_escape(&code_body)
                ));
            } else if lower_lang == "svg" || lower_lang == "diagram-design" {
                if let Some(src) = diagram_img_src(&code_body) {
                    out.push(format!(
                        "<div class=\"diagram-wrap\"><img class=\"diagram-img\" alt=\"diagram\" src=\"{src}\"></div>"
                    ));
                } else {
                    let cls = if lang.is_empty() {
                        String::new()
                    } else {
                        format!(" class=\"lang-{}\"", html_escape(&lang))
                    };
                    out.push(format!(
                        "<pre><code{cls}>{}</code></pre>",
                        html_escape(&code_body)
                    ));
                }
            } else if lang_tag == "openui" {
                out.push(format!(
                    "<pre><code class=\"lang-openui\">{}</code></pre>",
                    html_escape(&code_body)
                ));
            } else {
                let cls = if lang.is_empty() {
                    String::new()
                } else {
                    format!(" class=\"lang-{}\"", html_escape(&lang))
                };
                out.push(format!(
                    "<pre><code{cls}>{}</code></pre>",
                    html_escape(&code_body)
                ));
            }
            continue;
        }
        if is_hr(stripped) {
            out.push("<hr>".to_string());
            i += 1;
            continue;
        }
        if let Some((level, text)) = heading(stripped) {
            out.push(format!("<h{level}>{}</h{level}>", render_inline(text)));
            i += 1;
            continue;
        }
        if stripped.contains('|') && i + 1 < lines.len() && is_table_sep(lines[i + 1]) {
            let headers = split_table_row(line);
            i += 2;
            let mut rows: Vec<Vec<String>> = Vec::new();
            while i < lines.len() && lines[i].contains('|') && !lines[i].trim().is_empty() {
                rows.push(split_table_row(lines[i]));
                i += 1;
            }
            let ths: String = headers
                .iter()
                .map(|h| format!("<th>{}</th>", render_inline(h)))
                .collect();
            let mut trs = String::new();
            for row in rows {
                let mut padded = row.clone();
                while padded.len() < headers.len() {
                    padded.push(String::new());
                }
                let tds: String = padded
                    .iter()
                    .take(headers.len())
                    .map(|c| format!("<td>{}</td>", render_inline(c)))
                    .collect();
                trs.push_str(&format!("<tr>{tds}</tr>"));
            }
            out.push(format!(
                "<div class=\"table-wrap\"><table><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table></div>"
            ));
            continue;
        }
        if stripped.starts_with('>') {
            let mut qlines: Vec<String> = Vec::new();
            while i < lines.len() && lines[i].trim().starts_with('>') {
                let trimmed = lines[i].trim();
                let after = trimmed.trim_start_matches('>').trim();
                qlines.push(after.to_string());
                i += 1;
            }
            out.push(format!(
                "<blockquote>{}</blockquote>",
                render_inline(&qlines.join(" "))
            ));
            continue;
        }
        if is_list_start(stripped) {
            let ordered = stripped.chars().next().is_some_and(|c| c.is_ascii_digit());
            let tag = if ordered { "ol" } else { "ul" };
            let mut items: Vec<String> = Vec::new();
            while i < lines.len() {
                let s = lines[i].trim();
                let Some(item) = list_item_match(s) else {
                    break;
                };
                if !is_list_start(s) {
                    break;
                }
                items.push(format!("<li>{}</li>", render_inline(&item)));
                i += 1;
            }
            out.push(format!("<{tag}>{}</{tag}>", items.concat()));
            continue;
        }
        let mut plines: Vec<String> = Vec::new();
        while i < lines.len() {
            let s = lines[i].trim();
            let table_break = s.contains('|') && i + 1 < lines.len() && is_table_sep(lines[i + 1]);
            if !s.is_empty()
                && (fence_open(s).is_some()
                    || s.starts_with('#')
                    || s.starts_with('>')
                    || is_hr(s)
                    || is_list_start(s)
                    || table_break)
            {
                break;
            }
            if s.is_empty() {
                break;
            }
            plines.push(s.to_string());
            i += 1;
        }
        if plines.is_empty() {
            // Defensive progress for malformed headings so the parser cannot spin.
            plines.push(stripped.to_string());
            i += 1;
        }
        out.push(format!("<p>{}</p>", render_inline(&plines.join(" "))));
    }
    out.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn markdown_inline_and_blocks() {
        assert_eq!(markdown_to_html("Hello board"), "<p>Hello board</p>");
        assert_eq!(markdown_to_html("## Title"), "<h2>Title</h2>");
        assert_eq!(
            markdown_to_html("**bold** and `code`"),
            "<p><strong>bold</strong> and <code>code</code></p>"
        );
        assert_eq!(
            markdown_to_html("https://x.example/p?b=1&c=2"),
            "<p><a href=\"https://x.example/p?b=1&amp;c=2\" target=\"_blank\" rel=\"noopener\">https://x.example/p?b=1&amp;c=2</a></p>"
        );
        assert_eq!(
            markdown_to_html("a_b_c _italic_"),
            "<p>a_b_c <em>italic</em></p>"
        );
        assert_eq!(
            markdown_to_html("~~~\ncode\n~~~"),
            "<pre><code>code</code></pre>"
        );
        assert_eq!(
            markdown_to_html("~~~mermaid\nflowchart LR\n~~~"),
            "<div class=\"mermaid-wrap\"><pre class=\"mermaid\">flowchart LR</pre></div>"
        );
        assert_eq!(
            markdown_to_html("~~~~python\nprint(1)\n~~~~"),
            "<pre><code class=\"lang-python\">print(1)</code></pre>"
        );
        assert_eq!(
            markdown_to_html("~~~OpenUI\nroot = Report(\"x\", \"ok\", [])\n~~~"),
            "<pre><code class=\"lang-openui\">root = Report(&quot;x&quot;, &quot;ok&quot;, [])</code></pre>"
        );
        assert_eq!(
            markdown_to_html("```openui\nroot = Report(\"x\", \"ok\", [])"),
            "<pre><code class=\"lang-openui\">root = Report(&quot;x&quot;, &quot;ok&quot;, [])</code></pre>"
        );
        assert_eq!(markdown_to_html("##### Small"), "<h5>Small</h5>");
        assert_eq!(markdown_to_html("###### Smaller"), "<h6>Smaller</h6>");
    }

    #[test]
    fn svg_hardening_and_serialization() {
        let svg =
            diagram_img_src("<svg viewBox=\"0 0 4 4\"><rect width=\"4\" height=\"4\"/></svg>")
                .unwrap();
        let decoded = {
            let b64 = svg.split(',').nth(1).unwrap();
            let table = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
            let mut bytes = Vec::new();
            let vals: Vec<u8> = b64
                .bytes()
                .filter(|b| *b != b'=')
                .map(|b| table.iter().position(|t| *t == b).unwrap() as u8)
                .collect();
            for chunk in vals.chunks(4) {
                let mut n = 0u32;
                for (idx, v) in chunk.iter().enumerate() {
                    n |= (*v as u32) << (18 - 6 * idx);
                }
                bytes.push((n >> 16) as u8);
                if chunk.len() > 2 {
                    bytes.push((n >> 8) as u8);
                }
                if chunk.len() > 3 {
                    bytes.push(n as u8);
                }
            }
            String::from_utf8(bytes).unwrap()
        };
        assert_eq!(
            decoded,
            "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 4 4\"><rect width=\"4\" height=\"4\" /></svg>"
        );
    }

    #[test]
    fn qa_reply_actions() {
        let qs = vec![
            json!({"id":"q1","prompt":"Pick","options":[{"label":"Alpha","recommended":true},{"label":"Beta","recommended":false}]}),
        ];
        let mut form = HashMap::new();
        form.insert("action".to_string(), vec!["submit".to_string()]);
        form.insert("q1".to_string(), vec!["Beta".to_string()]);
        assert_eq!(format_qa_reply(&qs, &form), "[bridge:answers]\n1. Beta");
        let mut defaults = HashMap::new();
        defaults.insert("action".to_string(), vec!["proceed_defaults".to_string()]);
        assert_eq!(
            format_qa_reply(&qs, &defaults),
            "do it\n\nUse defaults:\n1. Alpha"
        );
    }
}
