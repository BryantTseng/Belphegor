//! `QUESTIONS:` block extraction helpers for agent replies, using hand-written
//! parsing without a regex crate.

use crate::agent_output::{FenceTracker, collapse_blank_lines, split_lines};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct QuestionOption {
    pub label: String,
    pub recommended: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Question {
    pub id: String,
    pub prompt: String,
    pub options: Vec<QuestionOption>,
    pub multi: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum MarkerKind {
    Bullet,
    Number,
    Alpha,
}

fn expand_tabs(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut col = 0usize;
    for ch in line.chars() {
        if ch == '\t' {
            let spaces = 4 - (col % 4);
            for _ in 0..spaces {
                out.push(' ');
            }
            col += spaces;
        } else {
            out.push(ch);
            col += 1;
        }
    }
    out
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

fn strip_outer_wrappers(s: &str) -> &str {
    let mut cur = s.trim();
    loop {
        let next = if cur.len() >= 4
            && ((cur.starts_with("**") && cur.ends_with("**"))
                || (cur.starts_with("__") && cur.ends_with("__")))
        {
            &cur[2..cur.len() - 2]
        } else if cur.len() >= 2
            && ((cur.starts_with('*') && cur.ends_with('*') && !cur.starts_with("**"))
                || (cur.starts_with('_') && cur.ends_with('_') && !cur.starts_with("__"))
                || (cur.starts_with('`') && cur.ends_with('`')))
        {
            &cur[1..cur.len() - 1]
        } else {
            break;
        };
        let trimmed = next.trim();
        if trimmed.is_empty() {
            break;
        }
        cur = trimmed;
    }
    cur
}

/// Return `(indent_width, byte_index_after_indent)`.
fn leading_indent(line: &str) -> (usize, usize) {
    let mut width = 0usize;
    let mut idx = 0usize;
    for (offset, ch) in line.char_indices() {
        match ch {
            ' ' => {
                width += 1;
                idx = offset + 1;
            }
            '\t' => {
                let spaces = 4 - (width % 4);
                width += spaces;
                idx = offset + 1;
            }
            _ => break,
        }
    }
    (width, idx)
}

fn starts_heading(stripped: &str) -> bool {
    let count = stripped.chars().take_while(|&ch| ch == '#').count().min(6);
    if count == 0 {
        return false;
    }
    stripped[count..]
        .chars()
        .next()
        .is_some_and(char::is_whitespace)
}

fn is_status_line(stripped: &str) -> bool {
    stripped.len() >= 7 && stripped.as_bytes()[..7].eq_ignore_ascii_case(b"STATUS:")
}

fn strip_wrapper_chars(s: &str) -> &str {
    s.trim_matches(|ch| matches!(ch, '*' | '_' | '`'))
}

/// Return True for `QUESTIONS:`, `QUESTION:`, `OPEN QUESTIONS:`, `QUESTIONS FOR YOU:`, and markdown variants.
pub fn is_questions_header(line: &str) -> bool {
    let mut s = expand_tabs(line).trim().to_string();
    while s.starts_with('>') {
        s = s[1..].trim_start().to_string();
    }
    let mut hash_count = 0usize;
    while hash_count < 6 && s.as_bytes().get(hash_count) == Some(&b'#') {
        hash_count += 1;
    }
    if hash_count > 0 {
        let mut i = hash_count;
        while i < s.len() {
            let ch = s[i..].chars().next().unwrap();
            if ch.is_whitespace() {
                i += ch.len_utf8();
            } else {
                break;
            }
        }
        s = s[i..].to_string();
    }
    for _ in 0..4 {
        let before = s.clone();
        s = s.trim().to_string();
        s = strip_wrapper_chars(&s).trim().to_string();
        if s.ends_with(':') {
            let len = s.len() - 1;
            s = s[..len].trim_end().to_string();
        }
        s = strip_wrapper_chars(&s).trim().to_string();
        if s == before {
            break;
        }
    }
    matches!(
        s.to_ascii_lowercase().as_str(),
        "question"
            | "questions"
            | "open question"
            | "open questions"
            | "question for you"
            | "questions for you"
            | "question for the user"
            | "questions for the user"
    )
}

fn marker_tail(tail: &str, stripped_leading_wrap: bool) -> Option<String> {
    let first = tail.chars().next()?;
    if !first.is_whitespace() || tail.chars().count() < 2 {
        return None;
    }
    let mut s = tail.trim();
    if stripped_leading_wrap {
        s = s.trim_end_matches(['*', '_', '`']).trim();
    }
    s = strip_outer_wrappers(s);
    if s.is_empty() {
        return None;
    }
    Some(s.to_string())
}

fn marker_info(line: &str) -> Option<(usize, MarkerKind, String)> {
    let (indent, idx) = leading_indent(line);
    let mut rest = &line[idx..];
    // Tolerate leading markdown wrappers like `**1. Question?**` when not a `* ` bullet.
    let mut stripped_leading_wrap = false;
    if !(rest.starts_with('*') && rest[1..].chars().next().is_some_and(char::is_whitespace)) {
        let unwrapped = rest.trim_start_matches(['*', '_', '`']);
        if unwrapped.len() < rest.len() {
            stripped_leading_wrap = true;
            rest = unwrapped;
        }
    }
    let first = rest.chars().next()?;
    let kind;
    let marker_end;
    if first == '-' || first == '*' {
        kind = MarkerKind::Bullet;
        marker_end = 1;
    } else if first.is_ascii_digit() {
        kind = MarkerKind::Number;
        let mut end = 1usize;
        for (off, ch) in rest[1..].char_indices() {
            if ch.is_ascii_digit() {
                end = 1 + off + ch.len_utf8();
            } else {
                break;
            }
        }
        let punct = rest[end..].chars().next()?;
        if punct != '.' && punct != ')' {
            return None;
        }
        marker_end = end + punct.len_utf8();
    } else if first.is_ascii_alphabetic() {
        kind = MarkerKind::Alpha;
        let punct = rest[1..].chars().next()?;
        if punct != '.' && punct != ')' {
            return None;
        }
        marker_end = 1 + punct.len_utf8();
    } else {
        return None;
    }
    let text = marker_tail(&rest[marker_end..], stripped_leading_wrap)?;
    Some((indent, kind, text))
}

fn parse_q_label(line: &str) -> Option<(usize, String)> {
    let (indent, idx) = leading_indent(line);
    let mut rest = &line[idx..];
    // Optional leading bullet `- ` or `* ` before `**Q1:**`
    if (rest.starts_with('-') || rest.starts_with('*'))
        && rest[1..].chars().next().is_some_and(char::is_whitespace)
    {
        rest = rest[1..].trim_start();
    }
    let unwrapped = rest.trim_start_matches(['*', '_', '`']);
    let stripped_leading_wrap = unwrapped.len() < rest.len();
    rest = unwrapped;
    let first = rest.chars().next()?;
    if !first.eq_ignore_ascii_case(&'q') {
        return None;
    }
    let following: String = rest
        .chars()
        .skip(1)
        .take(7)
        .map(|ch| ch.to_ascii_lowercase())
        .collect();
    let after_q = if following == "uestion" {
        8usize
    } else {
        1usize
    };
    let rest = &rest[after_q..];
    let mut i = skip_ws(rest, 0);
    let digits_start = i;
    while i < rest.len() {
        let ch = rest[i..].chars().next().unwrap();
        if ch.is_ascii_digit() {
            i += ch.len_utf8();
        } else {
            break;
        }
    }
    if i == digits_start {
        return None;
    }
    while i < rest.len()
        && rest[i..]
            .chars()
            .next()
            .is_some_and(|ch| ch.is_whitespace() || matches!(ch, '*' | '_' | '`'))
    {
        i += rest[i..].chars().next().unwrap().len_utf8();
    }
    let punct = rest[i..].chars().next()?;
    if punct != ':' && punct != '.' && punct != ')' {
        return None;
    }
    i += punct.len_utf8();
    while i < rest.len()
        && rest[i..]
            .chars()
            .next()
            .is_some_and(|ch| ch.is_whitespace() || matches!(ch, '*' | '_' | '`'))
    {
        i += rest[i..].chars().next().unwrap().len_utf8();
    }
    if i >= rest.len() {
        return None;
    }
    let mut text = rest[i..].trim();
    if stripped_leading_wrap {
        text = text.trim_end_matches(['*', '_', '`']).trim();
    }
    text = strip_outer_wrappers(text);
    if text.is_empty() {
        return None;
    }
    Some((indent, text.to_string()))
}

fn match_multi_tag_at(chars: &[char], start: usize) -> Option<usize> {
    let open = chars[start];
    if open != '[' && open != '(' {
        return None;
    }
    let mut j = start + 1;
    while j < chars.len() && chars[j].is_whitespace() {
        j += 1;
    }
    const MULTI: [char; 5] = ['m', 'u', 'l', 't', 'i'];
    if j + MULTI.len() > chars.len() {
        return None;
    }
    for (offset, expected) in MULTI.iter().enumerate() {
        if !chars[j + offset].eq_ignore_ascii_case(expected) {
            return None;
        }
    }
    j += MULTI.len();
    const SELECT: [char; 7] = ['-', 's', 'e', 'l', 'e', 'c', 't'];
    if j + SELECT.len() <= chars.len()
        && SELECT
            .iter()
            .enumerate()
            .all(|(offset, expected)| chars[j + offset].eq_ignore_ascii_case(expected))
    {
        j += SELECT.len();
    }
    while j < chars.len() && chars[j].is_whitespace() {
        j += 1;
    }
    if j < chars.len() && (chars[j] == ']' || chars[j] == ')') {
        Some(j + 1)
    } else {
        None
    }
}

fn multi_tag_spans(s: &str) -> Vec<(usize, usize)> {
    let chars: Vec<char> = s.chars().collect();
    let mut spans: Vec<(usize, usize)> = Vec::new();
    let mut i = 0usize;
    while i < chars.len() {
        if matches!(chars[i], '[' | '(')
            && let Some(mut end) = match_multi_tag_at(&chars, i)
        {
            let mut start = i;
            while start > 0 && chars[start - 1].is_whitespace() {
                start -= 1;
            }
            while end < chars.len() && chars[end].is_whitespace() {
                end += 1;
            }
            spans.push((start, end));
            i = end;
            continue;
        }
        i += 1;
    }
    spans
}

fn has_multi_tag(s: &str) -> bool {
    !multi_tag_spans(s).is_empty()
}

fn strip_multi_tags(s: &str) -> String {
    let spans = multi_tag_spans(s);
    if spans.is_empty() {
        return s.trim().to_string();
    }
    let chars: Vec<char> = s.chars().collect();
    let mut out = String::with_capacity(s.len());
    let mut last = 0usize;
    for (start, end) in spans {
        for &ch in &chars[last..start.min(chars.len())] {
            out.push(ch);
        }
        out.push(' ');
        last = end.min(chars.len());
    }
    for &ch in &chars[last..] {
        out.push(ch);
    }
    out.trim().to_string()
}

fn match_recommended_tag_at(chars: &[char], start: usize) -> Option<usize> {
    let open = chars[start];
    if open != '[' && open != '(' {
        return None;
    }
    let mut j = start + 1;
    while j < chars.len() && chars[j].is_whitespace() {
        j += 1;
    }
    const REC: [char; 11] = ['r', 'e', 'c', 'o', 'm', 'm', 'e', 'n', 'd', 'e', 'd'];
    if j + REC.len() > chars.len() {
        return None;
    }
    for (offset, expected) in REC.iter().enumerate() {
        if !chars[j + offset].eq_ignore_ascii_case(expected) {
            return None;
        }
    }
    j += REC.len();
    while j < chars.len() && chars[j].is_whitespace() {
        j += 1;
    }
    if j < chars.len() && (chars[j] == ']' || chars[j] == ')') {
        Some(j + 1)
    } else {
        None
    }
}

fn strip_recommended_tag(text: &str) -> (String, bool) {
    let raw = text.trim();
    let chars: Vec<char> = raw.chars().collect();
    let mut i = 0usize;
    while i < chars.len() {
        if matches!(chars[i], '[' | '(')
            && let Some(end) = match_recommended_tag_at(&chars, i)
        {
            let before: String = chars[..i].iter().collect();
            let after: String = chars[end..].iter().collect();
            let b = before.trim_end();
            let a = after.trim_start();
            let combined = if b.is_empty() {
                a.to_string()
            } else if a.is_empty() {
                b.to_string()
            } else {
                format!("{b} {a}")
            };
            let cleaned = strip_outer_wrappers(combined.trim()).to_string();
            return (cleaned, true);
        }
        i += 1;
    }
    (strip_outer_wrappers(raw).to_string(), false)
}

fn add_question(parsed: &mut Vec<Question>, text: &str) {
    let raw_q = text.trim();
    let multi = has_multi_tag(raw_q);
    let prompt = strip_multi_tags(raw_q);
    parsed.push(Question {
        id: format!("q{}", parsed.len() + 1),
        prompt,
        options: Vec::new(),
        multi,
    });
}

fn add_option(parsed: &mut [Question], text: &str) {
    let raw_opt = text.trim();
    let (label, recommended) = strip_recommended_tag(raw_opt);
    if let Some(question) = parsed.last_mut() {
        question.options.push(QuestionOption { label, recommended });
    }
}

const PROSE_QUESTION_LIMIT: usize = 500;

fn prose_question(lines: &[String], start: usize) -> (Option<Question>, usize) {
    let mut j = start;
    while j < lines.len() && lines[j].trim().is_empty() {
        j += 1;
    }
    if j >= lines.len() {
        return (None, j);
    }
    let mut para: Vec<&str> = Vec::new();
    while j < lines.len() {
        let raw = &lines[j];
        let stripped = raw.trim();
        if stripped.is_empty() {
            break;
        }
        if is_questions_header(raw) || starts_heading(stripped) {
            break;
        }
        if is_status_line(stripped) {
            break;
        }
        if parse_q_label(raw).is_some() || marker_info(raw).is_some() {
            return (None, start);
        }
        para.push(stripped);
        j += 1;
    }
    let joined = para.join(" ");
    let text = joined.split_whitespace().collect::<Vec<_>>().join(" ");
    if text.is_empty() {
        return (None, j);
    }
    let mut k = j;
    while k < lines.len() && lines[k].trim().is_empty() {
        k += 1;
    }
    if k < lines.len() && (parse_q_label(&lines[k]).is_some() || marker_info(&lines[k]).is_some()) {
        return (None, start);
    }
    let mut prompt = text;
    if prompt.chars().count() > PROSE_QUESTION_LIMIT {
        let head: String = prompt.chars().take(PROSE_QUESTION_LIMIT - 1).collect();
        prompt = format!("{}…", head.trim_end());
    }
    (
        Some(Question {
            id: "q1".to_string(),
            prompt,
            options: Vec::new(),
            multi: false,
        }),
        j,
    )
}

fn parse_questions_block(lines: &[String], start: usize) -> (Vec<Question>, usize) {
    let (prose, prose_end) = prose_question(lines, start);
    if prose.is_some() {
        return (prose.into_iter().collect(), prose_end);
    }

    let mut parsed: Vec<Question> = Vec::new();
    let mut q_indent = 0usize;
    let mut opt_indent = 0usize;
    let mut bullet_questions = false;
    let mut last_was_blank = true;
    let mut last_kind = "";
    let mut j = start;

    // Skip an intro paragraph before the marker list.
    while j < lines.len() {
        let line = &lines[j];
        if line.trim().is_empty() {
            j += 1;
            continue;
        }
        let stripped = line.trim();
        if is_questions_header(line) || starts_heading(stripped) || FenceTracker::new().step(line) {
            return (Vec::new(), j);
        }
        if is_status_line(stripped) {
            return (Vec::new(), j);
        }
        if parse_q_label(line).is_some() || marker_info(line).is_some() {
            break;
        }
        j += 1;
    }

    while j < lines.len() {
        let line = &lines[j];
        if line.trim().is_empty() {
            last_was_blank = true;
            j += 1;
            continue;
        }
        let stripped = line.trim();
        if is_questions_header(line) || starts_heading(stripped) || FenceTracker::new().step(line) {
            break;
        }
        if is_status_line(stripped) {
            break;
        }

        if let Some((indent, text)) = parse_q_label(line) {
            add_question(&mut parsed, &text);
            q_indent = indent;
            last_kind = "question";
            last_was_blank = false;
            j += 1;
            continue;
        }

        if let Some((indent, kind, content)) = marker_info(line) {
            let is_question;
            if parsed.is_empty() {
                if kind == MarkerKind::Alpha {
                    break;
                }
                is_question = true;
                if kind == MarkerKind::Bullet {
                    bullet_questions = true;
                }
            } else if kind == MarkerKind::Alpha {
                is_question = false;
            } else if kind == MarkerKind::Number || bullet_questions {
                is_question = indent <= q_indent;
            } else {
                is_question = false;
            }

            if is_question {
                add_question(&mut parsed, &content);
                q_indent = indent;
                last_kind = "question";
            } else {
                add_option(&mut parsed, &content);
                opt_indent = indent;
                last_kind = "option";
            }
            last_was_blank = false;
            j += 1;
            continue;
        }

        // Wrapped prompt continuation directly after the prompt, before options.
        if !parsed.is_empty()
            && last_kind == "question"
            && parsed.last().is_some_and(|q| q.options.is_empty())
            && !last_was_blank
            && leading_indent(line).0 > q_indent
        {
            if let Some(question) = parsed.last_mut() {
                question.prompt = format!("{} {}", question.prompt, stripped)
                    .trim()
                    .to_string();
                question.multi = question.multi || has_multi_tag(&question.prompt);
                question.prompt = strip_multi_tags(&question.prompt);
            }
            j += 1;
            continue;
        }

        // Wrapped option continuation directly after an option line.
        if !parsed.is_empty()
            && last_kind == "option"
            && !last_was_blank
            && leading_indent(line).0 > opt_indent
        {
            if let Some(opt) = parsed.last_mut().and_then(|q| q.options.last_mut()) {
                let joined = format!("{} {}", opt.label, stripped);
                let (label, rec) = strip_recommended_tag(&joined);
                opt.label = label;
                opt.recommended = opt.recommended || rec;
            }
            j += 1;
            continue;
        }
        break;
    }
    (parsed, j)
}

/// Extract `QUESTIONS:` blocks from an agent reply outside fenced code blocks,
/// returning `(cleaned, questions)`.
pub fn extract_questions(text: &str) -> (String, Vec<Question>) {
    let raw_lines: Vec<String> = split_lines(text).into_iter().map(str::to_string).collect();
    let lines: Vec<String> = raw_lines.iter().map(|line| expand_tabs(line)).collect();
    let mut kept: Vec<String> = Vec::new();
    let mut questions: Vec<Question> = Vec::new();
    let mut fence = FenceTracker::new();
    let mut i = 0usize;
    while i < lines.len() {
        if fence.step(&lines[i]) || fence.in_fence() {
            kept.push(raw_lines[i].clone());
            i += 1;
            continue;
        }
        if is_questions_header(&lines[i]) {
            let (parsed, j) = parse_questions_block(&lines, i + 1);
            if !parsed.is_empty() {
                questions.extend(parsed);
                i = j;
                continue;
            }
        }
        kept.push(raw_lines[i].clone());
        i += 1;
    }
    for (idx, q) in questions.iter_mut().enumerate() {
        q.id = format!("q{}", idx + 1);
    }
    let cleaned = collapse_blank_lines(&kept.join("\n"));
    (cleaned, questions)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_options_recommended_multi_and_freetext() {
        let src = "## TL;DR\nProposed plan.\n\nQUESTIONS:\n1. Remove dead handlers?\n   - Remove both files [recommended]\n   - Keep and wire them\n2. Extra checks to run? [multi]\n   - clippy\n   - fmt\n3. Any deployment notes?\n\nTrailing text.";
        let (cleaned, qs) = extract_questions(src);
        assert!(!cleaned.contains("QUESTIONS:"));
        assert!(cleaned.contains("## TL;DR"));
        assert!(cleaned.contains("Trailing text."));
        assert_eq!(qs.len(), 3);
        assert_eq!(qs[0].id, "q1");
        assert!(!qs[0].multi);
        assert_eq!(
            qs[0].options,
            vec![
                QuestionOption {
                    label: "Remove both files".to_string(),
                    recommended: true
                },
                QuestionOption {
                    label: "Keep and wire them".to_string(),
                    recommended: false
                }
            ]
        );
        assert!(qs[1].multi);
        assert_eq!(qs[1].options.len(), 2);
        assert!(qs[2].options.is_empty());
    }

    #[test]
    fn keeps_multi_on_wrapped_prompt() {
        let src = "QUESTIONS:\n1. Which checks should run? [multi]\n   and should they block?\n   - clippy\n   - fmt\n";
        let (_, qs) = extract_questions(src);
        assert_eq!(qs.len(), 1);
        assert!(qs[0].multi);
        assert_eq!(
            qs[0].prompt,
            "Which checks should run? and should they block?"
        );
        assert_eq!(
            qs[0]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["clippy", "fmt"]
        );
    }

    #[test]
    fn tolerates_header_variants() {
        for src in [
            "QUESTION:\n1. Question?\n   - Alpha\n   - Beta\n",
            "## QUESTIONS:\n1. Question?\n   - Alpha\n   - Beta\n",
            "**QUESTIONS:**\n1. Question?\n   - Alpha\n   - Beta\n",
            "QUESTIONS\n1. Question?\n   - Alpha\n   - Beta\n",
        ] {
            let (cleaned, qs) = extract_questions(src);
            assert_eq!(qs.len(), 1, "src={src}");
            assert_eq!(qs[0].prompt, "Question?", "src={src}");
            assert_eq!(
                qs[0]
                    .options
                    .iter()
                    .map(|o| o.label.as_str())
                    .collect::<Vec<_>>(),
                vec!["Alpha", "Beta"],
                "src={src}"
            );
            assert!(!cleaned.contains("Alpha"), "src={src}");
        }
    }

    #[test]
    fn tolerates_option_marker_and_indent_variants() {
        let src = "QUESTIONS:\n1. Numbered?\n   1. Option one\n   2) Option two\n2. One-space and tab?\n - One space\n\t- Tab indented\n";
        let (_, qs) = extract_questions(src);
        assert_eq!(qs.len(), 2);
        assert_eq!(
            qs[0]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Option one", "Option two"]
        );
        assert_eq!(
            qs[1]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["One space", "Tab indented"]
        );
    }

    #[test]
    fn parses_lettered_options() {
        let src = "QUESTIONS:\n1. Pick?\n   A) Alpha\n   b. Beta\n";
        let (_, qs) = extract_questions(src);
        assert_eq!(qs.len(), 1);
        assert_eq!(
            qs[0]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Alpha", "Beta"]
        );
    }

    #[test]
    fn unindented_bullets_after_numbered_question_are_options() {
        let src = "QUESTIONS:\n1. First?\n- Alpha [recommended]\n- Beta\n2. Second?\n* Gamma\n";
        let (_, qs) = extract_questions(src);
        assert_eq!(
            qs.iter().map(|q| q.prompt.as_str()).collect::<Vec<_>>(),
            vec!["First?", "Second?"]
        );
        assert_eq!(
            qs[0]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Alpha", "Beta"]
        );
        assert!(qs[0].options[0].recommended);
        assert_eq!(
            qs[1]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Gamma"]
        );
    }

    #[test]
    fn preserves_bullet_questions() {
        let src =
            "QUESTIONS:\n- First question?\n  - Alpha\n  - Beta\n- Second question?\n  - Gamma\n";
        let (_, qs) = extract_questions(src);
        assert_eq!(
            qs.iter().map(|q| q.prompt.as_str()).collect::<Vec<_>>(),
            vec!["First question?", "Second question?"]
        );
        assert_eq!(
            qs[0]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Alpha", "Beta"]
        );
        assert_eq!(
            qs[1]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Gamma"]
        );
    }

    #[test]
    fn does_not_swallow_status_or_prose() {
        let src =
            "QUESTIONS:\n1. Keep going?\n   - Yes\n\nSome trailing prose.\nSTATUS: NEEDS_INPUT\n";
        let (cleaned, qs) = extract_questions(src);
        assert_eq!(qs.len(), 1);
        assert!(cleaned.contains("Some trailing prose."));
        assert!(cleaned.contains("STATUS: NEEDS_INPUT"));
    }

    #[test]
    fn prose_after_header_becomes_free_text_question() {
        let src = "## TL;DR\nPlease choose.\n\nQUESTIONS:\nWhich deployment should we target for the rollout?\n\nSTATUS: NEEDS_INPUT\n";
        let (cleaned, qs) = extract_questions(src);
        assert_eq!(qs.len(), 1);
        assert_eq!(
            qs[0].prompt,
            "Which deployment should we target for the rollout?"
        );
        assert!(qs[0].options.is_empty());
        assert!(!cleaned.contains("Which deployment"));
        assert!(cleaned.contains("STATUS: NEEDS_INPUT"));
    }

    #[test]
    fn prose_skips_leading_blanks_and_truncates() {
        let src = "QUESTIONS:\n\n\n   \nPick a database.\n\nSTATUS: NEEDS_INPUT\n";
        let (_, qs) = extract_questions(src);
        assert_eq!(qs.len(), 1);
        assert_eq!(qs[0].prompt, "Pick a database.");

        let long_prose = vec!["word"; 200].join(" ");
        let src = format!("QUESTIONS:\n{long_prose}\n\nSTATUS: NEEDS_INPUT\n");
        let (_, qs) = extract_questions(&src);
        assert_eq!(qs.len(), 1);
        assert!(qs[0].prompt.chars().count() <= 500);
        assert!(qs[0].prompt.ends_with('…'));
    }

    #[test]
    fn intro_paragraph_before_marker_list_is_not_prose() {
        let src = "QUESTIONS:\nHere is some context without a question mark.\n\n1. Which database?\n   - Postgres\n   - SQLite\n\nSTATUS: NEEDS_INPUT\n";
        let (cleaned, qs) = extract_questions(src);
        assert_eq!(qs.len(), 1);
        assert_eq!(qs[0].prompt, "Which database?");
        assert_eq!(
            qs[0]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Postgres", "SQLite"]
        );
        assert!(!cleaned.contains("Here is some context"));
        assert!(cleaned.contains("STATUS: NEEDS_INPUT"));
    }

    #[test]
    fn prose_stops_at_heading_and_next_header() {
        let src = "QUESTIONS:\nWhich mode?\n## Notes\nSome notes here.\n";
        let (cleaned, qs) = extract_questions(src);
        assert_eq!(qs.len(), 1);
        assert_eq!(qs[0].prompt, "Which mode?");
        assert!(cleaned.contains("## Notes"));
        assert!(cleaned.contains("Some notes here."));

        let src = "QUESTIONS:\nFirst free-form?\nQUESTIONS:\n1. Second numbered?\n   - Yes\n";
        let (cleaned, qs) = extract_questions(src);
        assert_eq!(qs.len(), 2);
        assert_eq!(qs[0].prompt, "First free-form?");
        assert_eq!(qs[1].prompt, "Second numbered?");
        assert_eq!(
            qs[1]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Yes"]
        );
        assert!(!cleaned.contains("First free-form?"));
    }

    #[test]
    fn empty_block_stays_empty() {
        let src = "QUESTIONS:\n\nSTATUS: NEEDS_INPUT\n";
        let (cleaned, qs) = extract_questions(src);
        assert!(qs.is_empty());
        assert!(cleaned.contains("QUESTIONS:"));
    }

    #[test]
    fn numbered_and_bulleted_parsing_is_unchanged() {
        let src = "QUESTIONS:\n1. Remove dead handlers?\n   - Remove both files [recommended]\n   - Keep and wire them\n\nQUESTIONS:\n- Second question?\n  - Alpha\n  - Beta\n";
        let (_, qs) = extract_questions(src);
        assert_eq!(
            qs.iter().map(|q| q.prompt.as_str()).collect::<Vec<_>>(),
            vec!["Remove dead handlers?", "Second question?"]
        );
        assert_eq!(
            qs[0]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Remove both files", "Keep and wire them"]
        );
        assert!(qs[0].options[0].recommended);
        assert_eq!(
            qs[1]
                .options
                .iter()
                .map(|o| o.label.as_str())
                .collect::<Vec<_>>(),
            vec!["Alpha", "Beta"]
        );
    }

    #[test]
    fn skips_fenced_questions_and_assigns_cumulative_ids() {
        let src = "```markdown\nQUESTIONS:\n1. Example inside fence?\n   - A\n```\n\n~~~text\nQUESTIONS:\n1. Tilde fence?\n~~~\n\nQUESTIONS:\n1. First real?\n   - Yes\n\nQUESTIONS:\n1. Second real?\n   - No\n";
        let (cleaned, qs) = extract_questions(src);
        assert!(cleaned.contains("Example inside fence?"));
        assert!(cleaned.contains("Tilde fence?"));
        assert_eq!(qs.len(), 2);
        assert_eq!(qs[0].id, "q1");
        assert_eq!(qs[0].prompt, "First real?");
        assert_eq!(qs[1].id, "q2");
        assert_eq!(qs[1].prompt, "Second real?");
    }

    #[test]
    fn intro_with_question_mark_before_list_parses_list() {
        let src = "QUESTIONS:\nCan you clarify the following before I proceed?\n\n1. Which database?\n   - Postgres\n   - SQLite\n2. Enable TLS?\n";
        let (cleaned, qs) = extract_questions(src);
        assert_eq!(qs.len(), 2);
        assert_eq!(qs[0].prompt, "Which database?");
        assert_eq!(qs[0].options.len(), 2);
        assert_eq!(qs[1].prompt, "Enable TLS?");
        assert!(!cleaned.contains("Can you clarify"));
    }

    #[test]
    fn widened_headers_and_no_prose_false_positives() {
        for hdr in [
            "OPEN QUESTIONS:",
            "## Open Questions",
            "> **Questions for you:**",
            "*QUESTIONS FOR YOU*",
        ] {
            assert!(is_questions_header(hdr), "should match: {hdr}");
        }
        for prose in [
            "I have a few questions for you about the API.",
            "Open questions remain about caching.",
            "Questions? Let me know.",
        ] {
            assert!(!is_questions_header(prose), "should NOT match: {prose}");
        }
    }

    #[test]
    fn markdown_wrappers_recommended_notes_and_wrapped_options() {
        let src = "OPEN QUESTIONS:\n**1. Which engine?**\n   - **Postgres** [recommended] — best for ACID\n     and JSONB queries\n   - `SQLite` (recommended) for local dev\n**Q2:** **Enable metrics?**\n   - Yes\n   - No\n";
        let (_, qs) = extract_questions(src);
        assert_eq!(qs.len(), 2);
        assert_eq!(qs[0].id, "q1");
        assert_eq!(qs[0].prompt, "Which engine?");
        assert_eq!(qs[0].options.len(), 2);
        assert_eq!(
            qs[0].options[0].label,
            "**Postgres** — best for ACID and JSONB queries"
        );
        assert!(qs[0].options[0].recommended);
        assert_eq!(qs[0].options[1].label, "`SQLite` for local dev");
        assert!(qs[0].options[1].recommended);
        assert_eq!(qs[1].id, "q2");
        assert_eq!(qs[1].prompt, "Enable metrics?");
    }
}
