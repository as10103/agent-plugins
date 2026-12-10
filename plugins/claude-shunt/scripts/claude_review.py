#!/usr/bin/env python3
"""Quota-governed, dynamic-model single-shot Claude reviewer for claude-shunt.

Invoked on demand (only after explicit user approval) from Gemini/Orchestrator
sessions via `agy --print`. Never hardcodes model versions or codenames:
discovers available models live from `agy --output-format json models`, caches
the catalog with a 24h TTL, auto-invalidates on unknown-model errors, gates all
calls against `agy usage --json`, scrubs credentials before disk/process I/O,
and appends metadata-only receipts to `usage_ledger.jsonl`.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

DEFAULT_TIMEOUT_SEC = 240
DEFAULT_RESERVE_PCT = 10.0
DEFAULT_LOW_QUOTA_PCT = 25.0
DEFAULT_Behind_PACE_THRESHOLD = -0.10
DEFAULT_MAX_PACKET_BYTES = 100_000
DEFAULT_CACHE_TTL_SEC = 86_400
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

ALLOWED_MEDIA_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf"}
EXCLUDED_MODEL_SUBSTRINGS = (
    "orchestrator",
    "embedding",
    "imagen",
    "veo",
    "tts",
    "whisper",
)
EFFORT_SUFFIXES = ("xhigh", "high", "medium", "low", "none", "max")
TIER_ORDER = ("fast", "standard", "deep", "max")

MODE_DEFAULT_TIER = {
    "code-audit": "standard",
    "ui-critique": "standard",
    "arch-simplify": "deep",
    "tie-breaker": "deep",
}

MODE_RUBRICS = {
    "arch-simplify": (
        "MODE: Pre-Implementation Architectural Simplification.\n"
        "Review ONLY what is provided below. Hunt for subsystems, abstractions, or state that can be removed "
        "or collapsed without losing correctness. Cite exact file paths, sections, or line ranges. "
        "Keep findings concrete, terse, and prioritized (Blocker / Cut / Keep). Omit generic praise."
    ),
    "ui-critique": (
        "MODE: UI/UX & Visual Critique.\n"
        "Inspect the provided specification/context and any attached screenshots or mockups. "
        "Identify hierarchy, contrast, density, spacing, state-visibility, and workflow friction defects. "
        "Give concrete, prioritized fixes without rewriting unrelated parts. Omit generic praise."
    ),
    "tie-breaker": (
        "MODE: Contested Architectural Tie-Breaker.\n"
        "Two engineering positions are presented below. Evaluate both rigorously against stated invariants, "
        "failure modes, maintenance cost, and simplicity. Pick a clear winner (or strict minimal hybrid) "
        "with concrete reasoning. Do not hedge or invent unstated requirements."
    ),
    "code-audit": (
        "MODE: Single-Shot Code & Diff Audit.\n"
        "Audit the provided diff/code slice strictly for logic bugs, concurrency/state races, boundary errors, "
        "security/secret leaks, and missing edge-case tests. Cite exact file:line locations from the packet "
        "and provide concise failure traces. Omit style nits and praise."
    ),
}

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "Discord webhook URL",
        re.compile(r"https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\S+", re.IGNORECASE),
    ),
    (
        "PEM private key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    (
        "API secret key (sk-*)",
        re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "GitHub personal access token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    (
        "Google API key (AIza*)",
        re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    ),
    (
        "Slack token (xox*)",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b"),
    ),
    (
        "Authorization Bearer token",
        re.compile(r"\bauthorization\s*:\s*bearer\s+[A-Za-z0-9._~+/=-]{24,}", re.IGNORECASE),
    ),
]

STALE_MODEL_RE = re.compile(
    r"(?:unknown model|invalid model selection|not recognized as a known model|model .*? not found|model .*? does not exist|model .*? not supported)",
    re.IGNORECASE,
)

RUNTIME_QUOTA_RE = re.compile(
    r"(?:quota|rate limit|weekly limit|5-hour limit|usage limit|capacity exhausted|limit reached)",
    re.IGNORECASE,
)

LIGHT_CLASS_TOKENS = {"haiku", "lite", "flash", "mini", "nano"}
BALANCED_CLASS_TOKENS = {"sonnet", "standard", "pro"}
FLAGSHIP_CLASS_TOKENS = {"opus", "ultra", "premier", "flagship"}


@dataclass(frozen=True)
class ModelEntry:
    id: str
    label: str


@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    cli_effort: str | None = None

    def display(self) -> str:
        if self.cli_effort:
            return f"{self.model_id} (effort={self.cli_effort})"
        return self.model_id


@dataclass
class FamilyGroup:
    family_id: str
    provider: str
    capability_class: int | None
    version_key: tuple[tuple[int, ...], tuple[int, ...]]
    advertised_index: int
    variants_by_effort: dict[str, str]
    has_baked_effort: bool


@dataclass(frozen=True)
class QuotaSnapshot:
    status: str  # "ok" | "unknown"
    weekly_remaining: float | None
    five_hour_remaining: float | None
    five_hour_disabled: bool
    reset_time: str | None
    window_remaining: float | None
    pace_delta: float | None
    error_detail: str | None = None


@dataclass(frozen=True)
class GovernorDecision:
    action: str  # "run_claude" | "run_fallback" | "block"
    reason: str
    requested_tier: str
    effective_tier: str
    spec: ModelSpec | None
    used_fallback: bool
    downgraded_from: str | None = None


def resolve_agy_binary() -> str:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "agy"
    if candidate.exists():
        return str(candidate)
    return "agy"


def default_data_dir() -> Path:
    for env_key in ("CLAUDE_SHUNT_DATA_DIR", "PLUGIN_DATA"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return Path(val).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
    return base / "claude-shunt"


def default_save_dir() -> Path:
    val = os.environ.get("CLAUDE_SHUNT_PACKET_DIR", "").strip()
    if val:
        return Path(val).expanduser()
    return Path(tempfile.gettempdir())


def _extract_json_payload(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def parse_models_text(text: str) -> list[ModelEntry]:
    entries: list[ModelEntry] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "\t" in line:
            parts = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
        model_id = parts[0].strip()
        label = parts[1].strip() if len(parts) > 1 else model_id
        if "-" not in model_id:
            continue
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{2,}", model_id):
            continue
        if not re.search(r"[a-zA-Z]", model_id):
            continue
        if model_id not in seen:
            seen.add(model_id)
            entries.append(ModelEntry(id=model_id, label=label))
    return entries


def parse_models_command_output(stdout: str) -> list[ModelEntry]:
    payload = _extract_json_payload(stdout)
    if payload:
        cmd_obj = payload.get("command")
        data_obj = cmd_obj.get("data") if isinstance(cmd_obj, dict) else None
        cmd_models = data_obj.get("models") if isinstance(data_obj, dict) else None
        if isinstance(cmd_models, list):
            entries: list[ModelEntry] = []
            seen: set[str] = set()
            for item in cmd_models:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or "").strip()
                label = str(item.get("label") or mid).strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    entries.append(ModelEntry(id=mid, label=label))
            if entries:
                return entries
        resp = payload.get("response")
        if isinstance(resp, str) and resp.strip():
            parsed = parse_models_text(resp)
            if parsed:
                return parsed
    return parse_models_text(stdout)


def default_models_fetcher(agy_bin: str) -> list[ModelEntry]:
    proc = subprocess.run(
        [agy_bin, "--output-format", "json", "models"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"agy models failed ({proc.returncode})")
    entries = parse_models_command_output(proc.stdout)
    if not entries:
        raise RuntimeError("agy models returned zero usable models")
    return entries


def default_usage_fetcher(agy_bin: str) -> dict[str, Any]:
    proc = subprocess.run(
        [agy_bin, "usage", "--json"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"agy usage failed ({proc.returncode})")
    payload = _extract_json_payload(proc.stdout)
    if not payload:
        raise RuntimeError("agy usage --json returned non-JSON output")
    return payload


def write_text_atomic_0600(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def _advisory_lock(lock_path: Path) -> Iterator[None]:
    """Best-effort flock guard; fails open on read-only paths so tests never break."""
    fd: int | None = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = None
    try:
        yield
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def load_model_catalog(
    agy_bin: str,
    data_dir: Path,
    now_ts: float,
    force_refresh: bool = False,
    ttl_sec: int = DEFAULT_CACHE_TTL_SEC,
    models_fetcher: Callable[[str], list[ModelEntry]] | None = None,
) -> tuple[list[ModelEntry], bool, float | None]:
    """Return (entries, used_cache, fetched_at). Falls back to stale cache if live discovery fails."""
    cache_file = data_dir / "model_catalog_cache.json"
    stale_entries: list[ModelEntry] = []
    stale_fetched_at: float | None = None

    if cache_file.exists():
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            fetched_at = float(raw.get("fetched_at", 0))
            cached_items = raw.get("models", [])
            parsed = [
                ModelEntry(id=str(m["id"]), label=str(m.get("label") or m["id"]))
                for m in cached_items
                if isinstance(m, dict) and m.get("id")
            ]
            if parsed and math.isfinite(fetched_at):
                stale_entries = parsed
                stale_fetched_at = fetched_at
                if not force_refresh and (now_ts - fetched_at) < ttl_sec:
                    return parsed, True, fetched_at
        except Exception:
            pass

    fetcher = models_fetcher or default_models_fetcher
    try:
        live = fetcher(agy_bin)
        if live:
            try:
                with _advisory_lock(data_dir / ".catalog.lock"):
                    # Do not let a slower fetch overwrite a fresher cache published concurrently
                    if cache_file.exists():
                        try:
                            cur_raw = json.loads(cache_file.read_text(encoding="utf-8"))
                            cur_ts = float(cur_raw.get("fetched_at", -1))
                            cur_items = cur_raw.get("models", [])
                            cur_parsed = [
                                ModelEntry(id=str(m["id"]), label=str(m.get("label") or m["id"]))
                                for m in cur_items
                                if isinstance(m, dict) and m.get("id")
                            ]
                            if cur_parsed and math.isfinite(cur_ts) and (
                                cur_ts > now_ts or (not force_refresh and (now_ts - cur_ts) < ttl_sec)
                            ):
                                return cur_parsed, True, cur_ts
                        except Exception:
                            pass
                    payload = {
                        "fetched_at": now_ts,
                        "models": [{"id": e.id, "label": e.label} for e in live],
                    }
                    write_text_atomic_0600(cache_file, json.dumps(payload, indent=2) + "\n")
            except OSError:
                pass
            return live, False, now_ts
    except Exception as exc:
        if stale_entries:
            return stale_entries, True, stale_fetched_at
        raise RuntimeError(f"Model discovery failed: {exc}") from exc

    if stale_entries:
        return stale_entries, True, stale_fetched_at
    raise RuntimeError("No models discovered from agy models")


def invalidate_model_cache(data_dir: Path, expected_fetched_at: float | None = None) -> None:
    cache_file = data_dir / "model_catalog_cache.json"
    try:
        with _advisory_lock(data_dir / ".catalog.lock"):
            if not cache_file.exists():
                return
            if expected_fetched_at is not None:
                try:
                    raw = json.loads(cache_file.read_text(encoding="utf-8"))
                    cur_ts = float(raw.get("fetched_at", -1))
                    if abs(cur_ts - expected_fetched_at) > 1e-6:
                        # Another process already published a newer catalog; keep it.
                        return
                except Exception:
                    pass
            cache_file.unlink()
    except OSError:
        pass


def _extract_version_key(family_id: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
    nums = re.findall(r"\d+", family_id)
    short_nums = tuple(int(n) for n in nums if len(n) < 4)
    long_nums = tuple(int(n) for n in nums if len(n) >= 4)
    return (short_nums or (0,), long_nums)


def _split_family_and_effort(model_id: str) -> tuple[str, str]:
    lower = model_id.lower()
    for suffix in EFFORT_SUFFIXES:
        token = f"-{suffix}"
        if lower.endswith(token) and len(model_id) > len(token):
            return model_id[: -len(token)], suffix
    return model_id, ""


def _classify_capability(family_id: str, provider: str) -> int | None:
    tokens = set(re.split(r"[-_.\s]+", family_id.lower()))
    if tokens & FLAGSHIP_CLASS_TOKENS:
        return 3
    if tokens & LIGHT_CLASS_TOKENS:
        return 1
    if provider == "claude" and (tokens & BALANCED_CLASS_TOKENS):
        return 2
    if provider == "gemini" and ("pro" in tokens or "standard" in tokens):
        return 2
    return None


def _group_families(entries: list[ModelEntry]) -> list[FamilyGroup]:
    groups_by_key: dict[tuple[str, str], FamilyGroup] = {}
    ordered: list[FamilyGroup] = []

    for idx, entry in enumerate(entries):
        mid = entry.id.strip()
        lower = mid.lower()
        label_lower = entry.label.lower()
        if any(sub in lower for sub in EXCLUDED_MODEL_SUBSTRINGS):
            continue

        if lower.startswith("claude") or "claude" in label_lower:
            provider = "claude"
        elif lower.startswith("gemini") or "gemini" in label_lower:
            provider = "gemini"
        else:
            provider = "other"

        family_id, effort = _split_family_and_effort(mid)
        key = (provider, family_id.lower())
        if key not in groups_by_key:
            grp = FamilyGroup(
                family_id=family_id,
                provider=provider,
                capability_class=_classify_capability(family_id, provider),
                version_key=_extract_version_key(family_id),
                advertised_index=idx,
                variants_by_effort={},
                has_baked_effort=False,
            )
            groups_by_key[key] = grp
            ordered.append(grp)
        grp = groups_by_key[key]
        if effort not in grp.variants_by_effort:
            grp.variants_by_effort[effort] = mid
        if effort:
            grp.has_baked_effort = True

    return ordered


def _pick_variant(
    family: FamilyGroup,
    preferred_efforts: list[str],
    cli_effort: str,
) -> ModelSpec:
    for eff in preferred_efforts:
        if eff in family.variants_by_effort:
            mid = family.variants_by_effort[eff]
            return ModelSpec(model_id=mid, cli_effort=None if eff else cli_effort)
    if "" in family.variants_by_effort:
        return ModelSpec(model_id=family.variants_by_effort[""], cli_effort=cli_effort)
    any_mid = next(iter(family.variants_by_effort.values()))
    return ModelSpec(model_id=any_mid, cli_effort=None)


def resolve_claude_ladder(
    entries: list[ModelEntry],
    tier_overrides: dict[str, str] | None = None,
) -> dict[str, ModelSpec]:
    families = [g for g in _group_families(entries) if g.provider == "claude"]
    if not families:
        raise RuntimeError("No Claude models found in agy models catalog")

    max_short_ver = max(g.version_key[0] for g in families)
    class3 = [g for g in families if g.capability_class == 3]
    class2 = [g for g in families if g.capability_class == 2]
    class1 = [g for g in families if g.capability_class == 1]
    unclassified = [g for g in families if g.capability_class is None]

    # If a completely new generation arrived with renamed non-legacy family names,
    # prioritize the newest generation ordered by agy's advertised priority.
    known_max_ver = max([g.version_key[0] for g in (class3 + class2)], default=())
    newest_unclassified = [g for g in unclassified if g.version_key[0] == max_short_ver]

    flagship: FamilyGroup | None = None
    workhorse: FamilyGroup | None = None

    if newest_unclassified and max_short_ver > known_max_ver:
        gen_sorted = sorted(newest_unclassified, key=lambda g: (-g.version_key[1][0] if g.version_key[1] else 0, g.advertised_index))
        flagship = gen_sorted[0]
        workhorse = gen_sorted[1] if len(gen_sorted) > 1 else gen_sorted[0]
    else:
        if class3:
            flagship = max(class3, key=lambda g: (g.version_key, -g.advertised_index))
        if class2:
            workhorse = max(class2, key=lambda g: (g.version_key, -g.advertised_index))

        if flagship is None or workhorse is None:
            ranked = sorted(
                [g for g in families if g.capability_class != 1] or families,
                key=lambda g: (g.version_key, -g.advertised_index),
                reverse=True,
            )
            if flagship is None:
                flagship = ranked[0]
            if workhorse is None:
                workhorse = ranked[1] if len(ranked) > 1 else ranked[0]

    # Build fast/standard/deep/max from resolved flagship & workhorse families
    if flagship.family_id.lower() != workhorse.family_id.lower():
        fast_spec = _pick_variant(workhorse, ["low", "none", "medium", "high", "xhigh", "max"], "low")
        # If workhorse has no low/none variant and a lightweight class-1 model is at the same or newer gen, prefer it for fast
        if (
            not workhorse.variants_by_effort.get("low")
            and not workhorse.variants_by_effort.get("none")
            and workhorse.has_baked_effort
            and class1
        ):
            light = max(class1, key=lambda g: (g.version_key, -g.advertised_index))
            if light.version_key[0] >= workhorse.version_key[0]:
                fast_spec = _pick_variant(light, ["low", "medium", "high", "none"], "low")
        standard_spec = _pick_variant(workhorse, ["medium", "low", "high", "xhigh", "max"], "medium")
        deep_spec = _pick_variant(flagship, ["medium", "high", "low", "xhigh", "max"], "medium")
        max_spec = _pick_variant(flagship, ["max", "xhigh", "high", "medium", "low"], "high")
    else:
        # Single Claude family available: spread tiers across effort levels
        fast_spec = _pick_variant(flagship, ["low", "none", "medium", "high", "xhigh", "max"], "low")
        standard_spec = _pick_variant(flagship, ["medium", "low", "high", "xhigh", "max"], "medium")
        deep_spec = _pick_variant(flagship, ["high", "medium", "xhigh", "max", "low"], "high")
        max_spec = _pick_variant(flagship, ["max", "xhigh", "high", "medium", "low"], "high")

    ladder: dict[str, ModelSpec] = {
        "fast": fast_spec,
        "standard": standard_spec,
        "deep": deep_spec,
        "max": max_spec,
    }

    if tier_overrides:
        for tier_name, override_id in tier_overrides.items():
            if tier_name in ladder and isinstance(override_id, str) and override_id.strip():
                if "claude" not in override_id.lower():
                    raise ValueError(f"CLAUDE_REVIEW_TIER_MAP[{tier_name!r}] must specify a Claude model (got {override_id})")
                ladder[tier_name] = ModelSpec(model_id=override_id.strip(), cli_effort=None)

    return ladder


def resolve_gemini_fallback(
    entries: list[ModelEntry],
    explicit_fallback: str | None = None,
) -> ModelSpec:
    override = explicit_fallback.strip() if explicit_fallback and explicit_fallback.strip() else ""
    if not override:
        override = os.environ.get("CLAUDE_REVIEW_FALLBACK_MODEL", "").strip()
    if override:
        if "claude" in override.lower():
            raise ValueError(f"--fallback-model must select a non-Claude model (got {override})")
        return ModelSpec(model_id=override, cli_effort=None)

    gemini_families = [g for g in _group_families(entries) if g.provider == "gemini"]
    if not gemini_families:
        raise RuntimeError("No Gemini fallback models found in agy models catalog")

    frontier = [g for g in gemini_families if g.capability_class != 1]
    pool = frontier or gemini_families
    best_family = max(pool, key=lambda g: (g.version_key, -g.advertised_index))
    return _pick_variant(best_family, ["xhigh", "max", "high", "medium", "low", "none"], "xhigh")


def parse_usage_snapshot(payload: dict[str, Any], now_dt: datetime) -> QuotaSnapshot:
    try:
        cmd_obj = payload.get("command")
        data_obj = cmd_obj.get("data") if isinstance(cmd_obj, dict) else None
        groups = data_obj.get("groups") if isinstance(data_obj, dict) else None
        if not isinstance(groups, list):
            raise ValueError("missing groups")

        claude_group = None
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            name = str(grp.get("name") or "").lower()
            buckets = grp.get("buckets") or []
            bucket_ids = {str(b.get("id") or "").lower() for b in buckets if isinstance(b, dict)}
            if "claude" in name or "3p-weekly" in bucket_ids:
                claude_group = grp
                break

        if claude_group is None:
            raise ValueError("Claude quota group not found")

        buckets = claude_group.get("buckets") or []
        weekly_bucket = next(
            (b for b in buckets if isinstance(b, dict) and (b.get("window") == "weekly" or b.get("id") == "3p-weekly")),
            None,
        )
        five_h_bucket = next(
            (b for b in buckets if isinstance(b, dict) and (b.get("window") == "5h" or b.get("id") == "3p-5h")),
            None,
        )

        if weekly_bucket is None or weekly_bucket.get("remaining_fraction") is None:
            raise ValueError("weekly quota bucket missing remaining_fraction")

        weekly_rem = float(weekly_bucket["remaining_fraction"])
        if not math.isfinite(weekly_rem):
            raise ValueError("weekly remaining_fraction is not finite")
        weekly_rem = max(0.0, min(1.0, weekly_rem))

        five_h_disabled = True
        five_h_rem: float | None = None
        if isinstance(five_h_bucket, dict):
            five_h_disabled = bool(five_h_bucket.get("disabled", False))
            if not five_h_disabled and five_h_bucket.get("remaining_fraction") is not None:
                try:
                    val = float(five_h_bucket["remaining_fraction"])
                    if math.isfinite(val):
                        five_h_rem = max(0.0, min(1.0, val))
                except (ValueError, TypeError):
                    five_h_rem = None

        reset_raw = str(weekly_bucket.get("reset_time") or "").strip()
        window_rem: float | None = None
        pace_delta: float | None = None
        if reset_raw:
            try:
                reset_dt = datetime.fromisoformat(reset_raw.replace("Z", "+00:00"))
                if reset_dt.tzinfo is None:
                    reset_dt = reset_dt.replace(tzinfo=timezone.utc)
                seconds_left = max(0.0, (reset_dt - now_dt).total_seconds())
                window_rem = min(1.0, max(0.0, seconds_left / (7.0 * 86400.0)))
                pace_delta = weekly_rem - window_rem
            except ValueError:
                reset_raw = reset_raw or None

        return QuotaSnapshot(
            status="ok",
            weekly_remaining=weekly_rem,
            five_hour_remaining=five_h_rem,
            five_hour_disabled=five_h_disabled,
            reset_time=reset_raw or None,
            window_remaining=window_rem,
            pace_delta=pace_delta,
        )
    except Exception as exc:
        return QuotaSnapshot(
            status="unknown",
            weekly_remaining=None,
            five_hour_remaining=None,
            five_hour_disabled=True,
            reset_time=None,
            window_remaining=None,
            pace_delta=None,
            error_detail=str(exc),
        )


def decide_quota_routing(
    *,
    mode: str,
    requested_tier: str,
    pinned_model: str | None,
    force: bool,
    fallback_gemini: bool,
    reserve_fraction: float,
    quota: QuotaSnapshot,
    ladder: dict[str, ModelSpec],
    gemini_fallback: ModelSpec | None,
) -> GovernorDecision:
    base_tier = MODE_DEFAULT_TIER[mode] if requested_tier == "auto" else requested_tier

    if pinned_model and mode == "tie-breaker" and "claude" not in pinned_model.lower():
        return GovernorDecision(
            action="block",
            reason="tie_breaker_requires_claude",
            requested_tier=base_tier,
            effective_tier=base_tier,
            spec=None,
            used_fallback=False,
        )

    # Gate 1: Unknown usage cannot authorize silent spend unless forced
    if quota.status != "ok" or quota.weekly_remaining is None:
        if not force:
            if fallback_gemini and mode != "tie-breaker" and gemini_fallback is not None:
                return GovernorDecision(
                    action="run_fallback",
                    reason="usage_unavailable",
                    requested_tier=base_tier,
                    effective_tier="fallback",
                    spec=gemini_fallback,
                    used_fallback=True,
                )
            return GovernorDecision(
                action="block",
                reason="usage_unavailable",
                requested_tier=base_tier,
                effective_tier=base_tier,
                spec=None,
                used_fallback=False,
            )
        forced_spec = ModelSpec(pinned_model, None) if pinned_model else ladder[base_tier]
        return GovernorDecision(
            action="run_claude",
            reason="forced_over_unknown_usage",
            requested_tier=base_tier,
            effective_tier="pinned" if pinned_model else base_tier,
            spec=forced_spec,
            used_fallback=False,
        )

    # Gate 2: 0% Exhaustion (hard block; --force NEVER overrides 0%)
    exhausted = quota.weekly_remaining <= 0.0 or (
        not quota.five_hour_disabled
        and quota.five_hour_remaining is not None
        and quota.five_hour_remaining <= 0.0
    )
    if exhausted:
        if fallback_gemini and mode != "tie-breaker" and gemini_fallback is not None:
            return GovernorDecision(
                action="run_fallback",
                reason="exhausted",
                requested_tier=base_tier,
                effective_tier="fallback",
                spec=gemini_fallback,
                used_fallback=True,
            )
        return GovernorDecision(
            action="block",
            reason="exhausted",
            requested_tier=base_tier,
            effective_tier=base_tier,
            spec=None,
            used_fallback=False,
        )

    # Gate 2b: Active 5-hour bucket malformed/missing cannot authorize silent Claude spend unless forced
    if not quota.five_hour_disabled and quota.five_hour_remaining is None and not force:
        if fallback_gemini and mode != "tie-breaker" and gemini_fallback is not None:
            return GovernorDecision(
                action="run_fallback",
                reason="five_hour_quota_unavailable",
                requested_tier=base_tier,
                effective_tier="fallback",
                spec=gemini_fallback,
                used_fallback=True,
            )
        return GovernorDecision(
            action="block",
            reason="five_hour_quota_unavailable",
            requested_tier=base_tier,
            effective_tier=base_tier,
            spec=None,
            used_fallback=False,
        )

    # Gate 3: Reserve floor (< 10% default; --force bypasses reserve floor)
    if quota.weekly_remaining < reserve_fraction and not force:
        if fallback_gemini and mode != "tie-breaker" and gemini_fallback is not None:
            return GovernorDecision(
                action="run_fallback",
                reason="reserve_floor",
                requested_tier=base_tier,
                effective_tier="fallback",
                spec=gemini_fallback,
                used_fallback=True,
            )
        return GovernorDecision(
            action="block",
            reason="reserve_floor",
            requested_tier=base_tier,
            effective_tier=base_tier,
            spec=None,
            used_fallback=False,
        )

    if pinned_model:
        return GovernorDecision(
            action="run_claude",
            reason="pinned_model",
            requested_tier=base_tier,
            effective_tier="pinned",
            spec=ModelSpec(pinned_model, None),
            used_fallback=False,
        )

    # Gate 4: Ordered pace & low-quota step-down across distinct resolved specs
    idx = TIER_ORDER.index(base_tier)
    effective_idx = idx
    reason = "within_budget"

    if not force:
        behind_pace = quota.pace_delta is not None and quota.pace_delta < DEFAULT_Behind_PACE_THRESHOLD
        mildly_negative_pace = quota.pace_delta is not None and quota.pace_delta < 0.0
        low_quota = quota.weekly_remaining < (DEFAULT_LOW_QUOTA_PCT / 100.0)

        if base_tier == "max" and mildly_negative_pace and not (behind_pace or low_quota):
            # Step max down to deep whenever pace is slightly negative (-0.10 <= pace_delta < 0)
            target_idx = TIER_ORDER.index("deep")
            while target_idx > 0 and ladder[TIER_ORDER[target_idx]] == ladder[base_tier]:
                target_idx -= 1
            effective_idx = target_idx
            reason = "pace_cap_max"
        elif behind_pace or low_quota:
            target_idx = max(0, idx - 1)
            while target_idx > 0 and ladder[TIER_ORDER[target_idx]] == ladder[base_tier]:
                target_idx -= 1
            effective_idx = target_idx
            reason = "low_quota_or_behind_pace"

    effective_tier = TIER_ORDER[effective_idx]
    return GovernorDecision(
        action="run_claude",
        reason=reason,
        requested_tier=base_tier,
        effective_tier=effective_tier,
        spec=ladder[effective_tier],
        used_fallback=False,
        downgraded_from=base_tier if effective_tier != base_tier else None,
    )


def scrub_check_packet(text: str) -> list[tuple[str, int]]:
    """Return list of (pattern_name, 1_based_line_no) for detected secret leaks."""
    findings: list[tuple[str, int]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                findings.append((label, line_no))
    return findings


def save_packet_0600(save_dir: Path, prompt_text: str, now_dt: datetime) -> Path:
    save_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    digest = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()[:8]
    for counter in range(20):
        suffix = f"-{counter}" if counter else ""
        candidate = save_dir / f"claude-review-packet-{stamp}-{os.getpid()}-{digest}{suffix}.md"
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.chmod(candidate, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(prompt_text)
                    handle.flush()
                return candidate
            except Exception:
                try:
                    os.unlink(candidate)
                except OSError:
                    pass
                raise
        except FileExistsError:
            continue
    raise RuntimeError("Unable to allocate unique 0600 packet filename")


def append_usage_ledger(data_dir: Path, entry: dict[str, Any]) -> str | None:
    """Append metadata-only JSONL record via O_APPEND. Returns warning string on failure."""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        ledger = data_dir / "usage_ledger.jsonl"
        line = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(ledger, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        return None
    except OSError as exc:
        return f"ledger append failed ({exc})"


def validate_attachments(paths: list[str]) -> list[Path]:
    validated: list[Path] = []
    for raw in paths:
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            raise ValueError(f"Attachment not found or not a regular file: {raw}")
        if p.suffix.lower() not in ALLOWED_MEDIA_EXTENSIONS:
            raise ValueError(
                f"Attachment extension not allowed ({p.suffix or 'none'}). "
                f"Allowed media types: {', '.join(sorted(ALLOWED_MEDIA_EXTENSIONS))}"
            )
        size = p.stat().st_size
        if size > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"Attachment too large ({size} bytes > {MAX_ATTACHMENT_BYTES}): {raw}")
        validated.append(p)
    return validated


def default_agy_runner(
    *,
    agy_bin: str,
    spec: ModelSpec,
    prompt_text: str,
    attachments: list[Path],
    timeout_sec: int,
) -> dict[str, Any]:
    run_dir = Path(tempfile.mkdtemp(prefix="claude-review-run-"))
    try:
        os.chmod(run_dir, 0o700)
        staged: list[Path] = []
        for idx, src in enumerate(attachments, start=1):
            dst = run_dir / f"attachment_{idx}{src.suffix.lower()}"
            shutil.copy2(src, dst)
            os.chmod(dst, 0o600)
            staged.append(dst)

        combined = build_combined_prompt_for_runner(prompt_text, staged)
        cmd = [
            agy_bin,
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--sandbox",
            f"--print-timeout={timeout_sec}s",
            "--model",
            spec.model_id,
        ]
        if spec.cli_effort:
            cmd.extend(["--effort", spec.cli_effort])
        if staged:
            cmd.extend(["--add-dir", str(run_dir)])
        cmd.append(f"--print={combined}")

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(run_dir),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec + 20,
            )
        except subprocess.TimeoutExpired:
            return {"status": "ERROR", "_returncode": 124, "error": f"agy timed out after {timeout_sec}s"}
        except OSError as exc:
            return {"status": "ERROR", "_returncode": 127, "error": f"failed to launch agy: {exc}"}

        payload = _extract_json_payload(proc.stdout) or {}
        if not payload and proc.stderr:
            payload = {"status": "ERROR", "error": proc.stderr.strip()}
        payload.setdefault("_returncode", proc.returncode)
        if proc.stderr and not payload.get("error"):
            payload["_stderr"] = proc.stderr.strip()
        return payload
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def build_combined_prompt_for_runner(preformatted_prompt: str, staged: list[Path]) -> str:
    if not staged:
        return preformatted_prompt
    header = "ATTACHED MEDIA FILES (call `read_file` on each before answering):\n" + "\n".join(
        f"- {p}" for p in staged
    )
    return f"{header}\n\n{preformatted_prompt}"


def _format_pct(frac: float | None) -> str:
    if frac is None:
        return "n/a"
    return f"{frac * 100.0:.1f}%"


def _format_signed_pct(frac: float | None) -> str:
    if frac is None:
        return "n/a"
    return f"{frac * 100.0:+.1f}%"


def _parse_tier_map_env() -> dict[str, str]:
    raw = os.environ.get("CLAUDE_REVIEW_TIER_MAP", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items() if isinstance(v, str)}
    except json.JSONDecodeError:
        pass
    return {}


def _invoke_runner_safely(
    runner: Callable[..., dict[str, Any]],
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        res = runner(**kwargs)
        return res if isinstance(res, dict) else {"status": "ERROR", "_returncode": 1, "error": "invalid runner result"}
    except subprocess.TimeoutExpired:
        timeout_sec = kwargs.get("timeout_sec", DEFAULT_TIMEOUT_SEC)
        return {"status": "ERROR", "_returncode": 124, "error": f"agy timed out after {timeout_sec}s"}
    except OSError as exc:
        return {"status": "ERROR", "_returncode": 127, "error": f"failed to launch agy: {exc}"}


def _has_zero_generation_tokens(result: dict[str, Any]) -> bool:
    try:
        if int(result.get("num_turns") or 0) > 0:
            return False
        usage = result.get("usage")
        if isinstance(usage, dict):
            for key in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens"):
                if int(usage.get(key) or 0) > 0:
                    return False
        return True
    except (ValueError, TypeError):
        return False


def execute_review(
    args: argparse.Namespace,
    *,
    now_fn: Callable[[], datetime] | None = None,
    models_fetcher: Callable[[str], list[ModelEntry]] | None = None,
    usage_fetcher: Callable[[str], dict[str, Any]] | None = None,
    agy_runner: Callable[..., dict[str, Any]] | None = None,
    data_dir: Path | None = None,
    save_dir: Path | None = None,
    packet_input: str | None = None,
) -> tuple[int, str, str]:
    """Run preflight or single-shot review. Returns (exit_code, stdout_text, stderr_text)."""
    now = (now_fn or (lambda: datetime.now(timezone.utc)))()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_ts = now.timestamp()

    agy_bin = resolve_agy_binary()
    resolved_data_dir = data_dir or default_data_dir()
    resolved_save_dir = save_dir or default_save_dir()

    if not math.isfinite(args.reserve_pct) or not (0.0 <= args.reserve_pct <= 100.0):
        return 2, "", "[claude-reviewer] Error: --reserve-pct must be a finite number between 0 and 100.\n"
    if args.timeout <= 0:
        return 2, "", "[claude-reviewer] Error: --timeout must be positive.\n"
    if args.max_packet_bytes <= 0:
        return 2, "", "[claude-reviewer] Error: --max-packet-bytes must be positive.\n"
    reserve_fraction = args.reserve_pct / 100.0

    # Validate packet & scrub credentials BEFORE any cache write, usage fetch, or LLM call
    formatted_prompt = ""
    packet_bytes = 0
    attachments: list[Path] = []
    if not args.preflight:
        raw_body = packet_input
        if raw_body is None:
            if args.packet_file:
                p_path = Path(args.packet_file).expanduser()
                if not p_path.is_file():
                    return 2, "", f"[claude-reviewer] Error: packet file not found: {args.packet_file}\n"
                raw_body = p_path.read_text(encoding="utf-8")
            elif args.packet:
                raw_body = args.packet
            elif not sys.stdin.isatty():
                raw_body = sys.stdin.read()
            else:
                return 2, "", "[claude-reviewer] Error: provide --packet-file, --packet, or stdin.\n"

        if not raw_body or not raw_body.strip():
            return 2, "", "[claude-reviewer] Error: review packet is empty.\n"

        secret_hits = scrub_check_packet(raw_body)
        if secret_hits:
            details = ", ".join(f"{name} (line {ln})" for name, ln in secret_hits[:5])
            extra = f" (+{len(secret_hits) - 5} more)" if len(secret_hits) > 5 else ""
            return (
                3,
                "",
                f"[claude-reviewer] ABORTED (secret scrubber): detected {details}{extra}. "
                "Remove sensitive credentials before retrying.\n",
            )

        packet_bytes = len(raw_body.encode("utf-8"))
        if packet_bytes > args.max_packet_bytes:
            return (
                2,
                "",
                f"[claude-reviewer] Error: packet size ({packet_bytes} bytes) exceeds --max-packet-bytes "
                f"({args.max_packet_bytes}). Trim raw files/diffs and keep only focused slices.\n",
            )

        try:
            attachments = validate_attachments(args.attach or [])
        except ValueError as exc:
            return 2, "", f"[claude-reviewer] Error: {exc}\n"

        formatted_prompt = f"{MODE_RUBRICS[args.mode]}\n\n=== REVIEW PACKET ===\n{raw_body.strip()}\n"

    # Discover models dynamically (cached 24h)
    try:
        catalog, used_cache, catalog_fetched_at = load_model_catalog(
            agy_bin=agy_bin,
            data_dir=resolved_data_dir,
            now_ts=now_ts,
            force_refresh=args.refresh_models,
            models_fetcher=models_fetcher,
        )
        tier_overrides = _parse_tier_map_env()
        ladder = resolve_claude_ladder(catalog, tier_overrides=tier_overrides)
        try:
            gemini_fb: ModelSpec | None = resolve_gemini_fallback(catalog, explicit_fallback=args.fallback_model)
        except RuntimeError:
            gemini_fb = None
    except ValueError as exc:
        return 2, "", f"[claude-reviewer] Error: {exc}\n"
    except Exception as exc:
        return 2, "", f"[claude-reviewer] Error resolving models: {exc}\n"

    fetch_usage = usage_fetcher or default_usage_fetcher
    pinned_model = args.model or os.environ.get("CLAUDE_REVIEW_MODEL", "").strip() or None

    # Preflight mode: zero locks, zero LLM tokens, zero disk packet writes
    if args.preflight:
        try:
            usage_payload = fetch_usage(agy_bin)
            pre_quota = parse_usage_snapshot(usage_payload, now)
        except Exception as exc:
            pre_quota = QuotaSnapshot(
                status="unknown",
                weekly_remaining=None,
                five_hour_remaining=None,
                five_hour_disabled=True,
                reset_time=None,
                window_remaining=None,
                pace_delta=None,
                error_detail=str(exc),
            )
        decision = decide_quota_routing(
            mode=args.mode,
            requested_tier=args.tier,
            pinned_model=pinned_model,
            force=args.force,
            fallback_gemini=args.fallback_gemini,
            reserve_fraction=reserve_fraction,
            quota=pre_quota,
            ladder=ladder,
            gemini_fallback=gemini_fb,
        )
        tier_preview = {}
        for t_name in TIER_ORDER:
            d = decide_quota_routing(
                mode=args.mode,
                requested_tier=t_name,
                pinned_model=None,
                force=args.force,
                fallback_gemini=args.fallback_gemini,
                reserve_fraction=reserve_fraction,
                quota=pre_quota,
                ladder=ladder,
                gemini_fallback=gemini_fb,
            )
            tier_preview[t_name] = {
                "catalog_target": ladder[t_name].display(),
                "action": d.action,
                "effective_tier": d.effective_tier,
                "resolved_model": d.spec.display() if d.spec else None,
                "reason": d.reason,
            }

        summary = {
            "quota": {
                "status": pre_quota.status,
                "weekly_remaining": pre_quota.weekly_remaining,
                "five_hour_remaining": pre_quota.five_hour_remaining,
                "five_hour_disabled": pre_quota.five_hour_disabled,
                "reset_time": pre_quota.reset_time,
                "window_remaining": pre_quota.window_remaining,
                "pace_delta": pre_quota.pace_delta,
                "error_detail": pre_quota.error_detail,
            },
            "reserve_fraction": reserve_fraction,
            "catalog_cached": used_cache,
            "gemini_fallback": gemini_fb.display() if gemini_fb else None,
            "mode_default": {
                "mode": args.mode,
                "requested_tier": decision.requested_tier,
                "action": decision.action,
                "resolved_model": decision.spec.display() if decision.spec else None,
                "reason": decision.reason,
            },
            "tiers": tier_preview,
        }
        if args.json:
            return 0, json.dumps(summary, indent=2) + "\n", ""

        lines = [
            f"Claude Quota Status: status={pre_quota.status}"
            + (f" ({pre_quota.error_detail})" if pre_quota.error_detail else ""),
            f"  3p-weekly remaining : {_format_pct(pre_quota.weekly_remaining)} (reset: {pre_quota.reset_time or 'n/a'})",
            f"  Pace vs 7d window   : {_format_signed_pct(pre_quota.pace_delta)} (reserve floor: {args.reserve_pct:.0f}%)",
            f"  5-hour bucket       : {'disabled' if pre_quota.five_hour_disabled else _format_pct(pre_quota.five_hour_remaining)}",
            f"  Gemini fallback     : {gemini_fb.display() if gemini_fb else 'none'}",
            "Discovered Claude Ladder (24h cached=" + ("yes" if used_cache else "no") + "):",
        ]
        for t_name in TIER_ORDER:
            tp = tier_preview[t_name]
            lines.append(
                f"  - {t_name:8s}: {tp['catalog_target']} -> {tp['action']} "
                f"({tp['resolved_model'] or tp['reason']})"
            )
        lines.append(
            f"For --mode {args.mode} (--tier {args.tier}): "
            f"{decision.action} -> {decision.spec.display() if decision.spec else decision.reason}"
        )
        return 0, "\n".join(lines) + "\n", ""

    # Serialize live quota check -> reserve decision -> agy execution against concurrent callers
    with _advisory_lock(resolved_data_dir / ".governor.lock"):
        try:
            usage_payload = fetch_usage(agy_bin)
            pre_quota = parse_usage_snapshot(usage_payload, now)
        except Exception as exc:
            pre_quota = QuotaSnapshot(
                status="unknown",
                weekly_remaining=None,
                five_hour_remaining=None,
                five_hour_disabled=True,
                reset_time=None,
                window_remaining=None,
                pace_delta=None,
                error_detail=str(exc),
            )

        decision = decide_quota_routing(
            mode=args.mode,
            requested_tier=args.tier,
            pinned_model=pinned_model,
            force=args.force,
            fallback_gemini=args.fallback_gemini,
            reserve_fraction=reserve_fraction,
            quota=pre_quota,
            ladder=ladder,
            gemini_fallback=gemini_fb,
        )

        # Handle blocked decision (0% exhausted, <10% reserve without --force, unknown usage, or invalid tie-breaker model)
        if decision.action == "block":
            if decision.reason == "tie_breaker_requires_claude":
                return (
                    2,
                    "",
                    "[claude-reviewer] Error: --mode tie-breaker requires a Claude model to preserve independent critique.\n",
                )
            saved_path = save_packet_0600(resolved_save_dir, formatted_prompt, now)
            warn = append_usage_ledger(
                resolved_data_dir,
                {
                    "timestamp": now.isoformat(),
                    "mode": args.mode,
                    "requested_tier": decision.requested_tier,
                    "effective_tier": None,
                    "model": None,
                    "outcome": f"blocked_{decision.reason}",
                    "used_fallback": False,
                    "weekly_pre": pre_quota.weekly_remaining,
                    "weekly_post": pre_quota.weekly_remaining,
                    "pace_delta": pre_quota.pace_delta,
                    "packet_bytes": packet_bytes,
                },
            )
            hints: list[str] = []
            if decision.reason == "reserve_floor":
                hints.append("pass --force to use reserve quota")
            if args.mode == "tie-breaker" and args.fallback_gemini:
                hints.append("Gemini fallback disabled for tie-breaker to preserve independent critique")
            elif args.mode != "tie-breaker" and gemini_fb is not None:
                hints.append(f"or pass --fallback-gemini to run on {gemini_fb.model_id}")
            hint_str = (" (" + "; ".join(hints) + ")") if hints else ""
            warn_str = f" [warn: {warn}]" if warn else ""
            msg = (
                f"[claude-reviewer] BLOCKED ({decision.reason}): 3p-weekly={_format_pct(pre_quota.weekly_remaining)} "
                f"(reset {pre_quota.reset_time or 'n/a'}). Saved 0600 scrubbed packet -> {saved_path}{hint_str}.{warn_str}\n"
            )
            return 2, "", msg

        # Invoke agy (with max 1 auto-refresh retry ONLY when unknown/stale model rejected BEFORE generation)
        runner = agy_runner or default_agy_runner
        active_spec = decision.spec
        assert active_spec is not None

        result = _invoke_runner_safely(
            runner,
            agy_bin=agy_bin,
            spec=active_spec,
            prompt_text=formatted_prompt,
            attachments=attachments,
            timeout_sec=args.timeout,
        )

        err_blob = f"{result.get('error') or ''} {result.get('_stderr') or ''}".strip()
        is_error = result.get("status") != "SUCCESS" or int(result.get("_returncode", 0)) != 0

        if (
            is_error
            and STALE_MODEL_RE.search(err_blob)
            and _has_zero_generation_tokens(result)
            and not pinned_model
        ):
            invalidate_model_cache(resolved_data_dir, expected_fetched_at=catalog_fetched_at)
            try:
                fresh_catalog, _, _ = load_model_catalog(
                    agy_bin=agy_bin,
                    data_dir=resolved_data_dir,
                    now_ts=now_ts,
                    force_refresh=True,
                    models_fetcher=models_fetcher,
                )
                fresh_ladder = resolve_claude_ladder(fresh_catalog, tier_overrides=_parse_tier_map_env())
                try:
                    fresh_gemini: ModelSpec | None = resolve_gemini_fallback(
                        fresh_catalog, explicit_fallback=args.fallback_model
                    )
                except RuntimeError:
                    fresh_gemini = None
                if fresh_gemini is not None:
                    gemini_fb = fresh_gemini
                fresh_decision = decide_quota_routing(
                    mode=args.mode,
                    requested_tier=args.tier,
                    pinned_model=pinned_model,
                    force=args.force,
                    fallback_gemini=args.fallback_gemini,
                    reserve_fraction=reserve_fraction,
                    quota=pre_quota,
                    ladder=fresh_ladder,
                    gemini_fallback=gemini_fb,
                )
                if fresh_decision.spec and fresh_decision.spec != active_spec:
                    active_spec = fresh_decision.spec
                    decision = fresh_decision
                    result = _invoke_runner_safely(
                        runner,
                        agy_bin=agy_bin,
                        spec=active_spec,
                        prompt_text=formatted_prompt,
                        attachments=attachments,
                        timeout_sec=args.timeout,
                    )
                    err_blob = f"{result.get('error') or ''} {result.get('_stderr') or ''}".strip()
                    is_error = result.get("status") != "SUCCESS" or int(result.get("_returncode", 0)) != 0
            except Exception:
                pass

        # Handle runtime quota race failure without retrying Claude (save packet ONLY if fallback is skipped/fails)
        if is_error and RUNTIME_QUOTA_RE.search(err_blob) and not decision.used_fallback:
            if args.fallback_gemini and args.mode != "tie-breaker" and gemini_fb is not None:
                fb_result = _invoke_runner_safely(
                    runner,
                    agy_bin=agy_bin,
                    spec=gemini_fb,
                    prompt_text=formatted_prompt,
                    attachments=attachments,
                    timeout_sec=args.timeout,
                )
                if fb_result.get("status") == "SUCCESS" and int(fb_result.get("_returncode", 0)) == 0:
                    active_spec = gemini_fb
                    decision = GovernorDecision(
                        action="run_fallback",
                        reason="runtime_quota_failover",
                        requested_tier=decision.requested_tier,
                        effective_tier="fallback",
                        spec=gemini_fb,
                        used_fallback=True,
                    )
                    result = fb_result
                    is_error = False
                else:
                    err_blob = f"{fb_result.get('error') or ''} {fb_result.get('_stderr') or ''}".strip()
            if is_error:
                saved_path = save_packet_0600(resolved_save_dir, formatted_prompt, now)
                append_usage_ledger(
                    resolved_data_dir,
                    {
                        "timestamp": now.isoformat(),
                        "mode": args.mode,
                        "requested_tier": decision.requested_tier,
                        "effective_tier": decision.effective_tier,
                        "model": active_spec.model_id,
                        "outcome": "runtime_quota_rejected",
                        "used_fallback": decision.used_fallback,
                        "weekly_pre": pre_quota.weekly_remaining,
                        "weekly_post": pre_quota.weekly_remaining,
                        "pace_delta": pre_quota.pace_delta,
                        "packet_bytes": packet_bytes,
                    },
                )
                return (
                    2,
                    "",
                    f"[claude-reviewer] Runtime quota rejection on {active_spec.model_id}. "
                    f"Saved 0600 scrubbed packet -> {saved_path}. Detail: {err_blob[:240]}\n",
                )

        if is_error:
            saved_path = save_packet_0600(resolved_save_dir, formatted_prompt, now)
            append_usage_ledger(
                resolved_data_dir,
                {
                    "timestamp": now.isoformat(),
                    "mode": args.mode,
                    "requested_tier": decision.requested_tier,
                    "effective_tier": decision.effective_tier,
                    "model": active_spec.model_id,
                    "outcome": "timeout" if int(result.get("_returncode", 0)) == 124 else "execution_error",
                    "used_fallback": decision.used_fallback,
                    "weekly_pre": pre_quota.weekly_remaining,
                    "weekly_post": pre_quota.weekly_remaining,
                    "pace_delta": pre_quota.pace_delta,
                    "packet_bytes": packet_bytes,
                },
            )
            return (
                1,
                "",
                f"[claude-reviewer] Error running {active_spec.model_id}: {err_blob[:300] or 'unknown error'}. "
                f"Saved packet -> {saved_path}\n",
            )

        response_text = str(result.get("response") or "").strip()
        usage_stats = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        in_tok = int(usage_stats.get("input_tokens") or 0)
        think_tok = int(usage_stats.get("thinking_tokens") or 0)
        out_tok = int(usage_stats.get("output_tokens") or 0)
        num_turns = int(result.get("num_turns") or 0)

        # Best-effort post-call quota check (never fail a completed review)
        post_quota = pre_quota
        try:
            post_payload = fetch_usage(agy_bin)
            parsed_post = parse_usage_snapshot(post_payload, now)
            if parsed_post.status == "ok":
                post_quota = parsed_post
        except Exception:
            pass

    ledger_warn = append_usage_ledger(
        resolved_data_dir,
        {
            "timestamp": now.isoformat(),
            "mode": args.mode,
            "requested_tier": decision.requested_tier,
            "effective_tier": decision.effective_tier,
            "model": active_spec.model_id,
            "cli_effort": active_spec.cli_effort,
            "outcome": "fallback_success" if decision.used_fallback else "success",
            "used_fallback": decision.used_fallback,
            "num_turns": num_turns,
            "input_tokens": in_tok,
            "thinking_tokens": think_tok,
            "output_tokens": out_tok,
            "weekly_pre": pre_quota.weekly_remaining,
            "weekly_post": post_quota.weekly_remaining,
            "pace_delta": pre_quota.pace_delta,
            "packet_bytes": packet_bytes,
        },
    )

    tier_label = (
        f"{decision.requested_tier}->{decision.effective_tier}"
        if decision.downgraded_from or decision.used_fallback
        else decision.effective_tier
    )
    warn_suffix = f" [warn: {ledger_warn}]" if ledger_warn else ""
    receipt = (
        f"[claude-reviewer] mode={args.mode} tier={tier_label} model={active_spec.display()} "
        f"turns={num_turns} tokens={in_tok}in/{think_tok}think/{out_tok}out "
        f"3p-weekly={_format_pct(pre_quota.weekly_remaining)}->{_format_pct(post_quota.weekly_remaining)} "
        f"(pace {_format_signed_pct(pre_quota.pace_delta)}){warn_suffix}\n"
    )

    if args.json:
        out_obj = {
            "status": "SUCCESS",
            "mode": args.mode,
            "requested_tier": decision.requested_tier,
            "effective_tier": decision.effective_tier,
            "model": active_spec.model_id,
            "cli_effort": active_spec.cli_effort,
            "used_fallback": decision.used_fallback,
            "num_turns": num_turns,
            "usage": usage_stats,
            "weekly_pre": pre_quota.weekly_remaining,
            "weekly_post": post_quota.weekly_remaining,
            "pace_delta": pre_quota.pace_delta,
            "response": response_text,
        }
        return 0, json.dumps(out_obj, indent=2) + "\n", receipt

    return 0, (response_text + "\n") if response_text else "", receipt


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Quota-governed, dynamic-model single-shot Claude reviewer via agy --print."
    )
    parser.add_argument(
        "--mode",
        choices=tuple(MODE_DEFAULT_TIER.keys()),
        default="code-audit",
        help="Review mode (sets default tier and rubric).",
    )
    parser.add_argument(
        "--tier",
        choices=("auto",) + TIER_ORDER,
        default="auto",
        help="Capability tier override (default: mode-selected).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Pin an exact model ID (bypasses dynamic tier mapping; 0%% and reserve gates still apply).",
    )
    parser.add_argument(
        "--packet-file",
        "-f",
        default=None,
        help="Path to scrubbed Markdown/text packet.",
    )
    parser.add_argument(
        "--packet",
        default=None,
        help="Inline review packet text (or pipe via stdin).",
    )
    parser.add_argument(
        "--attach",
        action="append",
        default=[],
        help="Optional media attachment (.png/.jpg/.webp/.gif/.pdf) for ui-critique. Repeatable.",
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Inspect live Claude quota and dynamically resolved model ladder without calling an LLM.",
    )
    parser.add_argument(
        "--refresh-models",
        action="store_true",
        help="Bypass the 24h model catalog cache and re-query `agy models`.",
    )
    parser.add_argument(
        "--reserve-pct",
        type=float,
        default=float(os.environ.get("CLAUDE_REVIEW_RESERVE_PCT", DEFAULT_RESERVE_PCT)),
        help="Minimum 3p-weekly percentage held in reserve unless --force is passed (default: 10).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass reserve floor and pace downgrades (never overrides 0%% exhaustion).",
    )
    parser.add_argument(
        "--fallback-gemini",
        action="store_true",
        help="On non-tie-breaker modes, fall back to dynamically resolved frontier Gemini when quota is blocked.",
    )
    parser.add_argument(
        "--fallback-model",
        default=None,
        help="Explicit Gemini fallback model ID (default: dynamic frontier Gemini discovery).",
    )
    parser.add_argument(
        "--max-packet-bytes",
        type=int,
        default=DEFAULT_MAX_PACKET_BYTES,
        help=f"Maximum packet size in bytes (default: {DEFAULT_MAX_PACKET_BYTES}).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"agy --print timeout in seconds (default: {DEFAULT_TIMEOUT_SEC}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON on stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    code, out, err = execute_review(args)
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
