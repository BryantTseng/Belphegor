//! Markdown -> HTML for card/comment bodies.
//!
//! Mirrors the block structure of `report/markdown.py::markdown_to_html` for the
//! constructs board bodies use: headings, paragraphs, lists, blockquotes,
//! fences, rules, inline code, links, bold and italic. Escaping is done first,
//! so the output is XSS-safe like the Python renderer.
//!
//! shortcut: no SVG/`diagram-design` rasterisation, images, autolinks, tables,
//! or underscore italics; upgrade when card bodies need byte parity with
//! `report/markdown.py` (docs/backend-migration/phase-0-parity-spec.md Phase 1).

pub fn markdown_to_html(md: &str) -> String {
    let lines: Vec<&str> = md.lines().collect();
    let mut out: Vec<String> = Vec::new();
    let mut i = 0;
    while i < lines.len() {
        let stripped = lines[i].trim();

        if stripped.is_empty() {
            i += 1;
            continue;
        }

        if let Some(lang) = stripped.strip_prefix("```") {
            let lang = lang.trim().to_string();
            let mut code: Vec<&str> = Vec::new();
            i += 1;
            while i < lines.len() && !lines[i].trim().starts_with("```") {
                code.push(lines[i]);
                i += 1;
            }
            i += 1; // consume the closing fence
            let body = escape(&code.join("\n"));
            if lang.eq_ignore_ascii_case("mermaid") {
                out.push(format!(
                    "<div class=\"mermaid-wrap\"><pre class=\"mermaid\">{body}</pre></div>"
                ));
            } else if lang.is_empty() {
                out.push(format!("<pre><code>{body}</code></pre>"));
            } else {
                out.push(format!(
                    "<pre><code class=\"lang-{}\">{body}</code></pre>",
                    escape(&lang)
                ));
            }
            continue;
        }

        if matches!(stripped, "---" | "***" | "___") {
            out.push("<hr>".to_string());
            i += 1;
            continue;
        }

        if let Some((level, text)) = heading(stripped) {
            out.push(format!("<h{level}>{}</h{level}>", render_inline(text)));
            i += 1;
            continue;
        }

        if stripped.starts_with('>') {
            let mut parts: Vec<&str> = Vec::new();
            while i < lines.len() && lines[i].trim().starts_with('>') {
                parts.push(lines[i].trim().trim_start_matches('>').trim());
                i += 1;
            }
            out.push(format!(
                "<blockquote>{}</blockquote>",
                render_inline(&parts.join(" "))
            ));
            continue;
        }

        if list_item(stripped).is_some() {
            let ordered = stripped.starts_with(|c: char| c.is_ascii_digit());
            let tag = if ordered { "ol" } else { "ul" };
            let mut items: Vec<String> = Vec::new();
            while i < lines.len() {
                match list_item(lines[i].trim()) {
                    Some(text) => {
                        items.push(format!("<li>{}</li>", render_inline(text)));
                        i += 1;
                    }
                    None => break,
                }
            }
            out.push(format!("<{tag}>{}</{tag}>", items.concat()));
            continue;
        }

        let mut parts: Vec<&str> = Vec::new();
        while i < lines.len() {
            let current = lines[i].trim();
            if current.is_empty()
                || current.starts_with("```")
                || current.starts_with('#')
                || current.starts_with('>')
                || matches!(current, "---" | "***" | "___")
                || list_item(current).is_some()
            {
                break;
            }
            parts.push(current);
            i += 1;
        }
        out.push(format!("<p>{}</p>", render_inline(&parts.join(" "))));
    }
    out.join("\n")
}

fn heading(text: &str) -> Option<(usize, &str)> {
    let level = text.chars().take_while(|c| *c == '#').count();
    if !(1..=4).contains(&level) {
        return None;
    }
    let rest = text[level..].strip_prefix(' ')?.trim();
    if rest.is_empty() {
        None
    } else {
        Some((level, rest))
    }
}

fn list_item(text: &str) -> Option<&str> {
    if let Some(rest) = text.strip_prefix("- ").or_else(|| text.strip_prefix("* ")) {
        return Some(rest.trim());
    }
    let digits = text.chars().take_while(|c| c.is_ascii_digit()).count();
    if digits == 0 {
        return None;
    }
    let rest = text[digits..]
        .strip_prefix('.')
        .or_else(|| text[digits..].strip_prefix(')'))?;
    rest.strip_prefix(' ').map(|item| item.trim())
}

fn render_inline(text: &str) -> String {
    let escaped = escape(text);
    let escaped = inline_code(&escaped);
    let escaped = inline_links(&escaped);
    let escaped = pairs(&escaped, "**", "<strong>", "</strong>");
    pairs(&escaped, "*", "<em>", "</em>")
}

fn inline_code(text: &str) -> String {
    pairs(text, "`", "<code>", "</code>")
}

fn inline_links(text: &str) -> String {
    let mut out = String::new();
    let mut rest = text;
    while let Some(start) = rest.find('[') {
        out.push_str(&rest[..start]);
        let after = &rest[start + 1..];
        let Some(mid) = after.find("](") else {
            out.push('[');
            rest = after;
            continue;
        };
        let Some(end) = after[mid + 2..].find(')') else {
            out.push('[');
            rest = after;
            continue;
        };
        let label = &after[..mid];
        let href = &after[mid + 2..mid + 2 + end];
        if is_safe_link(href) {
            out.push_str(&format!(
                "<a href=\"{href}\" target=\"_blank\" rel=\"noopener\">{label}</a>"
            ));
        } else {
            out.push_str(label);
        }
        rest = &after[mid + 2 + end + 1..];
    }
    out.push_str(rest);
    out
}

fn is_safe_link(href: &str) -> bool {
    let lowered = href.to_ascii_lowercase();
    lowered.starts_with("http://")
        || lowered.starts_with("https://")
        || lowered.starts_with("file://")
        || href.starts_with('/')
        || href.starts_with('#')
}

/// Wrap every `delim ... delim` pair; unmatched or newline-spanning pairs stay
/// literal. `delim` itself is what Python's regexes match (e.g. `**`).
fn pairs(text: &str, delim: &str, open: &str, close: &str) -> String {
    let mut out = String::new();
    let mut rest = text;
    while let Some(start) = rest.find(delim) {
        out.push_str(&rest[..start]);
        let after = &rest[start + delim.len()..];
        match after.find(delim) {
            Some(end) if end > 0 && !after[..end].contains('\n') => {
                out.push_str(open);
                out.push_str(&after[..end]);
                out.push_str(close);
                rest = &after[end + delim.len()..];
            }
            _ => {
                out.push_str(delim);
                rest = after;
            }
        }
    }
    out.push_str(rest);
    out
}

fn escape(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            _ => out.push(ch),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paragraphs_headings_and_inline() {
        assert_eq!(markdown_to_html("Hello board"), "<p>Hello board</p>");
        assert_eq!(markdown_to_html("## Title"), "<h2>Title</h2>");
        assert_eq!(
            markdown_to_html("**bold** and `code`"),
            "<p><strong>bold</strong> and <code>code</code></p>"
        );
        assert_eq!(
            markdown_to_html("- one\n- two"),
            "<ul><li>one</li><li>two</li></ul>"
        );
    }

    #[test]
    fn escapes_html_and_rejects_unsafe_links() {
        assert_eq!(markdown_to_html("a < b & c"), "<p>a &lt; b &amp; c</p>");
        assert_eq!(markdown_to_html("[x](javascript:alert)"), "<p>x</p>");
        assert_eq!(
            markdown_to_html("[x](https://example.test)"),
            "<p><a href=\"https://example.test\" target=\"_blank\" rel=\"noopener\">x</a></p>"
        );
    }
}
