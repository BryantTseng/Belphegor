from __future__ import annotations

import shutil
import subprocess

from tools import AccessTool


class GhTool(AccessTool):
    kind = "gh"
    description = "GitHub CLI as the user"
    workflow_hint = (
        "Before the first `gh` command or `git push`, the item must be in the granted list above "
        "(the `GH_CONFIG_DIR` fence leaves `gh` unauthenticated otherwise); if it is missing, follow "
        "the access protocol in the system prompt instead of working around the fence."
    )

    def available(self) -> bool:
        return shutil.which("gh") is not None

    def credentials(self, variant: str, tmpdir: str) -> dict[str, str]:
        token = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()
        return {"GH_TOKEN": token}
