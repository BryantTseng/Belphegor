from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess
from typing import Mapping

from tools import AccessTool


class AwsTool(AccessTool):
    """AWS CLI credentials for one profile. Read-only by default; see `AwsElevatedTool`."""

    kind = "aws"
    description = "read-only"
    takes_variant = True
    elevated = False

    def __init__(self, env: Mapping[str, str]):
        super().__init__(env)
        # Profile tool `ap` (usually a shell function wrapping ~/.cargo/bin/ap)
        self.ap = env.get("AP_BIN") or shutil.which("ap") or str(Path("~/.cargo/bin/ap").expanduser())
        self.have_ap = Path(self.ap).exists() or bool(shutil.which(self.ap))
        self._profiles: list[str] | None = None

    def readonly_profiles(self) -> list[str]:
        if self._profiles is None:
            self._profiles = self._load_readonly_profiles()
        return self._profiles

    def _load_readonly_profiles(self) -> list[str]:
        if not self.have_ap:
            return [p.strip() for p in self.env.get("BELPHEGOR_AWS_READONLY_PROFILES", "").split(",") if p.strip()]
        try:
            out = subprocess.run(
                [self.ap, "list", "--readonly"],
                capture_output=True,
                text=True,
                timeout=30,
                stdin=subprocess.DEVNULL,
            ).stdout
        except Exception:
            return []
        return re.findall(r"^\s*READONLY\s+(?:PROD\s+)?(\S+)", out, re.M)

    def available(self) -> bool:
        return bool(self.readonly_profiles())

    def variants(self) -> list[str]:
        return self.readonly_profiles()

    def validate(self, variant: str) -> str | None:
        if not variant:
            return f"needs a profile, e.g. `{self.kind}:<profile>`"
        if not self.elevated and variant not in self.readonly_profiles():
            return f"not a READONLY profile (use `aws-elevated:{variant}` for write access)"
        return None

    def describe(self) -> str:
        profiles = self.variants()
        shown = ", ".join(profiles[:10]) or "(none found)"
        suffix = f", +{len(profiles) - 10} more" if len(profiles) > 10 else ""
        return f"aws:<profile> ({self.description}; profiles: {shown}{suffix})"

    def _cmd(self, profile: str, *args: str) -> list[str]:
        if self.have_ap:
            return [self.ap, "exec", profile] + (["--elevated"] if self.elevated else []) + ["--", "aws", *args]
        return ["aws", "--profile", profile, *args]

    def credentials(self, variant: str, tmpdir: str) -> dict[str, str]:
        if err := self.validate(variant):
            raise RuntimeError(err)
        env: dict[str, str] = {}
        out = subprocess.run(
            self._cmd(variant, "configure", "export-credentials", "--format", "env-no-export"),
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
            stdin=subprocess.DEVNULL,
        ).stdout
        for line in out.splitlines():
            k, _, v = line.partition("=")
            if k.startswith("AWS_") and v:
                env[k] = v
        region = subprocess.run(
            self._cmd(variant, "configure", "get", "region"),
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        ).stdout.strip()
        if region:
            env["AWS_REGION"] = env["AWS_DEFAULT_REGION"] = region
        return env


class AwsElevatedTool(AwsTool):
    """Write-capable AWS credentials, granted for one run only."""

    kind = "aws-elevated"
    description = "write access, one run only; ask only when really needed"
    elevated = True

    def describe(self) -> str:
        return f"aws-elevated:<profile> ({self.description})"
