from __future__ import annotations

import shutil
import subprocess

from tools import AccessTool


class GhTool(AccessTool):
    kind = "gh"
    description = "GitHub CLI as the user"
    workflow_hint = (
        "When ready to push or open a PR with `gh pr create`: if `gh` is not yet granted below, "
        "finish your local commits and tests first, summarize results, and request `ACCESS_REQUEST: gh`."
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
