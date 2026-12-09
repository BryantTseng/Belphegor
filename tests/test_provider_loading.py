"""Provider registry, proxy token registry, and secret stripping."""

from __future__ import annotations

import os
import tempfile
import unittest

from provider_test_helpers import ROOT  # noqa: F401  (sys.path bootstrap)

from providers import (
    BoardProvider,
    is_valid_proxy_token,
    load_agent_provider,
    load_board_provider,
    register_proxy_token,
    unregister_proxy_token,
)
from providers.claude import ClaudeAgent
from providers.opencode import OpenCodeAgent


class TestProviderLoadingAndRegistry(unittest.TestCase):
    def test_load_builtin_board_and_reject_planka_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = load_board_provider(
                "builtin",
                {
                    "BELPHEGOR_BOARD_DB": os.path.join(tmp, "board.sqlite3"),
                    "BELPHEGOR_BOARD_ATTACHMENTS": os.path.join(tmp, "attachments"),
                },
            )
            self.assertIsInstance(board, BoardProvider)
            board.close()
            with self.assertRaises(ValueError):
                load_board_provider("planka", {})

    def test_load_claude_and_opencode_providers(self):
        claude_docker = load_agent_provider("claude", {"BELPHEGOR_CLAUDE_MODE": "docker"})
        self.assertIsInstance(claude_docker, ClaudeAgent)
        self.assertTrue(claude_docker.needs_auth_proxy)

        claude_host = load_agent_provider("claude", {"BELPHEGOR_CLAUDE_MODE": "host"})
        self.assertIsInstance(claude_host, ClaudeAgent)
        self.assertFalse(claude_host.needs_auth_proxy)

        opencode = load_agent_provider("opencode", {})
        self.assertIsInstance(opencode, OpenCodeAgent)

    def test_removed_agy_provider_is_rejected(self):
        with self.assertRaises(ValueError) as raised:
            load_agent_provider("agy", {})
        self.assertEqual(
            str(raised.exception),
            "Unknown agent provider 'agy'. Supported: claude, opencode",
        )

    def test_proxy_token_lifecycle(self):
        tok = "ephemeral-test-token-123"
        self.assertFalse(is_valid_proxy_token(tok))
        self.assertFalse(is_valid_proxy_token(""))
        register_proxy_token(tok, "task-42")
        self.assertTrue(is_valid_proxy_token(tok))
        unregister_proxy_token(tok)
        self.assertFalse(is_valid_proxy_token(tok))

    def test_secrets_stripped_from_agent_base_env(self):
        dirty_env = {
            "PATH": "/usr/bin",
            "PLANKA_API_KEY": "secret-planka",
            "PLANKA_BOT_API_KEY": "secret-bot",
            "PLANKA_DB_PASSWORD": "secret-db",
            "PLANKA_SECRET_KEY": "secret-key",
            "PLANKA_ADMIN_PASSWORD": "secret-admin",
            "WEBHOOK_SECRET": "secret-hook",
            "CLAUDE_OAUTH_TOKEN": "secret-oauth",
            "TEAMS_WEBHOOK_URL": "https://secret",
            "OPENROUTER_API_KEY": "sk-or-secret",
            "SAFE_VAR": "keep-me",
        }
        secret_keys = (
            "PLANKA_API_KEY",
            "PLANKA_BOT_API_KEY",
            "PLANKA_DB_PASSWORD",
            "PLANKA_SECRET_KEY",
            "PLANKA_ADMIN_PASSWORD",
            "WEBHOOK_SECRET",
            "CLAUDE_OAUTH_TOKEN",
            "TEAMS_WEBHOOK_URL",
            "OPENROUTER_API_KEY",
        )
        agent = load_agent_provider("claude", dirty_env)
        for secret_key in secret_keys:
            self.assertNotIn(secret_key, agent.base_env)
        self.assertEqual(agent.base_env.get("SAFE_VAR"), "keep-me")

        from unittest import mock

        with mock.patch.dict(os.environ, dirty_env, clear=True):
            for name in ("claude", "opencode"):
                agent = load_agent_provider(name, {})
                for secret_key in secret_keys:
                    self.assertNotIn(secret_key, agent.base_env)
                self.assertEqual(agent.base_env.get("SAFE_VAR"), "keep-me")


if __name__ == "__main__":
    unittest.main()
