from __future__ import annotations

import shutil
import subprocess

from tools import AccessTool


class GhTool(AccessTool):
    kind = "gh"
    description = "GitHub CLI as the user"
    workflow_hint = (
        "Before the first `gh` command or `git push`, check the granted list above: if `gh` is not "
        "granted, stop and emit `ACCESS_REQUEST: gh` with a one-line reason, and do not run `gh` or "
        "push until the user approves. Local commits and tests are fine without access. (`gh` is "
        "automatically unauthenticated when not granted via the GH_CONFIG_DIR fence, so do not try to "
        "work around it.)"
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
