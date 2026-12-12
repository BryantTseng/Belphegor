"""Guard the approved native /kanban stage-tone theme.

Every pipeline column gets a stable hue from ``stageTone.ts``: the components
publish ``data-stage`` and ``board-theme.css`` resolves it to one restrained
token pair. These are source-only assertions (the committed Vite bundle is
rebuilt by the integrator, so a bundle check would fail until then), matching
the regression-guard style of ``test_frontend_status_colors.py``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow both ``python3 -m unittest tests.test_frontend_board_theme`` and
# ``python3 -m unittest discover -s tests`` to resolve the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_test_helpers import ROOT  # noqa: E402  (sys.path bootstrap)

STAGE_TONE = ROOT / "frontend" / "src" / "stageTone.ts"
BOARD_THEME = ROOT / "frontend" / "src" / "styles" / "board-theme.css"
BOARD_CSS = ROOT / "frontend" / "src" / "styles" / "board.css"
MATERIAL3 = ROOT / "frontend" / "src" / "styles" / "material3.css"
BOARD_COLUMN = ROOT / "frontend" / "src" / "components" / "BoardColumn.tsx"
LIST_VIEW = ROOT / "frontend" / "src" / "components" / "ListView.tsx"
CONSOLE_CSS = ROOT / "console" / "static" / "console.css"

_TOKEN_RE = re.compile(r"--(?P<name>[\w-]+)\s*:\s*(?P<value>[^;]+);")
_CONSOLE_LIGHT_RE = re.compile(r"(?m)^:root\s*\{(?P<body>[^}]*)\}", re.DOTALL)
_CONSOLE_DARK_RE = re.compile(
    r'(?m)^:root\[data-theme="dark"\]\s*\{(?P<body>[^}]*)\}', re.DOTALL
)


def _console_tokens(scheme: str) -> dict[str, str]:
    css = CONSOLE_CSS.read_text(encoding="utf-8")
    match = (_CONSOLE_LIGHT_RE if scheme == "light" else _CONSOLE_DARK_RE).search(css)
    if match is None:
        raise AssertionError(f"console.css has no {scheme} token block")
    return {
        item.group("name"): item.group("value").strip()
        for item in _TOKEN_RE.finditer(match.group("body"))
    }


def _rgb(hex_color: str) -> tuple[int, int, int]:
    value = hex_color.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


def _resolve_color(tokens: dict[str, str], name: str) -> str:
    """Follow one level (or more) of ``var(--alias)`` indirection."""
    value = tokens[name].strip()
    match = re.fullmatch(r"var\(--([\w-]+)\)", value)
    if match is not None:
        return _resolve_color(tokens, match.group(1))
    return value


def _blend(
    foreground: tuple[int, int, int],
    alpha: float,
    background: tuple[int, int, int],
) -> tuple[float, float, float]:
    return tuple(alpha * fg + (1 - alpha) * bg for fg, bg in zip(foreground, background))


def _luminance(rgb: tuple[float, float, float]) -> float:
    def linearize(channel: float) -> float:
        channel /= 255.0
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (linearize(channel) for channel in rgb)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    light, dark = _luminance(a), _luminance(b)
    hi, lo = max(light, dark), min(light, dark)
    return (hi + 0.05) / (lo + 0.05)

STAGES = (
    "backlog",
    "todo",
    "queue",
    "planning",
    "needs",
    "doing",
    "done",
)

# Retired pipeline columns. Audits are requested from the card drawer now, and
# audit results land in Need Action, so these names must resolve to the neutral
# backlog stage instead of their own identity.
RETIRED_STAGES = ("auditing", "flagged")

# Column-name aliases that used to map to the retired stages.
RETIRED_ALIASES = ("auditing", "audit", "flagged", "flag", "blocked")

# Style rules owned by board.css and the status-tone tests; the theme layer must
# not add a competing rule body (active cards are counted exactly, for example).
FORBIDDEN_SELECTORS = (
    ".kb-card-active",
    ".kb-dot-live",
    ".kb-dot-ok",
    ".kb-dot-idle",
    ".kb-spinner",
    ".kb-live-pill",
    ".kb-card-flag",
    ".kb-ok",
    ".kb-prop-status-live",
    ".kb-prop-status-ok",
    ".kb-prop-status-idle",
    ".kb-prop-status-warn",
    ".kb-list-row-active",
    ".kb-graph-node-live .kb-graph-node-rect",
    ".kb-column-done .kb-column-head h2",
    ".kb-board-dot-needs",
    ".kb-board-count-needs",
)

_ALIAS_RE = re.compile(
    r'(?:"(?P<quoted>[^"]+)"|(?P<bare>[a-z][a-z -]*))\s*:\s*"(?P<stage>[a-z]+)"'
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


_RULE_RE = re.compile(r"(?P<selector>[^{}]+)\{(?P<body>[^{}]*)\}")


def _canonical(text: str) -> str:
    """Collapse whitespace and drop it around the property colon."""
    collapsed = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"\s*:\s*", ":", collapsed)


def _rule_body(css: str, selector: str) -> str:
    """Return the canonical body of ``selector`` (empty when the rule is gone).

    At-rule preludes (``@media (...) {``) are skipped naturally because their
    block opens with a nested rule instead of a declaration.
    """
    wanted = _canonical(selector)
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for match in _RULE_RE.finditer(css):
        if _canonical(match.group("selector")) == wanted:
            return _canonical(match.group("body"))
    return ""


def _alias_map(source: str) -> dict[str, str]:
    block = re.search(r"STAGE_BY_NAME[^=]*=\s*\{(?P<body>.*?)\n\};", source, re.S)
    if not block:
        raise AssertionError("could not locate the STAGE_BY_NAME alias map")
    aliases: dict[str, str] = {}
    for match in _ALIAS_RE.finditer(block.group("body")):
        key = match.group("quoted") or match.group("bare")
        aliases[key.strip()] = match.group("stage")
    return aliases


class TestStageToneModel(unittest.TestCase):
    def test_declares_every_stage_key(self) -> None:
        source = _read(STAGE_TONE)
        union = re.search(r"export type StageKey\s*=(?P<body>.*?);", source, re.S)
        self.assertIsNotNone(union, "stageTone.ts lost the StageKey union")
        assert union is not None
        for stage in STAGES:
            self.assertIn(
                f'"{stage}"',
                union.group("body"),
                f"StageKey is missing the {stage!r} member",
            )

    def test_alias_map_covers_all_stages(self) -> None:
        aliases = _alias_map(_read(STAGE_TONE))
        self.assertEqual(
            set(STAGES),
            set(aliases.values()),
            f"STAGE_BY_NAME values should be exactly {STAGES}",
        )
        expected = {
            "backlog": "backlog",
            "to-do": "todo",
            "todo": "todo",
            "to do": "todo",
            "queue": "queue",
            "planning": "planning",
            "need action": "needs",
            "needs action": "needs",
            "needs": "needs",
            "doing": "doing",
            "in progress": "doing",
            "done": "done",
            "closed": "done",
            "complete": "done",
            "completed": "done",
        }
        for alias, stage in expected.items():
            self.assertEqual(
                stage,
                aliases.get(alias),
                f"alias {alias!r} should map to {stage!r}",
            )

    def test_retired_auditing_and_flagged_stages_are_gone(self) -> None:
        source = _read(STAGE_TONE)
        union = re.search(r"export type StageKey\s*=(?P<body>.*?);", source, re.S)
        self.assertIsNotNone(union, "stageTone.ts lost the StageKey union")
        assert union is not None
        for stage in RETIRED_STAGES:
            self.assertNotIn(
                f'"{stage}"',
                union.group("body"),
                f"StageKey must not keep the retired {stage!r} member",
            )
            self.assertNotIn(
                f"--kb-stage-{stage}:",
                _read(BOARD_THEME),
                f"board-theme.css must not keep --kb-stage-{stage}",
            )
        aliases = _alias_map(source)
        for alias in RETIRED_ALIASES:
            self.assertNotIn(
                alias,
                aliases,
                f"retired column alias {alias!r} must fall back to backlog",
            )

    def test_closed_type_resolves_to_done(self) -> None:
        source = _read(STAGE_TONE)
        self.assertRegex(
            source,
            r'if\s*\(\s*type\s*===\s*"closed"\s*\)\s*return\s+"done"',
            'stageTone.ts lost the `type === "closed"` -> done rule',
        )

    def test_stage_key_is_case_and_whitespace_insensitive(self) -> None:
        source = _read(STAGE_TONE)
        normalize = re.search(
            r"export function normalizeStageName\(name: string\): string \{(?P<body>.*?)\n\}",
            source,
            re.S,
        )
        self.assertIsNotNone(normalize, "stageTone.ts lost normalizeStageName")
        assert normalize is not None
        body = normalize.group("body")
        self.assertIn(".trim()", body, "stage normalization must trim the name")
        self.assertIn(".toLowerCase()", body, "stage normalization must lowercase the name")
        self.assertIn(
            "export function stageKey(name: string, type?: string | null): StageKey",
            source,
            "stageKey signature changed (name + optional column type required)",
        )
        self.assertIn(
            "?? \"backlog\"",
            source,
            "unknown column names should fall back to the neutral backlog stage",
        )


class TestStageMarkup(unittest.TestCase):
    def test_board_column_publishes_stage_and_keeps_done_checks(self) -> None:
        source = _read(BOARD_COLUMN)
        self.assertIn("stageKey", source, f"{BOARD_COLUMN.name} does not import the stage model")
        self.assertIn("data-stage={stage}", source, f"{BOARD_COLUMN.name} lost data-stage")
        self.assertIn("stageKey(column.name, column.type)", source, "BoardColumn must pass name+type")
        # Pinned by test_frontend_status_colors.py; keep the done detection intact.
        self.assertIn("kb-column-done", source, f"{BOARD_COLUMN.name} no longer marks done columns")
        # Done detection moved into cardCollapse.isDoneColumn (it delegates to
        # stageKey, which still owns the `type === "closed"` -> done rule).
        self.assertIn(
            "isDoneColumn(column)",
            source,
            f"{BOARD_COLUMN.name} no longer derives the Done stage from the column",
        )

    def test_list_view_publishes_stage(self) -> None:
        source = _read(LIST_VIEW)
        self.assertIn("stageKey", source, f"{LIST_VIEW.name} does not import the stage model")
        self.assertIn("stageKey(column.name, column.type)", source, "ListView must pass name+type")
        self.assertIn("data-stage={stage}", source, f"{LIST_VIEW.name} lost data-stage")
        self.assertIn("kb-list-group", source, f"{LIST_VIEW.name} lost its group container")


class TestBoardThemeStylesheet(unittest.TestCase):
    def test_defines_every_stage_token_and_soft_tint(self) -> None:
        css = _read(BOARD_THEME)
        for stage in STAGES:
            self.assertIn(f"--kb-stage-{stage}:", css, f"board-theme.css lost --kb-stage-{stage}")
            self.assertIn(
                f"--kb-stage-{stage}-soft:",
                css,
                f"board-theme.css lost the --kb-stage-{stage}-soft tint",
            )
            self.assertIn(
                f'[data-stage="{stage}"]',
                css,
                f"board-theme.css does not resolve [data-stage=\"{stage}\"]",
            )
        self.assertIn("--kb-stage-done: var(--kb-done);", css, "done must stay on the green complete token")

    def test_tints_stay_restrained(self) -> None:
        css = _read(BOARD_THEME)
        soft_tints = re.findall(
            r"--kb-stage-[a-z]+-soft:\s*rgba\([^)]*?,\s*0\.(\d+)\);", css
        )
        # One rgba tint per stage for each of the three scheme blocks (light,
        # explicit dark, OS-dark fallback); --kb-stage-done-soft uses color-mix.
        self.assertEqual(
            len(STAGES) * 3 - 3,
            len(soft_tints),
            "expected one rgba -soft token per stage per scheme block",
        )
        for alpha in soft_tints:
            value = round(float(f"0.{alpha}") * 100)
            self.assertGreaterEqual(value, 6, "stage tints must be at least 6% alpha")
            self.assertLessEqual(value, 10, "stage tints must be at most 10% alpha")
        self.assertEqual(
            css.count("--kb-stage-done-soft: color-mix(in srgb, var(--green)"),
            3,
            "done keeps the green complete tint in every scheme",
        )

    def test_declares_light_dark_and_media_stage_palettes(self) -> None:
        css = _read(BOARD_THEME)
        light = _rule_body(css, ".kb-board")
        explicit_dark = _rule_body(css, ':root[data-theme="dark"] .kb-board')
        media_dark = _rule_body(css, ":root:not([data-theme]) .kb-board")
        for stage in STAGES:
            token = f"--kb-stage-{stage}:"
            with self.subTest(stage=stage):
                self.assertEqual(
                    css.count(token), 3, f"expected {token} in all three scheme blocks"
                )
                self.assertIn(token, light)
                self.assertIn(token, explicit_dark)
                self.assertIn(token, media_dark)
        # The light palette is AA-legible on the dimmer warm stone card; the dark
        # palette keeps the brighter approved hues in both dark paths.
        self.assertIn("--kb-stage-backlog:#464f48;", light)
        self.assertIn("--kb-stage-todo:#085170;", light)
        for dark in (explicit_dark, media_dark):
            self.assertIn("--kb-stage-backlog:#8fa79d;", dark)
            self.assertIn("--kb-stage-todo:#7dd3fc;", dark)
            self.assertIn("--kb-stage-needs:#fbbf24;", dark)

    def test_light_stage_counts_reach_wcag_aa(self) -> None:
        css = _read(BOARD_THEME)
        light = _rule_body(css, ".kb-board")
        tokens = _console_tokens("light")
        card = _rgb(tokens["md-surface-container-low"])
        for stage in STAGES:
            if stage == "done":
                # Done keeps the shared green wash, but the light ink is its own
                # darker green literal: --green alone is not AA on the dim card.
                hue_match = re.search(
                    r"--kb-stage-done:(#[0-9a-fA-F]{6});", light
                )
                self.assertIsNotNone(hue_match, "missing light done hue")
                assert hue_match is not None
                hue = _rgb(hue_match.group(1))
                match = re.search(
                    r"--kb-stage-done-soft:color-mix\(in srgb, var\(--green\) ([\d.]+)%",
                    light,
                )
            else:
                hue_match = re.search(
                    rf"--kb-stage-{stage}:(#[0-9a-fA-F]{{6}});", light
                )
                self.assertIsNotNone(hue_match, f"missing light {stage} hue")
                assert hue_match is not None
                hue = _rgb(hue_match.group(1))
                match = re.search(
                    rf"--kb-stage-{stage}-soft:rgba\([^)]*,\s*([\d.]+)\);", light
                )
            self.assertIsNotNone(match, f"missing light {stage} soft tint")
            assert match is not None
            alpha = float(match.group(1))
            if alpha > 1:  # rgba alpha can be written as a percentage
                alpha /= 100
            # .kb-count paints the soft tint over the column head, which already
            # carries the same wash; assert the double-composite case.
            head = _blend(hue, alpha, card)
            count_bg = _blend(hue, alpha, head)
            ratio = _contrast(hue, count_bg)
            with self.subTest(stage=stage):
                self.assertGreaterEqual(
                    ratio,
                    4.5,
                    f"light {stage} count ink is {ratio:.2f}:1 on its tint",
                )

    def test_report_state_chip_ink_reaches_wcag_aa_in_both_schemes(self) -> None:
        css = _read(BOARD_CSS)
        filled = _rule_body(css, ".kb-board .kb-btn.kb-report-btn")
        self.assertIn("background:var(--accent)", filled, "filled report button lost its accent fill")
        self.assertIn("color:var(--md-on-primary)", filled, "filled report button lost its ink")

        selectors = (
            ".kb-report-state",
            '.kb-report-state[data-status="NEEDS_INPUT"]',
            '.kb-report-state[data-status="DONE"]',
            '.kb-report-state[data-status="LIVE"]',
        )
        for scheme, tokens in (("light", _console_tokens("light")), ("dark", _console_tokens("dark"))):
            ink = _rgb(_resolve_color(tokens, "md-on-primary"))
            accent = _rgb(_resolve_color(tokens, "accent"))
            for selector in selectors:
                body = _rule_body(css, selector)
                mix = re.search(
                    r"background:color-mix\(in srgb, var\(--([\w-]+)\) ([\d.]+)%, var\(--([\w-]+)\)\)",
                    body,
                )
                if mix is not None:
                    alpha = float(mix.group(2)) / 100
                    background = _blend(
                        _rgb(_resolve_color(tokens, mix.group(1))),
                        alpha,
                        _rgb(_resolve_color(tokens, mix.group(3))),
                    )
                else:
                    self.assertIn("background:var(--accent)", body, f"{selector} lost its fill")
                    background = accent
                ratio = _contrast(ink, background)
                with self.subTest(scheme=scheme, selector=selector):
                    self.assertGreaterEqual(
                        ratio,
                        4.5,
                        f"{scheme} {selector} ink is {ratio:.2f}:1 on its composite",
                    )

    def test_forbidden_status_selectors_are_absent(self) -> None:
        css = _read(BOARD_THEME)
        for selector in FORBIDDEN_SELECTORS:
            self.assertNotIn(
                selector,
                css,
                f"board-theme.css must not restyle {selector} (owned by board.css)",
            )

    def test_card_clamp_and_overflow_guards_are_absent(self) -> None:
        css = _read(BOARD_THEME)
        self.assertNotIn("-webkit-line-clamp", css, "no line clamping in the theme layer")
        self.assertNotIn(".kb-card-labels", css, "do not resize the card label strip")
        self.assertNotIn(".kb-card-description", css, "do not clamp the card description")

    def test_status_tones_survive_the_stage_layer(self) -> None:
        css = _read(BOARD_THEME)
        # Card tiles stay neutral in the stage layer: no stage rail, and no
        # active border rule competing with board.css's single status accent.
        self.assertNotIn(
            "inset 2px 0 0 var(--kb-stage)",
            css,
            "cards must not carry a stage rail",
        )
        self.assertNotRegex(
            css,
            r'\[class~="kb-card-active"\]\s*\{[^}]*border-color',
            "the theme layer must not override the active card border",
        )
        self.assertNotRegex(
            css,
            r"\.kb-column\[data-stage\]\s+\.kb-card\s*\{[^}]*background(?:-image)?\s*:[^}]*--kb-stage",
            "the stage layer must not tint card surfaces (cards stay neutral)",
        )
        # The queued tone moved onto board.css itself; the color literals are now
        # token-based so the amber follows both schemes.
        board_css = _read(BOARD_CSS)
        self.assertIn(
            "border-color: color-mix(in srgb, var(--yellow) 50%, transparent);",
            board_css,
            "queued cards must keep the amber border in board.css",
        )
        self.assertIn(
            "box-shadow: inset 3px 0 0 color-mix(in srgb, var(--yellow) 75%, transparent);",
            board_css,
            "queued cards must keep the amber inset rail in board.css",
        )
        self.assertNotIn("rgba(210, 153, 34", board_css, "queued amber must use --yellow")
        self.assertIn(
            '.kb-board .kb-column[data-stage="done"] .kb-column-head h2',
            css,
            "Done keeps the approved green --kb-done title token",
        )
        self.assertIn(
            ".kb-board .kb-list-group[data-stage] "
            '.kb-list-row[class~="kb-list-row-queued"]:hover',
            css,
            "queued list rows must keep the amber hover wash",
        )

    def test_motion_is_guarded(self) -> None:
        css = _read(BOARD_THEME)
        self.assertIn("prefers-reduced-motion: reduce", css, "theme motion must be guarded")
        self.assertRegex(css, r"transition:\s*\n?\s*[^;]*140ms", "expected 140ms transitions")
        self.assertIn(
            'translateY(-1px)',
            css,
            "card hover should keep its small lift (guarded by reduced-motion)",
        )


class TestStageColoredColumns(unittest.TestCase):
    """The approved stage wash: column chrome carries the hue, cards stay neutral."""

    def test_theme_drops_the_stage_rail(self) -> None:
        css = _read(BOARD_THEME)
        self.assertNotRegex(
            css,
            r"\.kb-column\[data-stage\]\s*::?before\s*\{",
            "the approved design keeps only the 7px dot: no 2px column rail",
        )

    def test_theme_tints_the_column_frame(self) -> None:
        body = _rule_body(_read(BOARD_THEME), ".kb-board .kb-column[data-stage]")
        self.assertIn(
            "color-mix(in srgb, var(--kb-stage) 26%, var(--border))",
            body,
            "the column frame border must carry the stage hue",
        )

    def test_theme_washes_the_header_with_the_stage_tint(self) -> None:
        body = _rule_body(
            _read(BOARD_THEME),
            ".kb-board .kb-column[data-stage] .kb-column-head",
        )
        self.assertIn(
            "var(--kb-stage-soft)",
            body,
            "the header keeps its restrained stage wash",
        )
        self.assertIn(
            "color-mix(in srgb, var(--kb-stage) 30%, var(--border))",
            body,
            "the header's bottom border carries a 30% stage mix",
        )

    def test_theme_tints_the_header_title(self) -> None:
        body = _rule_body(
            _read(BOARD_THEME),
            ".kb-board .kb-column[data-stage] .kb-column-head h2",
        )
        self.assertIn(
            "color-mix(in srgb, var(--kb-stage) 55%, var(--muted))",
            body,
            "the header title mixes 55% of the stage hue into the muted ink",
        )

    def test_theme_tints_the_count_badge(self) -> None:
        body = _rule_body(
            _read(BOARD_THEME),
            ".kb-board .kb-column[data-stage] .kb-count",
        )
        self.assertIn("color:var(--kb-stage)", body, "the count inherits the stage hue")
        self.assertIn(
            "background:var(--kb-stage-soft)",
            body,
            "the count sits on the restrained stage tint",
        )
        self.assertIn(
            "color-mix(in srgb, var(--kb-stage) 38%, transparent)",
            body,
            "the count border carries the 38% stage mix",
        )

    def test_cards_stay_neutral(self) -> None:
        css = _read(BOARD_THEME)
        card_rule = _rule_body(css, ".kb-board .kb-column[data-stage] .kb-card")
        self.assertNotIn(
            "--kb-stage",
            card_rule,
            "cards must not pick up the column stage tint or a stage border/rail",
        )
        self.assertNotIn(
            "inset 2px 0 0 var(--kb-stage)",
            css,
            "cards must not carry a stage rail",
        )

    def test_theme_draws_one_stage_dot_in_the_header(self) -> None:
        body = _rule_body(
            _read(BOARD_THEME),
            ".kb-board .kb-column[data-stage] .kb-column-head h2::before",
        )
        self.assertIn("border-radius:50%", body, "the stage cue should be a round dot")
        self.assertIn("width:7px", body, "the stage dot should stay small (7px)")
        self.assertIn("height:7px", body, "the stage dot should stay small (7px)")
        self.assertIn(
            "background:var(--kb-stage)",
            body,
            "the stage dot must carry the per-stage hue",
        )

    def test_theme_keeps_the_done_header_override(self) -> None:
        body = _rule_body(
            _read(BOARD_THEME),
            '.kb-board .kb-column[data-stage="done"] .kb-column-head',
        )
        self.assertIn(
            "var(--kb-stage-done-soft)",
            body,
            "Done keeps the green complete header tint",
        )

    def test_columns_top_align_and_do_not_stretch(self) -> None:
        body = _rule_body(_read(BOARD_CSS), ".kb-columns")
        self.assertIn(
            "align-items:flex-start",
            body,
            ".kb-columns must top-align lanes so tall lanes are not clamped",
        )
        self.assertNotIn(
            "align-items:stretch",
            body,
            "stretching lanes to the scroller height clips tall columns",
        )

    def test_short_lanes_fill_the_board_height(self) -> None:
        body = _rule_body(_read(BOARD_CSS), ".kb-column")
        self.assertIn(
            "min-height:100%",
            body,
            "short lanes should still fill the board's content height",
        )

    def test_empty_zone_stays_quiet(self) -> None:
        body = _rule_body(
            _read(BOARD_THEME),
            ".kb-board .kb-column[data-stage] .kb-empty",
        )
        self.assertIn(
            "background:transparent",
            body,
            "the empty drop zone should not add another stage tint",
        )
        self.assertIn("border:1px dashed", body, "the empty drop zone stays a dashed hint")
        self.assertIn("--kb-stage) 22%", body, "the dashed hint keeps a faint stage tint")

    def test_header_keeps_its_compact_dimensions(self) -> None:
        body = _rule_body(_read(BOARD_CSS), ".kb-column-head")
        self.assertIn("min-height:40px", body, "the column header keeps its 40px lane")
        self.assertIn(
            "border-radius:calc(var(--kb-column-radius) - 1px) "
            "calc(var(--kb-column-radius) - 1px) 0 0",
            body,
            "the header follows the frame radius minus the 1px parent border",
        )
        self.assertIn(
            "padding-right:52px",
            body,
            "the header reserves room for the pinned \"+\" button",
        )

    def test_column_radius_stays_derived_from_the_frame(self) -> None:
        """The M3 frame used to be 16px while the header stayed at the base
        12px frame's 11px corners, so the tint arc sat inside the border and
        the corner read as a dark seam. The frame owns the radius and every
        inner surface derives from it; literal radii must not creep back."""
        frame = _rule_body(_read(BOARD_CSS), ".kb-column")
        self.assertIn(
            "--kb-column-radius:12px",
            frame,
            "board.css declares the base frame radius as one token",
        )
        self.assertIn(
            "border-radius:var(--kb-column-radius)",
            frame,
            "the frame paints the token instead of a literal radius",
        )
        head = _rule_body(_read(BOARD_CSS), ".kb-column-head")
        self.assertIn(
            "calc(var(--kb-column-radius) - 1px)",
            head,
            "the header keeps deriving its top corners from the frame radius",
        )
        self.assertNotIn(
            "border-radius:11px",
            head,
            "the header must not hardcode the old 11px corners",
        )
        self.assertNotIn(
            "border-radius:16px",
            head,
            "the header must not hardcode the M3 frame's 16px corners",
        )
        theme_frame = _rule_body(_read(MATERIAL3), ".kb-board .kb-column")
        self.assertIn(
            "--kb-column-radius:16px",
            theme_frame,
            "material3.css may only retune the frame radius token",
        )
        self.assertIn(
            "border-radius:var(--kb-column-radius)",
            theme_frame,
            "the M3 frame still paints the shared token",
        )
        self.assertNotIn(
            "border-radius:16px",
            theme_frame,
            "the M3 frame must not paint a literal radius beside the token",
        )
        self.assertNotIn(
            "border-radius:12px",
            theme_frame,
            "the M3 frame must not fork from the board.css base radius",
        )

    def test_header_controls_share_one_24px_row(self) -> None:
        css = _read(BOARD_CSS)
        button = _rule_body(css, ".kb-column-head .kb-btn")
        self.assertIn("font-family:inherit", button, "header buttons must inherit the UI font")
        self.assertIn("height:24px", button, "header buttons must share the 24px control row")
        count = _rule_body(css, ".kb-column-head .kb-count")
        self.assertIn("height:24px", count, "the count pill must align with the 24px buttons")

    def test_add_button_is_pinned_to_the_header_edge(self) -> None:
        body = _rule_body(_read(BOARD_CSS), ".kb-column-head > .kb-btn:last-child")
        self.assertIn(
            "position:absolute",
            body,
            'the "+" button should be pinned out of the header flow',
        )


if __name__ == "__main__":
    unittest.main()
