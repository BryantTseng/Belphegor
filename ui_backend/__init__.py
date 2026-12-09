"""Web UI implementation package.

Settings, model catalog, pricing, task-directory, and log helpers grouped by
concern. Import from this package directly; there is no facade module.
"""

from __future__ import annotations

from version import VERSION as APP_VERSION
from settings_schema import (
    EDITABLE_SETTINGS_KEYS,
    RESTART_REQUIRED_KEYS,
    SECRET_SETTINGS,
    SETTINGS,
    SETTINGS_BY_KEY,
    Setting,
)

from .catalog import (
    DEFAULT_OPENCODE_MODELS,
    MODEL_CATALOG_FAILURE_BACKOFF,
    MODEL_CATALOG_TIMEOUT_DEFAULT,
    MODEL_CATALOG_TIMEOUT_MAX,
    MODEL_CATALOG_TIMEOUT_MIN,
    MODEL_CATALOG_TTL,
    _catalog_info,
    _fetch_models_sync,
    _model_catalog_timeout,
    _opencode_models_cache,
    _opencode_models_lock,
    _opencode_models_refreshing,
    _opencode_models_retry_after,
    _parse_opencode_models,
    _refresh_opencode_models_bg,
    _start_opencode_refresh_bg,
    list_opencode_models,
    model_catalog_info,
)
from .logs import _SAFE_SESSION_RE, list_recent_logs, read_log_tail
from .pricing import get_pricing_overview, list_pricing_models
from .settings import (
    _ALLOWED_ACCESS_TOOLS,
    _read_config_values,
    _SHA256_RE,
    _validate_setting_value,
    get_settings_meta,
    read_editable_settings,
    read_settings_values,
    secret_status,
    update_config_file,
    validate_settings_updates,
)
from .tasks import (
    _TASK_DIR_NAME_RE,
    _dir_size_bytes,
    _git_worktree_mainrepo,
    _prune_git_worktree,
    _remove_child_dir,
    delete_all_task_dirs,
    delete_task_dir,
    list_task_dirs,
    task_dir_conflicts_active,
)

__all__ = [
    "APP_VERSION",
    "DEFAULT_OPENCODE_MODELS",
    "EDITABLE_SETTINGS_KEYS",
    "MODEL_CATALOG_FAILURE_BACKOFF",
    "MODEL_CATALOG_TIMEOUT_DEFAULT",
    "MODEL_CATALOG_TIMEOUT_MAX",
    "MODEL_CATALOG_TIMEOUT_MIN",
    "MODEL_CATALOG_TTL",
    "RESTART_REQUIRED_KEYS",
    "SECRET_SETTINGS",
    "SETTINGS",
    "SETTINGS_BY_KEY",
    "Setting",
    "_ALLOWED_ACCESS_TOOLS",
    "_SAFE_SESSION_RE",
    "_SHA256_RE",
    "_TASK_DIR_NAME_RE",
    "_catalog_info",
    "_dir_size_bytes",
    "_fetch_models_sync",
    "_git_worktree_mainrepo",
    "_model_catalog_timeout",
    "_opencode_models_cache",
    "_opencode_models_lock",
    "_opencode_models_refreshing",
    "_opencode_models_retry_after",
    "_parse_opencode_models",
    "_prune_git_worktree",
    "_read_config_values",
    "_refresh_opencode_models_bg",
    "_remove_child_dir",
    "_start_opencode_refresh_bg",
    "_validate_setting_value",
    "delete_all_task_dirs",
    "delete_task_dir",
    "get_pricing_overview",
    "get_settings_meta",
    "list_opencode_models",
    "list_pricing_models",
    "list_recent_logs",
    "list_task_dirs",
    "model_catalog_info",
    "read_editable_settings",
    "read_log_tail",
    "read_settings_values",
    "secret_status",
    "task_dir_conflicts_active",
    "update_config_file",
    "validate_settings_updates",
]
