"""Signed report links plus on-disk report persistence."""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def sign_report(secret: str, task_id: str, comment_id: str) -> str:
    """Return an HMAC-SHA256 signature for a task report URL."""
    msg = f"report|{task_id}|{comment_id}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def verify_report_sig(secret: str, task_id: str, comment_id: str, sig: str) -> bool:
    """Constant-time verification of a report URL signature."""
    expected = sign_report(secret, task_id, comment_id)
    return hmac.compare_digest(sig or "", expected)


def report_link(base_url: str, secret: str, task_id: str, comment_id: str) -> str:
    """Build a signed ``/report?...`` URL."""
    q = urllib.parse.urlencode(
        {
            "t": task_id,
            "c": comment_id,
            "s": sign_report(secret, task_id, comment_id),
        }
    )
    return f"{base_url.rstrip('/')}/report?{q}"


def save_report(reports_dir: Path, report: dict[str, Any]) -> Path:
    """Persist a structured report JSON file for ``task_id`` + ``comment_id``."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    task_id = str(report["task_id"])
    comment_id = str(report["comment_id"])
    payload = {
        **report,
        "saved_at": report.get("saved_at") or datetime.now(timezone.utc).isoformat(),
    }
    path = reports_dir / f"{task_id}_{comment_id}.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    latest = reports_dir / f"{task_id}_latest.json"
    latest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def load_report(reports_dir: Path, task_id: str, comment_id: str = "") -> dict[str, Any] | None:
    """Load a saved report JSON by ``task_id`` and optional ``comment_id``.

    A specific ``comment_id`` never falls back to ``{task_id}_latest.json``: an
    exact link to a missing/pruned report must 404 instead of silently showing
    a different report. The latest fallback is only for links without a
    comment id.
    """
    if not reports_dir.exists():
        return None
    if comment_id:
        candidates = [reports_dir / f"{task_id}_{comment_id}.json"]
    else:
        candidates = [reports_dir / f"{task_id}_latest.json"]
    for p in candidates:
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
    return None
