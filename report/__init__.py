"""Report rendering, Q&A extraction, signed links, and persistence.

This package is the implementation behind the backwards-compatible
``report_ui`` module. ``report_ui`` remains a thin re-export shim so existing
imports and tests keep working unchanged.
"""

from __future__ import annotations

from report.markdown import (
    _BOLD_RE,
    _DROP_SVG_TAGS,
    _INLINE_CODE_RE,
    _INLINE_LINK_RE,
    _ITALIC_RE,
    _MAX_DIAGRAM_BYTES,
    _SAFE_LINK_RE,
    _SVG_LOCAL_ATTR_RE,
    _SVG_NS,
    _diagram_img_src,
    _ensure_svg_namespace,
    _fence_marker,
    _harden_svg_tree,
    _is_table_sep,
    _local_name,
    _render_inline,
    _split_table_row,
    ensure_balanced_fences,
    format_board_summary,
    format_planka_summary,
    format_qa_reply,
    markdown_to_html,
)
from report.page import render_report_page
from report.questions import (
    _MULTI_TAG_RE,
    _Q_ITEM_RE,
    _Q_LABEL_RE,
    _Q_MARKER_RE,
    _Q_OPT_RE,
    _QUESTIONS_HEAD_RE,
    _REC_TAG_RE,
    _add_option,
    _add_question,
    _is_questions_header,
    _marker_info,
    _parse_questions_block,
    extract_questions,
)
from report.store import (
    load_report,
    report_link,
    save_report,
    sign_report,
    verify_report_sig,
)

__all__ = [
    # questions
    "_QUESTIONS_HEAD_RE",
    "_Q_MARKER_RE",
    "_Q_LABEL_RE",
    "_Q_ITEM_RE",
    "_Q_OPT_RE",
    "_REC_TAG_RE",
    "_MULTI_TAG_RE",
    "_is_questions_header",
    "_marker_info",
    "_add_question",
    "_add_option",
    "_parse_questions_block",
    "extract_questions",
    # store
    "sign_report",
    "verify_report_sig",
    "report_link",
    "save_report",
    "load_report",
    # markdown
    "_SAFE_LINK_RE",
    "_INLINE_LINK_RE",
    "_INLINE_CODE_RE",
    "_BOLD_RE",
    "_ITALIC_RE",
    "_MAX_DIAGRAM_BYTES",
    "_SVG_LOCAL_ATTR_RE",
    "_SVG_NS",
    "_DROP_SVG_TAGS",
    "_fence_marker",
    "ensure_balanced_fences",
    "format_board_summary",
    "format_planka_summary",
    "_local_name",
    "_ensure_svg_namespace",
    "_harden_svg_tree",
    "_diagram_img_src",
    "_render_inline",
    "_is_table_sep",
    "_split_table_row",
    "markdown_to_html",
    "format_qa_reply",
    # page
    "render_report_page",
]
