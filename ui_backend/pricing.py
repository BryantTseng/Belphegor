"""OpenRouter pricing helpers for the Belphegor Web UI."""

from __future__ import annotations

import json
import time
from typing import Any

from providers import (
    _count_pricing_models,
    _load_openrouter_pricing,
    _lookup_model_rates,
    _pricing_cache_path,
    _pricing_cache_ttl,
    parse_model_list,
)


def get_pricing_overview(env: dict[str, str], settings: dict[str, str]) -> dict[str, Any]:
    """Return cached OpenRouter pricing info and per-1M rates for configured models."""
    table = _load_openrouter_pricing(env)
    cache_file = _pricing_cache_path(env)
    cache_age_sec: int | None = None
    cache_fetched_at: int | None = None
    if cache_file.is_file():
        fetched_at: float | None = None
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            raw_fetched_at = float(cached.get("fetched_at") or 0.0)
            if raw_fetched_at > 0:
                fetched_at = raw_fetched_at
        except (OSError, ValueError, TypeError):
            fetched_at = None
        if fetched_at is None:
            try:
                fetched_at = cache_file.stat().st_mtime
            except OSError:
                fetched_at = None
        if fetched_at is not None:
            cache_fetched_at = int(fetched_at)
            cache_age_sec = max(0, int(time.time() - fetched_at))

    ttl = _pricing_cache_ttl(env)
    cache_stale = cache_age_sec is not None and cache_age_sec >= ttl

    model_fields = (
        "BELPHEGOR_OPENCODE_MODEL",
        "BELPHEGOR_WORKER_MODEL",
        "BELPHEGOR_REVIEWER_MODEL",
        "BELPHEGOR_ORCHESTRATOR_MODEL",
        "BELPHEGOR_AUDITOR_MODEL",
        "BELPHEGOR_AGY_MODEL",
        "BELPHEGOR_CLAUDE_MODEL",
    )
    configured: dict[str, list[dict[str, Any]]] = {}
    for field in model_fields:
        items: list[dict[str, Any]] = []
        for model_name in parse_model_list(settings.get(field)):
            rates = _lookup_model_rates(model_name, table)
            items.append(
                {
                    "model": model_name,
                    "input_per_m": round(rates[0] * 1_000_000, 4) if rates else None,
                    "output_per_m": round(rates[1] * 1_000_000, 4) if rates else None,
                    "cache_read_per_m": round(rates[2] * 1_000_000, 4) if rates else None,
                }
            )
        configured[field] = items

    return {
        "cached_models_count": _count_pricing_models(table),
        "cache_age_sec": cache_age_sec,
        "cache_fetched_at": cache_fetched_at,
        "cache_stale": cache_stale,
        "configured": configured,
    }


def list_pricing_models(env: dict[str, str], query: str = "", limit: int = 2000) -> list[dict[str, Any]]:
    """Return searchable OpenRouter models with per-1M USD rates."""
    table = _load_openrouter_pricing(env)
    q = query.strip().lower()
    out: list[dict[str, Any]] = []
    for model_id in sorted(table):
        if "/" not in model_id:
            continue
        if q and q not in model_id:
            continue
        r = table[model_id]
        out.append(
            {
                "id": model_id,
                "openrouter_id": f"openrouter/{model_id}",
                "input_per_m": round(r[0] * 1_000_000, 4),
                "output_per_m": round(r[1] * 1_000_000, 4),
            }
        )
        if len(out) >= limit:
            break
    return out
