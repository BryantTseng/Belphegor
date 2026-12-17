//! Self-contained preview pages and download headers for attachments.
//!
//! Mirrors `belphegor/web/attachment_preview.py` (and `_content_disposition`
//! from `belphegor/web/server.py`) byte for byte. No `crate::` imports, so it
//! compiles alone with `rustc --test`.

/// Sandbox CSP for inline-active content (HTML/SVG) attachments.
pub const SANDBOX_CSP: &str = "sandbox allow-scripts allow-popups";

/// Character cap for a text preview.
pub const MAX_PREVIEW_CHARS: usize = 200_000;

/// Inline stylesheet, identical to Python's `_page_css()`.
const PAGE_CSS: &str = include_str!("../../assets/attachment_preview.css");

// `page_theme.THEME_COLOR["light"]`; the page has no JS to swap schemes.
const THEME_COLOR_LIGHT: &str = "#D8D1C3";

const TEXT_PREVIEW_TYPES: &[&str] = &[
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-javascript",
    "application/x-yaml",
    "application/yaml",
    "text/csv",
    "text/tab-separated-values",
    "text/markdown",
];

include!("../../assets/nfkd_latin.rs");

/// True when *mime* should get a `<pre>`-based preview page.
pub fn is_text_preview_type(mime: &str) -> bool {
    let base = mime
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    if base.is_empty() || base == "text/plain" {
        return false;
    }
    TEXT_PREVIEW_TYPES.contains(&base.as_str()) || base.starts_with("text/")
}

/// Decode attachment bytes for display, returning `(text, truncated)`.
pub fn preview_text(data: &[u8]) -> (String, bool) {
    let text = String::from_utf8_lossy(data);
    match text.char_indices().nth(MAX_PREVIEW_CHARS) {
        Some((idx, _)) => (text[..idx].to_string(), true),
        None => (text.into_owned(), false),
    }
}

/// Format a byte count as a short human-readable string (e.g. `1.4 MB`).
pub fn human_size(size_bytes: i64) -> String {
    let value = size_bytes.max(0);
    if value < 1024 {
        return format!("{value} B");
    }
    let mut amount = value as f64 / 1024.0;
    for unit in ["KB", "MB", "GB", "TB"] {
        if amount < 1024.0 || unit == "TB" {
            return format!("{amount:.1} {unit}");
        }
        amount /= 1024.0;
    }
    format!("{value} B")
}

/// Python `html.escape(text, quote=True)`.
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

/// Header-safe `Content-Disposition` value (RFC 6266 / RFC 5987).
pub fn content_disposition(disposition: &str, filename: &str) -> String {
    let name = strip_controls(filename).trim().to_string();
    let mut ascii_name = nfkd_ascii(&name).trim().to_string();
    ascii_name = strip_controls(&ascii_name);
    if ascii_name.is_empty()
        || ascii_name == "."
        || ascii_name == ".."
        || ascii_name.starts_with('.')
    {
        // ASCII folding can erase the stem entirely ("—.png" folds to ".png").
        let last = name.rsplit('/').next().unwrap_or("");
        let mut ext = String::new();
        if let Some(idx) = last.rfind('.') {
            let raw_ext = strip_controls(&last[idx + 1..]);
            let folded_ext = nfkd_ascii(&raw_ext);
            if !folded_ext.is_empty() {
                ext = format!(".{folded_ext}");
            }
        }
        ascii_name = format!("attachment{ext}");
    }
    let escaped = ascii_name.replace('\\', "\\\\").replace('"', "\\\"");
    let encoded = percent_encode_utf8(if name.is_empty() { &ascii_name } else { &name });
    format!("{disposition}; filename=\"{escaped}\"; filename*=UTF-8''{encoded}")
}

/// Render the standalone preview page for one attachment.
pub fn render_preview_page(
    name: &str,
    mime: &str,
    size_bytes: i64,
    download_url: &str,
    text: Option<&str>,
    truncated: bool,
) -> String {
    let display_name = if name.is_empty() { "attachment" } else { name };
    let display_mime = if mime.is_empty() {
        "application/octet-stream"
    } else {
        mime
    };
    let href = download_url;

    let body_html = match text {
        None => String::from(
            "<p class=\"note\">No inline preview is available for this file type. \
             Download it to open it with a local application.</p>",
        ),
        Some(text) => {
            let note = if truncated {
                "<p class=\"note\">Preview truncated — download the file to see all of it.</p>"
            } else {
                ""
            };
            format!("{note}<pre>{}</pre>", html_escape(text))
        }
    };

    let title = html_escape(display_name);
    let mut page = format!(
        "<!doctype html>\n\
         <html lang=\"en\">\n\
         <head>\n\
         <meta charset=\"utf-8\">\n\
         <meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">\n\
         <title>{title}</title>\n\
         <link rel=\"icon\" href=\"/static/favicon.svg\" type=\"image/svg+xml\">\n\
         <link rel=\"icon\" href=\"/static/favicon.ico\" sizes=\"any\">\n\
         <link rel=\"apple-touch-icon\" href=\"/static/apple-touch-icon.png\">\n\
         <link rel=\"manifest\" href=\"/static/site.webmanifest\">\n\
         <meta name=\"theme-color\" content=\"{THEME_COLOR_LIGHT}\">\n\
         <style>\n"
    );
    page.push_str(PAGE_CSS);
    page.push_str(&format!(
        "\n</style>\n\
         </head>\n\
         <body>\n\
         <div class=\"wrap\">\n  <header>\n    <div>\n      \
         <h1>{title}</h1>\n      <div class=\"meta\">\n        \
         <span class=\"pill\">{}</span>\n        \
         <span class=\"pill\">{}</span>\n      </div>\n    </div>\n    \
         <a class=\"download\" href=\"{}\">Download</a>\n  </header>\n  {body_html}\n\
         </div>\n</body>\n</html>\n",
        html_escape(display_mime),
        html_escape(&human_size(size_bytes)),
        html_escape(href),
    ));
    page
}

fn strip_controls(text: &str) -> String {
    text.chars()
        .filter(|ch| !(ch.is_ascii_control() && (*ch as u32) < 0x20 || *ch == '\u{7f}'))
        .collect()
}

// shortcut: folds Latin-1 + Latin Extended-A only; compatibility chars outside
// this range are dropped, upgrade to unicode-normalization if exotic filenames
// need expansion.
fn nfkd_ascii(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        if ch.is_ascii() {
            out.push(ch);
        } else if let Ok(idx) = LATIN_FOLD.binary_search_by_key(&ch, |(cp, _)| *cp) {
            out.push_str(LATIN_FOLD[idx].1);
        }
    }
    out
}

/// Python `urllib.parse.quote(text, safe="")` over the UTF-8 bytes.
fn percent_encode_utf8(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for byte in text.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b'-' | b'~') {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn latin_fold_samples() {
        assert_eq!(nfkd_ascii("é"), "e");
        assert_eq!(nfkd_ascii("À"), "A");
        assert_eq!(nfkd_ascii("—"), "");
        assert_eq!(nfkd_ascii("×"), "");
        assert_eq!(nfkd_ascii("Ł"), "");
        assert_eq!(nfkd_ascii("½"), "12");
        assert_eq!(nfkd_ascii("a.b-c_d~ e"), "a.b-c_d~ e");
    }

    #[test]
    fn html_escape_is_exact() {
        assert_eq!(html_escape("<&>\"'"), "&lt;&amp;&gt;&quot;&#x27;");
        assert_eq!(html_escape("plain"), "plain");
    }

    #[test]
    fn human_sizes() {
        assert_eq!(human_size(0), "0 B");
        assert_eq!(human_size(1023), "1023 B");
        assert_eq!(human_size(2048), "2.0 KB");
        assert_eq!(human_size(5 * 1024 * 1024), "5.0 MB");
        assert_eq!(human_size(-5), "0 B");
        assert_eq!(human_size(1024_i64.pow(4) * 3 / 2), "1.5 TB");
    }

    #[test]
    fn disposition_ascii() {
        let got = content_disposition("attachment", "say \"hi\" \\ there.png");
        assert_eq!(
            got,
            "attachment; filename=\"say \\\"hi\\\" \\\\ there.png\"; \
             filename*=UTF-8''say%20%22hi%22%20%5C%20there.png"
        );
    }

    #[test]
    fn disposition_non_ascii() {
        let got = content_disposition("inline", "Option A — compact dark 1440×950.png");
        assert!(got.contains("filename*=UTF-8''"));
        assert!(got.contains("%E2%80%94"));
        assert!(got.contains("%C3%97"));
        assert!(got.contains("filename=\"Option A  compact dark 1440950.png\""));
    }

    #[test]
    fn disposition_extension_fallback() {
        let got = content_disposition("attachment", "—.png");
        assert_eq!(
            got,
            "attachment; filename=\"attachment.png\"; filename*=UTF-8''%E2%80%94.png"
        );
        let none = content_disposition("attachment", "——");
        assert_eq!(
            none,
            "attachment; filename=\"attachment\"; filename*=UTF-8''%E2%80%94%E2%80%94"
        );
    }

    #[test]
    fn text_preview_truncates() {
        let long = "a".repeat(MAX_PREVIEW_CHARS + 1);
        let (text, truncated) = preview_text(long.as_bytes());
        assert!(truncated);
        assert_eq!(text.chars().count(), MAX_PREVIEW_CHARS);

        let (short, truncated) = preview_text(b"hi");
        assert_eq!(short, "hi");
        assert!(!truncated);

        let (lossy, _) = preview_text(&[0x66, 0xff]);
        assert_eq!(lossy, "f\u{fffd}");
    }

    #[test]
    fn text_types() {
        assert!(!is_text_preview_type(""));
        assert!(!is_text_preview_type("text/plain"));
        assert!(!is_text_preview_type("image/png"));
        assert!(is_text_preview_type("application/json"));
        assert!(is_text_preview_type("Application/JSON; charset=utf-8"));
        assert!(is_text_preview_type("text/x-rust"));
        assert!(is_text_preview_type("text/csv; charset=utf-8"));
    }

    #[test]
    fn page_binary() {
        let page = render_preview_page(
            "a <b>.bin",
            "application/octet-stream",
            2048,
            "/api/kanban/attachment?id=1&download=1",
            None,
            false,
        );
        assert!(page.starts_with("<!doctype html>\n<html lang=\"en\">\n"));
        assert!(page.ends_with("</html>\n"));
        assert!(page.contains("<title>a &lt;b&gt;.bin</title>"));
        assert!(page.contains("<span class=\"pill\">2.0 KB</span>"));
        assert!(page.contains("href=\"/api/kanban/attachment?id=1&amp;download=1\""));
        assert!(page.contains("No inline preview is available for this file type."));
        assert!(!page.contains("<pre>"));
    }

    #[test]
    fn page_text() {
        let page = render_preview_page(
            "notes.txt",
            "text/plain",
            12,
            "/dl?x=1",
            Some("<hi> & \"bye\""),
            true,
        );
        assert!(page.contains("Preview truncated — download the file to see all of it.</p>"));
        assert!(page.contains("<pre>&lt;hi&gt; &amp; &quot;bye&quot;</pre>"));
    }
}
