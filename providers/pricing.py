"""Model pricing lookup and USD cost estimation for agent usage summaries.

Talks to OpenRouter's public `/models` endpoint with a 6-hour disk + in-memory
cache, merges optional `BELPHEGOR_MODEL_PRICING` overrides, and renders the compact
`💰 Estimated Cost` block used in audit dossiers and card comments.

This module deliberately imports nothing from `providers` at runtime (only
`TYPE_CHECKING` annotations) so `providers/__init__.py` can import and re-export
it without creating a cycle.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import ssl
import threading
import time
from typing import TYPE_CHECKING, Callable
import urllib.request

if TYPE_CHECKING:
    from providers import ModelUsage, UsageSummary

log = logging.getLogger("bridge.providers")

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
PRICING_CACHE_TTL = 6 * 3600  # 6 hours
_DATE_SUFFIX_RE = re.compile(r"-20\d{6}$")
_EFFORT_SUFFIX_RE = re.compile(r"-(?:minimal|low|medium|high|max)$")
_pricing_lock = threading.Lock()
_pricing_mem_cache: tuple[float, dict[str, tuple[float, float, float, float]]] | None = None


def _env_get(src: dict[str, str], canonical: str, legacy: str, default: str = "") -> str:
    """Read a canonical ``BELPHEGOR_*`` value, falling back to ``KB_*`` for raw os.environ."""
    value = src.get(canonical)
    if value is None and src is os.environ:
        value = os.environ.get(legacy)
    return default if value is None else value


def _pricing_cache_ttl(env: dict[str, str] | None = None) -> int:
    """Return the pricing cache TTL, falling back safely on empty/invalid/negative values."""
    src = env if env is not None else os.environ
    raw = str(_env_get(src, "BELPHEGOR_PRICING_CACHE_TTL", "KB_PRICING_CACHE_TTL", "") or "").strip()
    try:
        ttl = int(raw)
    except (TypeError, ValueError):
        return PRICING_CACHE_TTL
    return ttl if ttl >= 0 else PRICING_CACHE_TTL


def _pricing_cache_path(env: dict[str, str] | None = None) -> Path:
    src = env if env is not None else os.environ
    state_root = Path(_env_get(src, "BELPHEGOR_STATE_ROOT", "KB_STATE_ROOT", "~/.local/share/belphegor")).expanduser()
    return state_root / "openrouter-pricing-cache.json"


def _parse_openrouter_models(payload: dict) -> dict[str, tuple[float, float, float, float]]:
    """Extract per-token USD rates `(in, out, cache_read, cache_write)` from OpenRouter's /models JSON."""
    rates: dict[str, tuple[float, float, float, float]] = {}
    for m in payload.get("data") or []:
        mid = str(m.get("id") or "").strip().lower()
        if not mid or ":" in mid:  # skip :batch, :free, :nitro, etc.
            continue
        p = m.get("pricing") or {}
        try:
            r_in = float(p.get("prompt") or 0.0)
            r_out = float(p.get("completion") or 0.0)
            r_cr = float(p.get("input_cache_read") or 0.0)
            r_cw = float(p.get("input_cache_write") or 0.0)
        except (TypeError, ValueError):
            continue
        if r_in < 0 or r_out < 0:
            continue
        tuple_val = (r_in, r_out, r_cr, r_cw)
        rates[mid] = tuple_val
        if "/" in mid:
            slug = mid.split("/", 1)[1]
            rates.setdefault(slug, tuple_val)
    return rates


def _count_pricing_models(table: dict[str, tuple[float, float, float, float]]) -> int:
    """Count unique canonical model ids, excluding bare-slug aliases of canonical ids."""
    canonical = {k for k in table if "/" in k}
    aliases = {k.split("/", 1)[1] for k in canonical}
    return len(canonical) + sum(1 for k in table if "/" not in k and k not in aliases)


def _load_openrouter_pricing(
    env: dict[str, str] | None = None,
    *,
    now: float | None = None,
    fetcher: Callable[[str], dict] | None = None,
) -> dict[str, tuple[float, float, float, float]]:
    """Load OpenRouter per-token USD pricing with a 6-hour disk + in-memory cache."""
    global _pricing_mem_cache
    src = env if env is not None else os.environ
    ttl = _pricing_cache_ttl(src)
    raw_url = (_env_get(src, "BELPHEGOR_PRICING_URL", "KB_PRICING_URL") or OPENROUTER_MODELS_URL).strip()
    url = "" if raw_url.lower() in ("off", "none", "disabled") else raw_url
    ts_now = time.time() if now is None else now
    cache_file = _pricing_cache_path(src)

    with _pricing_lock:
        if fetcher is None and _pricing_mem_cache is not None and (ts_now - _pricing_mem_cache[0]) < ttl:
            return _pricing_mem_cache[1]

        stale: dict[str, tuple[float, float, float, float]] | None = None
        if cache_file.is_file():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                fetched_at = float(cached.get("fetched_at") or 0.0)
                raw_models = cached.get("models") or {}
                parsed = {
                    k: (float(v[0]), float(v[1]), float(v[2]), float(v[3]))
                    for k, v in raw_models.items()
                    if isinstance(v, list) and len(v) == 4
                }
                if parsed:
                    stale = parsed
                    if (ts_now - fetched_at) < ttl:
                        if fetcher is None:
                            _pricing_mem_cache = (fetched_at, parsed)
                        return parsed
            except Exception:
                log.warning("could not read pricing cache %s", cache_file, exc_info=True)

        if not url:
            return stale or {}

        try:
            if fetcher is not None:
                payload = fetcher(url)
            else:
                ctx = ssl.create_default_context(cafile=src.get("SSL_CERT_FILE") or None)
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "belphegor/1.0", "Accept": "application/json"},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                    payload = json.loads(resp.read())
            fresh = _parse_openrouter_models(payload)
            if fresh:
                try:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cache_file.with_suffix(".json.tmp")
                    tmp.write_text(
                        json.dumps({"fetched_at": ts_now, "models": {k: list(v) for k, v in fresh.items()}}),
                        encoding="utf-8",
                    )
                    tmp.replace(cache_file)
                except Exception:
                    log.warning("could not write pricing cache %s", cache_file, exc_info=True)
                if fetcher is None:
                    _pricing_mem_cache = (ts_now, fresh)
                return fresh
        except Exception as e:
            log.warning("fetching OpenRouter pricing failed (%s); using cached data if available", e)

        return stale or {}


def _load_pricing_table(
    env: dict[str, str] | None = None,
    *,
    now: float | None = None,
    fetcher: Callable[[str], dict] | None = None,
) -> dict[str, tuple[float, float, float, float]]:
    """Return per-token USD rates from OpenRouter (6h cache) merged with `BELPHEGOR_MODEL_PRICING` overrides."""
    table = dict(_load_openrouter_pricing(env, now=now, fetcher=fetcher))
    raw = _env_get(env if env is not None else os.environ, "BELPHEGOR_MODEL_PRICING", "KB_MODEL_PRICING", "").strip()
    if raw:
        try:
            overrides = json.loads(raw)
            if isinstance(overrides, dict):
                for k, v in overrides.items():
                    if isinstance(v, (list, tuple)) and len(v) >= 2:
                        # BELPHEGOR_MODEL_PRICING values are USD per 1M tokens for human ergonomics.
                        inp = float(v[0]) / 1_000_000.0
                        out = float(v[1]) / 1_000_000.0
                        cr = (float(v[2]) / 1_000_000.0) if len(v) >= 3 else inp * 0.1
                        cw = (float(v[3]) / 1_000_000.0) if len(v) >= 4 else 0.0
                        table[str(k).strip().lower()] = (inp, out, cr, cw)
        except Exception:
            pass
    return table


def _lookup_model_rates(
    model_name: str, table: dict[str, tuple[float, float, float, float]]
) -> tuple[float, float, float, float] | None:
    if not model_name or not table:
        return None
    m = model_name.strip().lower()
    norm_index: dict[str, tuple[float, float, float, float]] = {}
    for k, v in table.items():
        norm_index[k] = v
        norm_index.setdefault(k.replace(".", "-"), v)

    candidates = [m]
    if "/" in m:
        candidates.append(m.split("/", 1)[1])
    for base in list(candidates):
        stripped_date = _DATE_SUFFIX_RE.sub("", base)
        stripped_effort = _EFFORT_SUFFIX_RE.sub("", stripped_date)
        for c in (stripped_date, stripped_effort):
            if c and c not in candidates:
                candidates.append(c)

    for c in candidates:
        for variant in (c, c.replace(".", "-")):
            if variant in norm_index:
                return norm_index[variant]

    # Longest boundary-aligned prefix match (e.g. `gemini-4-hydrogen-medium` -> `gemini-4-hydrogen`)
    for c in candidates:
        cn = c.replace(".", "-")
        for key in sorted(norm_index, key=len, reverse=True):
            if cn.startswith(key + "-"):
                return norm_index[key]
    return None


def estimate_model_cost_usd(
    usage: ModelUsage,
    env: dict[str, str] | None = None,
    *,
    now: float | None = None,
    fetcher: Callable[[str], dict] | None = None,
) -> float | None:
    """Return reported USD cost if present, else estimate from OpenRouter (6h cache) / overrides."""
    if usage.reported_cost_usd is not None:
        return usage.reported_cost_usd
    if not (usage.input_tokens or usage.output_tokens or usage.cache_read_tokens or usage.cache_write_tokens):
        return 0.0
    table = _load_pricing_table(env, now=now, fetcher=fetcher)
    rates = _lookup_model_rates(usage.model, table)
    if rates is None:
        return None
    r_in, r_out, r_cr, r_cw = rates
    return (
        usage.input_tokens * r_in
        + usage.output_tokens * r_out
        + usage.cache_read_tokens * r_cr
        + usage.cache_write_tokens * r_cw
    )


def format_usage_summary(summary: UsageSummary, env: dict[str, str] | None = None) -> str:
    """Render a compact markdown cost & token summary for audit dossiers and comments."""
    all_rows = [(False, u) for u in summary.models] + [(True, u) for u in summary.subagent_models]
    if not all_rows and summary.primary_cost_usd is None:
        return ""

    cost = summary.primary_cost_usd
    if cost is not None:
        prefix = "" if summary.reported_cost_usd is not None else "~"
        cost_str = f"**{prefix}${cost:.4f}**" if cost < 0.10 else f"**{prefix}${cost:.2f}**"
    else:
        cost_str = "**unknown**"
    note = f" _{summary.cost_note}_" if summary.cost_note else ""

    tot_in = sum(u.input_tokens for _, u in all_rows)
    tot_cr = sum(u.cache_read_tokens for _, u in all_rows)
    tot_cw = sum(u.cache_write_tokens for _, u in all_rows)
    tot_out = sum(u.output_tokens for _, u in all_rows)

    tok_parts = [f"{tot_in:,} in"]
    if tot_cr:
        tok_parts.append(f"{tot_cr:,} cache-read")
    if tot_cw:
        tok_parts.append(f"{tot_cw:,} cache-write")
    tok_parts.append(f"{tot_out:,} out")

    lines = [f"💰 **Estimated Cost:** {cost_str} ({', '.join(tok_parts)}){note}"]
    for is_sub, u in all_rows:
        tag = f"subagent `{u.model}`" if is_sub else f"`{u.model}`"
        mc = estimate_model_cost_usd(u, env=env)
        mc_str = f" (~${mc:.4f})" if mc is not None else ""
        u_parts = [f"{u.input_tokens:,} in"]
        if u.cache_read_tokens:
            u_parts.append(f"{u.cache_read_tokens:,} cache-read")
        if u.cache_write_tokens:
            u_parts.append(f"{u.cache_write_tokens:,} cache-write")
        u_parts.append(f"{u.output_tokens:,} out")
        lines.append(f"- {tag}: {', '.join(u_parts)}{mc_str}")
    return "\n".join(lines)
