//! Shared theme tokens for standalone report/access/setup pages.
//!
//! Port of `page_theme.py`: the same ordered light/dark Material 3 token
//! tables and the same CSS emitters, byte-for-byte.

pub const BODY_FONT: &str = "\"Noto Sans\", \"Segoe UI\", system-ui, -apple-system, sans-serif";

pub const THEME_COLOR_LIGHT: &str = "#D8D1C3";
pub const THEME_COLOR_DARK: &str = "#241F1B";

pub const PRIMARY_BG: &str = "var(--md-primary)";
pub const PRIMARY_BORDER: &str = "var(--md-primary)";
pub const CONTROL_BG: &str = "var(--md-surface-container-high)";

/// Self-hosted Noto Sans faces, split by unicode range like `page_theme.py`.
pub const FONT_FACE_CSS: &str = r#"@font-face {
  font-family: "Noto Sans";
  font-style: normal;
  font-weight: 100 900;
  font-display: swap;
  src: url("/static/fonts/NotoSans-latin.woff2") format("woff2");
  unicode-range: U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC,
    U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215,
    U+FEFF, U+FFFD;
}
@font-face {
  font-family: "Noto Sans";
  font-style: normal;
  font-weight: 100 900;
  font-display: swap;
  src: url("/static/fonts/NotoSans-latin-ext.woff2") format("woff2");
  unicode-range: U+0100-02BA, U+02BD-02C5, U+02C7-02CC, U+02CE-02D7, U+02DD-02FF, U+0304,
    U+0308, U+0329, U+1D00-1DBF, U+1E00-1E9F, U+1EF2-1EFF, U+2020, U+20A0-20AB,
    U+20AD-20C4, U+2113, U+2C60-2C7F, U+A720-A7FF;
}"#;

const LIGHT_TOKENS: &[(&str, &str)] = &[
    ("bg", "var(--md-surface)"),
    ("card", "var(--md-surface-container-low)"),
    ("border", "var(--md-outline-variant)"),
    ("text", "var(--md-on-surface)"),
    ("muted", "var(--md-on-surface-variant)"),
    ("accent", "var(--md-primary)"),
    ("green", "#17662F"),
    ("yellow", "#7A4F00"),
    ("red", "#B3261E"),
    ("danger", "#B3261E"),
    ("input", "var(--md-surface-container-high)"),
    ("mono", "ui-monospace, SFMono-Regular, Menlo, monospace"),
    (
        "hover",
        "color-mix(in srgb, var(--md-primary) 8%, transparent)",
    ),
    ("md-primary", "#8A5A22"),
    ("md-on-primary", "#FFF7EC"),
    ("md-primary-container", "#F0DCBE"),
    ("md-on-primary-container", "#2E2214"),
    ("md-secondary", "#5F5646"),
    ("md-on-secondary", "#FFF7EC"),
    ("md-secondary-container", "#E8E1D5"),
    ("md-on-secondary-container", "#241F18"),
    ("md-tertiary", "#BF8440"),
    ("md-on-tertiary", "#241F19"),
    ("md-tertiary-container", "#F3D9B7"),
    ("md-on-tertiary-container", "#322D27"),
    ("md-error", "#B3261E"),
    ("md-on-error", "#FFFFFF"),
    ("md-error-container", "#F9DEDC"),
    ("md-on-error-container", "#410E0B"),
    ("md-surface", "#D8D1C3"),
    ("md-surface-dim", "#C7BFB0"),
    ("md-surface-container-lowest", "#EDE8DE"),
    ("md-surface-container-low", "#E3DDD1"),
    ("md-surface-container", "#D8D1C3"),
    ("md-surface-container-high", "#CEC6B7"),
    ("md-surface-container-highest", "#C3BBAC"),
    ("md-on-surface", "#241F18"),
    ("md-on-surface-variant", "#4E4638"),
    ("md-outline", "#746858"),
    ("md-outline-variant", "#ADA494"),
    ("md-inverse-surface", "#241F18"),
    ("md-inverse-on-surface", "#D8D1C3"),
    ("md-inverse-primary", "#BF8440"),
    ("md-scrim", "#000000"),
    ("md-shadow", "#000000"),
];

const DARK_TOKENS: &[(&str, &str)] = &[
    ("bg", "var(--md-surface)"),
    ("card", "var(--md-surface-container-low)"),
    ("border", "var(--md-outline-variant)"),
    ("text", "var(--md-on-surface)"),
    ("muted", "var(--md-on-surface-variant)"),
    ("accent", "var(--md-primary)"),
    ("green", "#3FB950"),
    ("yellow", "#D29922"),
    ("red", "#FF7B72"),
    ("danger", "#FFB4AB"),
    ("input", "var(--md-surface-container-high)"),
    ("mono", "ui-monospace, SFMono-Regular, Menlo, monospace"),
    (
        "hover",
        "color-mix(in srgb, var(--md-primary) 8%, transparent)",
    ),
    ("md-primary", "#BF8440"),
    ("md-on-primary", "#241F19"),
    ("md-primary-container", "#5A3D17"),
    ("md-on-primary-container", "#F3D9B7"),
    ("md-secondary", "#AAAAAE"),
    ("md-on-secondary", "#241F19"),
    ("md-secondary-container", "#4A4540"),
    ("md-on-secondary-container", "#E2E1EB"),
    ("md-tertiary", "#E2E1EB"),
    ("md-on-tertiary", "#322D27"),
    ("md-tertiary-container", "#4A4540"),
    ("md-on-tertiary-container", "#E2E1EB"),
    ("md-error", "#FFB4AB"),
    ("md-on-error", "#690005"),
    ("md-error-container", "#93000A"),
    ("md-on-error-container", "#FFDAD6"),
    ("md-surface", "#241F1B"),
    ("md-surface-dim", "#1C1814"),
    ("md-surface-container-lowest", "#17130F"),
    ("md-surface-container-low", "#322D27"),
    ("md-surface-container", "#3A342D"),
    ("md-surface-container-high", "#443D35"),
    ("md-surface-container-highest", "#4F473E"),
    ("md-on-surface", "#E2E1EB"),
    ("md-on-surface-variant", "#AAAAAE"),
    ("md-outline", "#7F7265"),
    ("md-outline-variant", "#4F473E"),
    ("md-inverse-surface", "#E2E1EB"),
    ("md-inverse-on-surface", "#322D27"),
    ("md-inverse-primary", "#8A5A22"),
    ("md-scrim", "#000000"),
    ("md-shadow", "#000000"),
];

fn scheme_tokens(scheme: &str) -> &'static [(&'static str, &'static str)] {
    match scheme {
        "dark" => DARK_TOKENS,
        _ => LIGHT_TOKENS,
    }
}

/// Render one scheme's tokens as `--name: value;` declarations joined by
/// newlines, each prefixed with `indent`.
pub fn theme_css(scheme: &str, indent: &str) -> String {
    scheme_tokens(scheme)
        .iter()
        .map(|(name, value)| format!("{indent}--{name}: {value};"))
        .collect::<Vec<_>>()
        .join("\n")
}

/// Render both schemes plus the no-JS `prefers-color-scheme` fallback.
pub fn theme_css_all(indent: &str) -> String {
    let inner = format!("{indent}{indent}");
    [
        ":root {".to_string(),
        format!("{indent}color-scheme: light;"),
        theme_css("light", indent),
        "}".to_string(),
        ":root[data-theme=\"dark\"] {".to_string(),
        format!("{indent}color-scheme: dark;"),
        theme_css("dark", indent),
        "}".to_string(),
        "@media (prefers-color-scheme: dark) {".to_string(),
        "  :root:not([data-theme]) {".to_string(),
        format!("{inner}color-scheme: dark;"),
        theme_css("dark", &inner),
        "  }".to_string(),
        "}".to_string(),
    ]
    .join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn emits_both_schemes_in_token_order() {
        let css = theme_css_all("  ");
        assert!(css.starts_with(":root {\n  color-scheme: light;\n  --bg: var(--md-surface);\n"));
        assert!(css.contains("\n  --md-primary: #8A5A22;\n"));
        assert!(css.contains(
            ":root[data-theme=\"dark\"] {\n  color-scheme: dark;\n  --bg: var(--md-surface);\n"
        ));
        assert!(css.contains("\n  --md-primary: #BF8440;\n"));
        assert!(css.contains("@media (prefers-color-scheme: dark) {\n  :root:not([data-theme]) {\n    color-scheme: dark;\n    --bg: var(--md-surface);\n"));
        assert_eq!(LIGHT_TOKENS.len(), 45);
        assert_eq!(DARK_TOKENS.len(), 45);
        assert!(FONT_FACE_CSS.contains("NotoSans-latin-ext.woff2"));
        assert_eq!(THEME_COLOR_LIGHT, "#D8D1C3");
    }
}
