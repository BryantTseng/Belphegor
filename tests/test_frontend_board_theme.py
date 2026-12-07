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
BOARD_COLUMN = ROOT / "frontend" / "src" / "components" / "BoardColumn.tsx"
LIST_VIEW = ROOT / "frontend" / "src" / "components" / "ListView.tsx"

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
        self.assertEqual(
            len(STAGES),
            len(soft_tints),
            "expected one -soft token per stage",
        )
        for alpha in soft_tints:
            value = int(alpha)
            self.assertGreaterEqual(value, 6, "stage tints must be at least 6% alpha")
            self.assertLessEqual(value, 10, "stage tints must be at most 10% alpha")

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
        # The queued tone moved onto board.css itself.
        board_css = _read(BOARD_CSS)
        self.assertIn(
            "border-color: rgba(210, 153, 34, 0.5);",
            board_css,
            "queued cards must keep the amber border in board.css",
        )
        self.assertIn(
            "inset 3px 0 0 rgba(210, 153, 34, 0.75);",
            board_css,
            "queued cards must keep the amber inset rail in board.css",
        )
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


if __name__ == "__main__":
    unittest.main()
