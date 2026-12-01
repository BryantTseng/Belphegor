from __future__ import annotations

from pathlib import Path
import shutil

from tools import AccessTool

AZURE_DIR = Path("~/.azure").expanduser()


class AzureTool(AccessTool):
    kind = "azure"
    description = "Azure CLI as the user"

    def available(self) -> bool:
        return AZURE_DIR.is_dir()

    def credentials(self, variant: str, tmpdir: str) -> dict[str, str]:
        dst = Path(tmpdir) / "azure"
        shutil.copytree(
            AZURE_DIR,
            dst,
            ignore=shutil.ignore_patterns("logs", "commands", "telemetry*"),
        )
        return {"AZURE_CONFIG_DIR": str(dst)}
