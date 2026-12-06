"""Schema for every non-secret Belphegor config setting.

This module is intentionally dependency-free (stdlib only, no project imports) so
both the bridge/UI layer and the server-rendered console page can import it
without creating an import cycle.

Secret settings (API keys, tokens, passwords) are declared here only so the
console can show a read-only "Set / Not set" badge; their values are never read
or written through the Web UI.

Lockout-risk settings (port/bind/public URL) and board/label/column names are
marked ``read_only`` for the same safety reason: editing them in the console
could strand the user out of the UI or break the board mapping.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Setting:
    """One configurable setting."""

    key: str
    label: str
    group: str
    kind: str
    default: str = ""
    choices: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    help: str = ""
    provider: str | None = None
    restart: bool = True
    advanced: bool = False
    secret: bool = False
    read_only: bool = False
    placeholder: str = ""
    single: bool = False


SETTINGS_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("runtime", "Runtime", "Core bridge behaviour, ports, notifications, and limits."),
    ("models", "Provider & Models", "Agent providers and model fallback stacks."),
    ("board", "Board & Workflow", "Board integration, labels, and workflow buckets."),
    ("tools", "Access Tools", "Optional credential/access tools offered to agents."),
    ("paths", "Paths & Storage", "Workspace, task, state, and repository locations."),
    ("containers", "Containers & Proxy", "Docker/nerdctl execution and auth proxy settings."),
    ("skills", "Skills", "Core-skill projection and phase pre-load settings."),
    ("pricing", "Pricing & Catalog", "Model catalog refresh and pricing overrides."),
    ("secrets", "Secrets", "Secret values are never displayed; edit them in config.toml."),
    ("derived", "Derived & Setup", "Values derived from the config or setup wizard."),
)


SETTINGS: tuple[Setting, ...] = (
    # --- Runtime ---------------------------------------------------------
    Setting(
        "BELPHEGOR_AGENT_PROVIDER", "Agent Provider", "runtime", "select",
        default="agy", choices=("opencode", "agy", "claude"),
        help="Headless agent runtime used to run cards.",
    ),
    Setting(
        "BELPHEGOR_BOARD_PROVIDER", "Board Provider", "runtime", "select",
        default="planka", choices=("planka",),
        help="Board integration backend.",
    ),
    Setting(
        "BELPHEGOR_MAX_CONCURRENT", "Max Concurrent Runs", "runtime", "int",
        default="2", minimum=1, maximum=16,
        help="Maximum number of task directories running at once (1-16).",
    ),
    Setting(
        "BELPHEGOR_RUN_TIMEOUT", "Run Timeout (seconds)", "runtime", "int",
        default="3600", minimum=30, maximum=86400,
        help="Per-run wall-clock timeout (30-86400 seconds).",
    ),
    Setting(
        "BELPHEGOR_REQUIRE_INTAKE", "Require Intake Setup", "runtime", "bool",
        default="1",
        help="Park cards in Need Action when a run's workspace cannot be inferred.",
    ),
    Setting(
        "BELPHEGOR_NOTIFY", "Desktop Notifications", "runtime", "select",
        default="auto", choices=("auto", "off"),
        help="auto uses notify-send when available; off disables desktop popups.",
    ),
    Setting(
        "BELPHEGOR_MAX_ATTACHMENT_MB", "Max Attachment Size (MB)", "runtime", "int",
        default="100", minimum=1, maximum=1024,
        help="Largest inbound/outbound card attachment accepted (1-1024 MB).",
    ),
    Setting(
        "BELPHEGOR_RECONCILE_EVERY", "Reconcile Interval (seconds)", "runtime", "int",
        default="60", minimum=5, maximum=3600,
        help="How often the bridge reconciles board cards (5-3600 seconds).",
    ),
    Setting(
        "SSL_CERT_FILE", "Custom CA Bundle", "runtime", "path",
        default="", advanced=True,
        help="Optional CA bundle path used for outbound TLS requests.",
    ),
    Setting(
        "BELPHEGOR_PORT", "Console Port", "runtime", "int",
        default="8787", minimum=1, maximum=65535, read_only=True,
        help="Lockout-risk: edit config.toml and restart the bridge.",
    ),
    Setting(
        "BELPHEGOR_BIND", "Bind Address", "runtime", "text",
        default="127.0.0.1", read_only=True,
        help="Lockout-risk: edit config.toml and restart the bridge.",
    ),
    Setting(
        "BELPHEGOR_PUBLIC_URL", "Public URL", "runtime", "url",
        default="http://localhost:8787", read_only=True,
        help="Lockout-risk: edit config.toml and restart the bridge.",
    ),

    # --- Provider & Models ----------------------------------------------
    Setting(
        "BELPHEGOR_OPENCODE_MODEL", "OpenCode Primary Model(s)", "models", "models",
        default="openrouter/anthropic/claude-haiku-5.5", provider="opencode",
        help="Comma-separated fallback list, tried in order.",
    ),
    Setting(
        "BELPHEGOR_OPENCODE_AGENT", "OpenCode Agent Name", "models", "text",
        default="", provider="opencode", placeholder="build",
        help="Optional --agent name passed to opencode.",
    ),
    Setting(
        "BELPHEGOR_OPENCODE_BIN", "OpenCode Binary", "models", "path",
        default="opencode", provider="opencode", advanced=True,
        help="Path or command name for the opencode binary.",
    ),
    Setting(
        "BELPHEGOR_WORKER_MODEL", "OpenCode Worker Subagent Model", "models", "model",
        default="openrouter/mistralai/devstral-2512", provider="opencode", single=True,
        help="Model used by built-in general/explore subagents.",
    ),
    Setting(
        "BELPHEGOR_REVIEWER_MODEL", "Reviewer Subagent Model (read-only)", "models", "model",
        default="", provider=None, single=True,
        help="Read-only reviewer subagent; falls back to the worker/parent model.",
    ),
    Setting(
        "BELPHEGOR_ORCHESTRATOR_MODEL", "Orchestrator Model(s)", "models", "models",
        default="", provider=None,
        help="Model used by the orchestrator/coordinator; blank uses the "
        "provider default (agy: gemini-pro-orchestrator-neon).",
    ),
    Setting(
        "BELPHEGOR_AUDITOR_MODEL", "Auditor Model(s)", "models", "models",
        default="", provider=None,
        help="Model used by the read-only auditor; comma-separated fallbacks.",
    ),
    Setting(
        "BELPHEGOR_AGY_MODEL", "Agy Model(s)", "models", "models",
        default="", provider="agy",
        help="Comma-separated fallback list for agy runs.",
    ),
    Setting(
        "BELPHEGOR_AGY_EFFORT", "Agy Effort", "models", "select",
        default="", choices=("", "minimal", "low", "medium", "high", "max"),
        provider="agy",
        help="Reasoning effort hint for agy (blank uses the provider default).",
    ),
    Setting(
        "BELPHEGOR_AGY_DISABLE_SLASH_COMMANDS", "Disable Agy Slash Commands", "models", "bool",
        default="0", provider="agy", advanced=True,
        help="Disable slash commands/skills in agy runs.",
    ),
    Setting(
        "AGY_BIN", "Agy Binary", "models", "path",
        default="", provider="agy", advanced=True, placeholder="agy",
        help="Path or command name for the agy binary.",
    ),
    Setting(
        "BELPHEGOR_CLAUDE_MODEL", "Claude Model(s)", "models", "models",
        default="", provider="claude",
        help="Comma-separated fallback list for Claude Code runs.",
    ),
    Setting(
        "CLAUDE_BIN", "Claude Binary", "models", "path",
        default="", provider="claude", advanced=True,
        placeholder="~/.local/bin/claude",
        help="Blank auto-detects claude on PATH or ~/.local/bin/claude.",
    ),
    Setting(
        "BELPHEGOR_SKILLS_DIR", "Skills Directory", "models", "path",
        default="", provider="claude", advanced=True,
        help="Directory mounted into the Claude container as skills.",
    ),
    Setting(
        "OPENCODE_CONFIG", "OpenCode Config Path", "models", "path",
        default="", provider="opencode", advanced=True,
        help="Optional opencode.json config file path.",
    ),

    # --- Board & Workflow (read-only) -----------------------------------
    Setting(
        "BELPHEGOR_TRIGGER_LABEL", "Trigger Label", "board", "text",
        default="agy", read_only=True,
        help="Label that starts a run; edit config.toml and restart.",
    ),
    Setting(
        "BOT_USERNAME", "Bot Username", "board", "text",
        default="agy", read_only=True,
        help="Planka board bot user; edit config.toml and restart.",
    ),
    Setting(
        "BOT_MARKER", "Bot Marker", "board", "text",
        default="", read_only=True,
        help="Prefix used on bot comments; edit config.toml and restart.",
    ),
    Setting(
        "BELPHEGOR_BACKLOG_BUCKET", "Backlog Column", "board", "text",
        default="backlog", read_only=True,
        help="Cards here stay parked; edit config.toml and restart.",
    ),
    Setting(
        "BELPHEGOR_QUEUE_BUCKET", "Queue Column", "board", "text",
        default="queue", read_only=True,
        help="Column shown while a run waits for a free slot; edit config.toml and restart.",
    ),
    Setting(
        "BELPHEGOR_PLANNING_BUCKET", "Planning Column", "board", "text",
        default="planning", read_only=True,
        help="Plan-first runs park here while the orchestrator gathers info and plans.",
    ),
    Setting(
        "BELPHEGOR_AUDIT_BUCKET", "Auditing Column", "board", "text",
        default="auditing", read_only=True,
        help="Manual audit trigger column; edit config.toml and restart.",
    ),
    Setting(
        "BELPHEGOR_PLAN_FIRST_LABEL", "Plan-First Label", "board", "text",
        default="plan-first", read_only=True,
        help="Plan-first gate label; edit config.toml and restart.",
    ),
    Setting(
        "BELPHEGOR_ORCHESTRATOR_LABEL", "Orchestrator Label", "board", "text",
        default="orchestrator", read_only=True,
        help="Orchestrator mode label; edit config.toml and restart.",
    ),
    Setting(
        "BELPHEGOR_JUST_DO_IT_LABEL", "Just-Do-It Label", "board", "text",
        default="just-do-it", read_only=True,
        help="Retired label, ignored for mode/orchestration (all cards are "
        "plan-first + orchestrated); edit config.toml and restart.",
    ),
    Setting(
        "PLANKA_BOARD_NAME", "Planka Board Name", "board", "text",
        default="General", read_only=True,
        help="Initial Planka board name; edit config.toml and restart.",
    ),
    Setting(
        "PLANKA_WEBHOOK_URL", "Planka Webhook URL", "board", "url",
        default="", advanced=True,
        help="URL Planka calls for card webhooks; blank uses "
        "http://127.0.0.1:<BELPHEGOR_PORT>/planka.",
    ),

    # --- Access Tools ----------------------------------------------------
    Setting(
        "BELPHEGOR_TOOLS", "Enabled Access Tools", "tools", "list",
        default="", restart=False,
        help="Comma list of gh,azure,aws,aws-elevated; blank = all available.",
    ),
    Setting(
        "BELPHEGOR_AWS_READONLY_PROFILES", "AWS Read-Only Profiles", "tools", "list",
        default="", restart=False,
        help="Comma-separated AWS profiles exposed by the aws access tool.",
    ),
    Setting(
        "AP_BIN", "AWS Profile Helper (ap)", "tools", "path",
        default="", advanced=True, restart=False,
        placeholder="~/.cargo/bin/ap",
        help="Blank auto-detects the ap AWS profile helper on PATH or ~/.cargo/bin/ap.",
    ),

    # --- Paths & Storage -------------------------------------------------
    Setting(
        "BELPHEGOR_TASKS_ROOT", "Tasks Root", "paths", "path",
        default="~/workspace/kanban-tasks",
        help="Root directory for per-card task directories.",
    ),
    Setting(
        "BELPHEGOR_STATE_ROOT", "State Root", "paths", "path",
        default="~/.local/share/belphegor",
        help="Directory for logs, reports, and runtime state.",
    ),
    Setting(
        "BELPHEGOR_REPOS_ROOT", "Repos Root", "paths", "path",
        default="~/workspace/belphegor/repos",
        help="Directory scanned for repos (BELPHEGOR_REPOS_ROOT/*/.git).",
    ),
    Setting(
        "BELPHEGOR_REPOS", "Extra Repos", "paths", "list",
        default="",
        help="Comma-separated name=path entries for extra repositories.",
    ),
    Setting(
        "BELPHEGOR_SHARE_CARGO_TARGET", "Share Cargo Target", "paths", "bool",
        default="1",
        help="Share CARGO_TARGET_DIR across worktrees to speed up Rust builds.",
    ),
    Setting(
        "BELPHEGOR_PROMPTS_FILE", "Prompt Overrides File", "paths", "path",
        default="~/.local/share/belphegor/prompt-overrides.json", advanced=True,
        help="Where console prompt overrides are stored.",
    ),

    # --- Containers & Proxy ----------------------------------------------
    Setting(
        "BELPHEGOR_CONTAINER_CLI", "Container CLI", "containers", "select",
        default="docker", choices=("docker", "nerdctl"),
        help="CLI used to run Planka and optional agent containers.",
    ),
    Setting(
        "BELPHEGOR_CLAUDE_MODE", "Claude Mode", "containers", "select",
        default="docker", choices=("docker", "host"),
        help="Run Claude Code in an isolated container or directly on the host.",
    ),
    Setting(
        "BELPHEGOR_AGENT_IMAGE", "Agent Image", "containers", "text",
        default="belphegor:latest",
        help="Container image used for Claude Code runs.",
    ),
    Setting(
        "BELPHEGOR_MAX_TURNS", "Max Agent Turns", "containers", "int",
        default="100", minimum=1, maximum=10000,
        help="Maximum agent turns per Claude Code run (1-10000).",
    ),
    Setting(
        "BELPHEGOR_PROXY_PORT", "Auth Proxy Port", "containers", "int",
        default="8788", minimum=1, maximum=65535,
        help="Local OAuth proxy port used by containerized Claude runs.",
    ),
    Setting(
        "BELPHEGOR_PROXY_URL", "Auth Proxy URL", "containers", "url",
        default="", advanced=True,
        help="Optional externally reachable auth proxy URL.",
    ),
    Setting(
        "BELPHEGOR_DOCKER_NET", "Docker Network Mode", "containers", "select",
        default="host", choices=("", "host", "bridge"),
        help="host on Linux/rootless; bridge on macOS/Docker Desktop.",
    ),
    Setting(
        "BELPHEGOR_DOCKER_USER", "Docker User", "containers", "text",
        default="", advanced=True,
        help="Optional container user/group mapping.",
    ),

    # --- Skills ----------------------------------------------------------
    Setting(
        "BELPHEGOR_SKILLS", "Core Skills", "skills", "select",
        default="on", choices=("on", "off"),
        help="Project the in-tree core skills into prompts/providers; "
        "off runs bare with no core-skill projection.",
    ),

    # --- Pricing & Catalog ----------------------------------------------
    Setting(
        "BELPHEGOR_MODEL_CATALOG_TIMEOUT", "Model Catalog Timeout (seconds)", "pricing", "float",
        default="10", minimum=1, maximum=60, restart=False,
        help="Catalog refresh timeout when the Settings page loads (1-60s).",
    ),
    Setting(
        "BELPHEGOR_PRICING_URL", "Pricing URL", "pricing", "url",
        default="https://openrouter.ai/api/v1/models", restart=False,
        help="Blank uses the OpenRouter catalog URL. Set to off in config.toml "
        "to disable pricing fetches.",
    ),
    Setting(
        "BELPHEGOR_PRICING_CACHE_TTL", "Pricing Cache TTL (seconds)", "pricing", "int",
        default="21600", minimum=0, maximum=2592000, restart=False,
        help="How long cached pricing is considered fresh (0-2592000s).",
    ),
    Setting(
        "BELPHEGOR_MODEL_PRICING", "Model Pricing Overrides JSON", "pricing", "json",
        default="", restart=False,
        help='JSON object: {"model-name": [input, output, cache_read, cache_write]}.',
    ),

    # --- Secrets (status only; never read/displayed) --------------------
    Setting("WEBHOOK_SECRET", "Webhook Secret", "secrets", "text", secret=True),
    Setting("PLANKA_DB_PASSWORD", "Planka DB Password", "secrets", "text", secret=True),
    Setting("PLANKA_SECRET_KEY", "Planka Secret Key", "secrets", "text", secret=True),
    Setting("PLANKA_API_KEY", "Planka API Key", "secrets", "text", secret=True),
    Setting("PLANKA_BOT_API_KEY", "Planka Bot API Key", "secrets", "text", secret=True),
    Setting("PLANKA_ADMIN_PASSWORD", "Planka Admin Password", "secrets", "text", secret=True),
    Setting("CLAUDE_OAUTH_TOKEN", "Claude OAuth Token", "secrets", "text", secret=True),
    Setting("OPENROUTER_API_KEY", "OpenRouter API Key", "secrets", "text", secret=True),
    Setting(
        "OPENCODE_CONFIG_CONTENT", "OpenCode Config JSON (may contain secrets)",
        "secrets", "json", secret=True,
        help="Inline JSON merged into opencode's headless config; may contain "
        "provider API keys, so it is status-only here.",
    ),
    Setting("TEAMS_WEBHOOK_URL", "Teams Webhook URL", "secrets", "text", secret=True),
    Setting("BOT_TOKEN", "Bot Token", "secrets", "text", secret=True),
    Setting("BOT_PASSWORD", "Bot Password", "secrets", "text", secret=True),
    Setting("VIKUNJA_TOKEN", "Vikunja Token", "secrets", "text", secret=True),

    # --- Derived & Setup (read-only) ------------------------------------
    Setting(
        "BELPHEGOR_CONFIG_FILE", "Config File", "derived", "path",
        default="~/.config/belphegor/config.toml", read_only=True,
        help="Active TOML configuration file.",
    ),
    Setting(
        "BELPHEGOR_VERSION", "App Version", "derived", "text",
        default="", read_only=True,
        help="Belphegor application version: VERSION base plus git build metadata.",
    ),
    Setting(
        "BELPHEGOR_ENV_FILE", "Legacy Env File", "derived", "path",
        default="~/.config/belphegor/env", read_only=True,
        help="Legacy env fallback; only read when config.toml is absent. "
        "Pre-rename installs may still resolve ~/.config/kb-agent/env.",
    ),
    Setting(
        "PLANKA_URL", "Planka URL", "derived", "url",
        default="http://localhost:8787/board", read_only=True,
        help="Derived from BELPHEGOR_PUBLIC_URL by planka_stack.py.",
    ),
    Setting(
        "BELPHEGOR_APPROVAL_BASE", "Approval Base URL", "derived", "url",
        default="", read_only=True,
        help="Optional base URL used for access/approval links.",
    ),
    Setting(
        "PLANKA_ADMIN_EMAIL", "Planka Admin Email", "derived", "text",
        default="", read_only=True,
        help="Read once when the Planka database is created.",
    ),
    Setting(
        "PLANKA_ADMIN_NAME", "Planka Admin Name", "derived", "text",
        default="Admin", read_only=True,
        help="Read once when the Planka database is created.",
    ),
    Setting(
        "PLANKA_ADMIN_USERNAME", "Planka Admin Username", "derived", "text",
        default="admin", read_only=True,
        help="Read once when the Planka database is created.",
    ),
)


SETTINGS_BY_KEY: dict[str, Setting] = {s.key: s for s in SETTINGS}

EDITABLE_SETTINGS_KEYS: tuple[str, ...] = tuple(
    s.key for s in SETTINGS if not s.secret and not s.read_only
)

SECRET_SETTINGS: tuple[Setting, ...] = tuple(s for s in SETTINGS if s.secret)
SECRET_SETTING_KEYS: tuple[str, ...] = tuple(s.key for s in SECRET_SETTINGS)

READ_ONLY_SETTINGS: tuple[Setting, ...] = tuple(s for s in SETTINGS if s.read_only)
READ_ONLY_SETTING_KEYS: tuple[str, ...] = tuple(s.key for s in READ_ONLY_SETTINGS)

RESTART_REQUIRED_KEYS: tuple[str, ...] = tuple(
    s.key for s in SETTINGS if s.restart and not s.secret and not s.read_only
)


def group_settings(group_id: str) -> tuple[Setting, ...]:
    """Return the settings belonging to one group, in schema order."""
    return tuple(s for s in SETTINGS if s.group == group_id)


def settings_meta() -> dict[str, Any]:
    """Return a JSON-friendly description of the schema (labels/choices/etc.)."""
    return {
        "groups": [
            {"id": gid, "title": title, "description": desc}
            for gid, title, desc in SETTINGS_GROUPS
        ],
        "settings": [
            {
                "key": s.key,
                "label": s.label,
                "group": s.group,
                "kind": s.kind,
                "default": s.default,
                "choices": list(s.choices),
                "minimum": s.minimum,
                "maximum": s.maximum,
                "help": s.help,
                "provider": s.provider,
                "restart": s.restart,
                "advanced": s.advanced,
                "secret": s.secret,
                "read_only": s.read_only,
                "placeholder": s.placeholder,
                "single": s.single,
            }
            for s in SETTINGS
        ],
    }


# ---------------------------------------------------------------------------
# TOML mapping helpers
# ---------------------------------------------------------------------------

# A handful of settings read better under a shorter/native TOML key. Everything
# else maps mechanically: ``BELPHEGOR_MAX_CONCURRENT`` -> ``[runtime] max_concurrent``.
TOML_KEY_OVERRIDES: dict[str, tuple[str, str]] = {
    "BELPHEGOR_TOOLS": ("tools", "enabled"),
    "BELPHEGOR_REPOS": ("paths", "extra_repos"),
    "BELPHEGOR_PUBLIC_URL": ("runtime", "public_url"),
    "BELPHEGOR_BIND": ("runtime", "bind"),
    "BELPHEGOR_AGENT_PROVIDER": ("runtime", "agent_provider"),
    "BELPHEGOR_BOARD_PROVIDER": ("runtime", "board_provider"),
    "BELPHEGOR_OPENCODE_MODEL": ("models", "opencode"),
    "BELPHEGOR_AGY_MODEL": ("models", "agy"),
    "BELPHEGOR_CLAUDE_MODEL": ("models", "claude"),
    "BELPHEGOR_WORKER_MODEL": ("models", "worker"),
    "BELPHEGOR_REVIEWER_MODEL": ("models", "reviewer"),
    "BELPHEGOR_ORCHESTRATOR_MODEL": ("models", "orchestrator"),
    "BELPHEGOR_AUDITOR_MODEL": ("models", "auditor"),
    "BELPHEGOR_OPENCODE_AGENT": ("models", "opencode_agent"),
    "BELPHEGOR_OPENCODE_BIN": ("models", "opencode_bin"),
    "BELPHEGOR_CONTAINER_CLI": ("containers", "cli"),
    "BELPHEGOR_CLAUDE_MODE": ("containers", "claude_mode"),
    "BELPHEGOR_AGENT_IMAGE": ("containers", "agent_image"),
    "BELPHEGOR_PRICING_URL": ("pricing", "url"),
    "BELPHEGOR_PRICING_CACHE_TTL": ("pricing", "cache_ttl"),
    "BELPHEGOR_MODEL_CATALOG_TIMEOUT": ("pricing", "catalog_timeout"),
    "BELPHEGOR_MODEL_PRICING": ("pricing", "model_pricing"),
    "BELPHEGOR_AWS_READONLY_PROFILES": ("tools", "aws_readonly_profiles"),
    # First-time Planka setup inputs. They live in the ``derived`` group for
    # console grouping/read-only status, but must still be persisted.
    "PLANKA_ADMIN_EMAIL": ("board", "planka_admin_email"),
    "PLANKA_ADMIN_NAME": ("board", "planka_admin_name"),
    "PLANKA_ADMIN_USERNAME": ("board", "planka_admin_username"),
}


def toml_section_for(key: str) -> str | None:
    """Return the TOML section for an env-style setting key.

    Unknown settings and true derived settings are never persisted, so they
    return ``None``. Explicit overrides win over the group rule (this is how
    the first-time Planka admin inputs are persisted even though they live in
    the ``derived`` console group). Secret settings always live in the
    ``[secrets]`` table.
    """
    setting = SETTINGS_BY_KEY.get(key)
    if setting is None:
        return None
    override = TOML_KEY_OVERRIDES.get(key)
    if override is not None:
        return override[0]
    if setting.group == "derived":
        return None
    if setting.secret:
        return "secrets"
    return setting.group


def toml_key_for(key: str) -> str | None:
    """Return the TOML key for an env-style setting key (``None`` if derived)."""
    setting = SETTINGS_BY_KEY.get(key)
    if setting is None:
        return None
    override = TOML_KEY_OVERRIDES.get(key)
    if override is not None:
        return override[1]
    if setting.group == "derived":
        return None
    lowered = key.lower()
    if lowered.startswith("belphegor_"):
        lowered = lowered[len("belphegor_"):]
    return lowered


SETTINGS_BY_TOML: dict[tuple[str, str], Setting] = {}
for _setting in SETTINGS:
    _section = toml_section_for(_setting.key)
    _toml_key = toml_key_for(_setting.key)
    if _section is None or _toml_key is None:
        continue
    SETTINGS_BY_TOML[(_section, _toml_key)] = _setting
del _setting, _section, _toml_key


def env_key_for_toml(section: str, key: str) -> str | None:
    """Reverse lookup: ``[section] key`` -> env-style setting key."""
    setting = SETTINGS_BY_TOML.get((section, key))
    return setting.key if setting is not None else None


def setting_toml_type(setting: Setting) -> str:
    """Return the native TOML value type used for ``setting``."""
    if setting.kind in ("int", "float"):
        return "number"
    if setting.kind == "bool":
        return "bool"
    if setting.kind in ("list", "models"):
        return "array"
    if setting.kind == "json":
        return "json-string"
    return "string"


_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


def encode_setting_value(setting: Setting, raw: str) -> object:
    """Encode a raw env-style string as a native TOML value."""
    kind = setting.kind
    if kind == "int":
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            raise ValueError(f"{setting.key}: expected an integer") from None
    if kind == "float":
        try:
            return float(str(raw).strip())
        except (TypeError, ValueError):
            raise ValueError(f"{setting.key}: expected a number") from None
    if kind == "bool":
        text = str(raw).strip().lower()
        if text in _TRUE_VALUES:
            return True
        if text in _FALSE_VALUES:
            return False
        raise ValueError(f"{setting.key}: expected a boolean")
    if kind in ("list", "models"):
        return [part.strip() for part in str(raw).split(",") if part.strip()]
    if kind == "json":
        # Keep JSON blobs (and secret config) byte-for-byte as a TOML string.
        return raw
    return str(raw)


def decode_setting_value(setting: Setting, value: object) -> str:
    """Decode a native TOML value back to its env-style string form."""
    kind = setting.kind
    if kind == "int":
        return str(int(value))
    if kind == "float":
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return repr(number)
    if kind == "bool":
        if isinstance(value, str):
            return "1" if value.strip().lower() in _TRUE_VALUES else "0"
        return "1" if bool(value) else "0"
    if kind in ("list", "models"):
        if isinstance(value, (list, tuple)):
            return ",".join(str(part) for part in value)
        return str(value)
    if kind == "json":
        return str(value)
    return str(value)
