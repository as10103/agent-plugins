#!/usr/bin/env python3
"""Comprehensive deterministic tests for claude-shunt v2.0 (reviewer + hooks)."""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "claude-shunt" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import claude_review  # noqa: E402

HOOK_SCRIPT = SCRIPTS_DIR / "check_read_hook.py"


def make_usage_payload(
    *,
    weekly_fraction: float | None = 0.60,
    reset_iso: str | None = None,
    five_h_fraction: float | None = 0.80,
    five_h_disabled: bool = False,
) -> dict:
    weekly_bucket: dict = {"id": "3p-weekly", "window": "weekly"}
    if weekly_fraction is not None:
        weekly_bucket["remaining_fraction"] = weekly_fraction
    if reset_iso is not None:
        weekly_bucket["reset_time"] = reset_iso

    five_h_bucket: dict = {"id": "3p-5h", "window": "5h", "disabled": five_h_disabled}
    if five_h_fraction is not None:
        five_h_bucket["remaining_fraction"] = five_h_fraction

    return {
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.90},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [weekly_bucket, five_h_bucket],
                    },
                ]
            },
        }
    }


def make_args(**overrides) -> argparse.Namespace:
    defaults = {
        "mode": "code-audit",
        "tier": "auto",
        "model": None,
        "packet_file": None,
        "packet": None,
        "attach": [],
        "preflight": False,
        "refresh_models": False,
        "reserve_pct": 10.0,
        "force": False,
        "fallback_gemini": False,
        "fallback_model": None,
        "max_packet_bytes": 100_000,
        "timeout": 120,
        "json": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def run_hook(payload: dict, env_overrides: dict[str, str] | None = None) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("SHUNT_MIN_LINES", "SHUNT_FORCE_CLAUDE", "SHUNT_ALLOW_CLAUDE_SUBAGENTS", "SHUNT_ALLOW_RAW_GIT_DIFF")
    }
    if env_overrides:
        env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
        env=env,
    )
    return json.loads(proc.stdout)


class DynamicModelResolutionTests(unittest.TestCase):
    def test_current_catalog_mapping_and_gemini_fallback(self) -> None:
        entries = [
            claude_review.ModelEntry("gemini-4-neon-high", "Gemini 4 Neon (High)"),
            claude_review.ModelEntry("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
            claude_review.ModelEntry("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
            claude_review.ModelEntry("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
            claude_review.ModelEntry("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
            claude_review.ModelEntry("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
            claude_review.ModelEntry("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
            claude_review.ModelEntry("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
            claude_review.ModelEntry("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
            claude_review.ModelEntry("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
        ]
        ladder = claude_review.resolve_claude_ladder(entries)
        self.assertEqual(ladder["fast"].model_id, "claude-sonnet-5-5-low")
        self.assertEqual(ladder["standard"].model_id, "claude-sonnet-5-5-medium")
        self.assertEqual(ladder["deep"].model_id, "claude-opus-5-5-medium")
        self.assertEqual(ladder["max"].model_id, "claude-opus-5-5-high")
        self.assertIsNone(ladder["standard"].cli_effort)

        fb = claude_review.resolve_gemini_fallback(entries)
        self.assertEqual(fb.model_id, "gemini-4-neon-xhigh")

    def test_future_version_upgrade_and_renamed_families(self) -> None:
        # Newer 6.0 generation alongside 5.5
        entries_v6 = [
            claude_review.ModelEntry("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
            claude_review.ModelEntry("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
            claude_review.ModelEntry("claude-opus-6-0-medium", "Claude Opus 6.0 (Medium)"),
            claude_review.ModelEntry("claude-opus-6-0-high", "Claude Opus 6.0 (High)"),
            claude_review.ModelEntry("claude-opus-6-0-xhigh", "Claude Opus 6.0 (XHigh)"),
            claude_review.ModelEntry("claude-sonnet-6-0-low", "Claude Sonnet 6.0 (Low)"),
            claude_review.ModelEntry("claude-sonnet-6-0-medium", "Claude Sonnet 6.0 (Medium)"),
        ]
        ladder_v6 = claude_review.resolve_claude_ladder(entries_v6)
        self.assertEqual(ladder_v6["fast"].model_id, "claude-sonnet-6-0-low")
        self.assertEqual(ladder_v6["standard"].model_id, "claude-sonnet-6-0-medium")
        self.assertEqual(ladder_v6["deep"].model_id, "claude-opus-6-0-medium")
        self.assertEqual(ladder_v6["max"].model_id, "claude-opus-6-0-xhigh")

        # Renamed generation (neither opus nor sonnet) advertised flagship-first at v7
        entries_renamed = [
            claude_review.ModelEntry("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
            claude_review.ModelEntry("claude-7-titan-medium", "Claude 7 Titan (Medium)"),
            claude_review.ModelEntry("claude-7-titan-high", "Claude 7 Titan (High)"),
            claude_review.ModelEntry("claude-7-spark-low", "Claude 7 Spark (Low)"),
            claude_review.ModelEntry("claude-7-spark-medium", "Claude 7 Spark (Medium)"),
        ]
        ladder_renamed = claude_review.resolve_claude_ladder(entries_renamed)
        self.assertEqual(ladder_renamed["fast"].model_id, "claude-7-spark-low")
        self.assertEqual(ladder_renamed["standard"].model_id, "claude-7-spark-medium")
        self.assertEqual(ladder_renamed["deep"].model_id, "claude-7-titan-medium")
        self.assertEqual(ladder_renamed["max"].model_id, "claude-7-titan-high")

    def test_single_family_and_unbaked_effort_cli_flags(self) -> None:
        # Single Claude family splits across effort tiers
        single_family = [
            claude_review.ModelEntry("claude-8-low", "Claude 8 (Low)"),
            claude_review.ModelEntry("claude-8-medium", "Claude 8 (Medium)"),
            claude_review.ModelEntry("claude-8-high", "Claude 8 (High)"),
            claude_review.ModelEntry("claude-8-xhigh", "Claude 8 (XHigh)"),
        ]
        ladder_single = claude_review.resolve_claude_ladder(single_family)
        self.assertEqual(ladder_single["fast"].model_id, "claude-8-low")
        self.assertEqual(ladder_single["standard"].model_id, "claude-8-medium")
        self.assertEqual(ladder_single["deep"].model_id, "claude-8-high")
        self.assertEqual(ladder_single["max"].model_id, "claude-8-xhigh")

        # Models without baked effort suffix inject --effort CLI flag
        unbaked = [
            claude_review.ModelEntry("claude-opus-7", "Claude Opus 7"),
            claude_review.ModelEntry("claude-sonnet-7", "Claude Sonnet 7"),
        ]
        ladder_unbaked = claude_review.resolve_claude_ladder(unbaked)
        self.assertEqual((ladder_unbaked["fast"].model_id, ladder_unbaked["fast"].cli_effort), ("claude-sonnet-7", "low"))
        self.assertEqual((ladder_unbaked["standard"].model_id, ladder_unbaked["standard"].cli_effort), ("claude-sonnet-7", "medium"))
        self.assertEqual((ladder_unbaked["deep"].model_id, ladder_unbaked["deep"].cli_effort), ("claude-opus-7", "medium"))
        self.assertEqual((ladder_unbaked["max"].model_id, ladder_unbaked["max"].cli_effort), ("claude-opus-7", "high"))

    def test_stale_model_cache_invalidation_and_single_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            save_dir = tmp_path / "save"
            data_dir.mkdir()

            now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
            # Pre-seed stale cache pointing to old claude-sonnet-5-5-medium
            (data_dir / "model_catalog_cache.json").write_text(
                json.dumps(
                    {
                        "fetched_at": now.timestamp() - 60,
                        "models": [
                            {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)"},
                            {"id": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (XHigh)"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            live_catalog = [
                claude_review.ModelEntry("claude-sonnet-6-0-medium", "Claude Sonnet 6.0 (Medium)"),
                claude_review.ModelEntry("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
            ]
            reset_iso = (now + timedelta(days=3.5)).isoformat().replace("+00:00", "Z")
            attempts: list[str] = []

            def fake_runner(*, spec, **kwargs):
                attempts.append(spec.model_id)
                if spec.model_id == "claude-sonnet-5-5-medium":
                    return {
                        "status": "ERROR",
                        "_returncode": 1,
                        "error": "invalid model selection: model claude-sonnet-5-5-medium is not recognized as a known model",
                    }
                return {
                    "status": "SUCCESS",
                    "_returncode": 0,
                    "response": "Validated on new catalog.",
                    "num_turns": 1,
                    "usage": {"input_tokens": 1200, "thinking_tokens": 200, "output_tokens": 150},
                }

            code, out, err = claude_review.execute_review(
                make_args(mode="code-audit"),
                now_fn=lambda: now,
                models_fetcher=lambda _bin: live_catalog,
                usage_fetcher=lambda _bin: make_usage_payload(weekly_fraction=0.70, reset_iso=reset_iso),
                agy_runner=fake_runner,
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Diff: check boundary condition in foo.py:L10",
            )
            self.assertEqual(code, 0)
            self.assertEqual(attempts, ["claude-sonnet-5-5-medium", "claude-sonnet-6-0-medium"])

            # Isolated Claude-only refresh discovers new Claude + Gemini and runtime failover uses refreshed Gemini
            claude_only_dir = tmp_path / "data_claude_only"
            claude_only_dir.mkdir()
            (claude_only_dir / "model_catalog_cache.json").write_text(
                json.dumps(
                    {
                        "fetched_at": now.timestamp() - 60,
                        "models": [{"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)"}],
                    }
                ),
                encoding="utf-8",
            )
            refresh_attempts: list[str] = []

            def refresh_then_quota_failover(*, spec, **kwargs):
                refresh_attempts.append(spec.model_id)
                if spec.model_id == "claude-sonnet-5-5-medium":
                    return {"status": "ERROR", "_returncode": 1, "error": "unknown model claude-sonnet-5-5-medium"}
                if spec.model_id == "claude-sonnet-6-0-medium":
                    return {"status": "ERROR", "_returncode": 1, "error": "weekly quota exhausted"}
                return {"status": "SUCCESS", "_returncode": 0, "response": "Refreshed Gemini ok", "num_turns": 1, "usage": {}}

            code, out, err = claude_review.execute_review(
                make_args(mode="code-audit", fallback_gemini=True),
                now_fn=lambda: now,
                models_fetcher=lambda _bin: live_catalog,
                usage_fetcher=lambda _bin: make_usage_payload(weekly_fraction=0.70, reset_iso=reset_iso),
                agy_runner=refresh_then_quota_failover,
                data_dir=claude_only_dir,
                save_dir=save_dir,
                packet_input="Check refreshed Gemini failover",
            )
            self.assertEqual(code, 0)
            self.assertEqual(
                refresh_attempts,
                ["claude-sonnet-5-5-medium", "claude-sonnet-6-0-medium", "gemini-4-neon-xhigh"],
            )
            self.assertIn("Refreshed Gemini ok", out)

            # Slow catalog fetch must not overwrite newer published cache
            newer_ts = now.timestamp() + 500
            (data_dir / "model_catalog_cache.json").write_text(
                json.dumps({"fetched_at": newer_ts, "models": [{"id": "claude-sonnet-7-medium", "label": "Claude"}]}),
                encoding="utf-8",
            )
            claude_review.invalidate_model_cache(data_dir, expected_fetched_at=now.timestamp())
            self.assertTrue((data_dir / "model_catalog_cache.json").exists())

            entries_slow, used_cache_slow, ts_slow = claude_review.load_model_catalog(
                agy_bin="agy",
                data_dir=data_dir,
                now_ts=now.timestamp() + 100,
                force_refresh=True,
                models_fetcher=lambda _b: [claude_review.ModelEntry("claude-sonnet-5-5-medium", "Old")],
            )
            self.assertTrue(used_cache_slow)
            self.assertEqual(ts_slow, newer_ts)
            self.assertEqual(entries_slow[0].id, "claude-sonnet-7-medium")

            # Do NOT retry if output_tokens > 0 or nonnumeric counters
            for bad_usage in (
                {"output_tokens": 12},
                {"thinking_tokens": "bad"},
            ):
                seen_tokens_calls = 0

                def partial_gen_runner(*, spec, _u=bad_usage, **kwargs):
                    nonlocal seen_tokens_calls
                    seen_tokens_calls += 1
                    return {
                        "status": "ERROR",
                        "_returncode": 1,
                        "num_turns": 0,
                        "usage": _u,
                        "error": "unknown model",
                    }

                code, _, _ = claude_review.execute_review(
                    make_args(mode="code-audit"),
                    now_fn=lambda: now,
                    models_fetcher=lambda _bin: live_catalog,
                    usage_fetcher=lambda _bin: make_usage_payload(weekly_fraction=0.70, reset_iso=reset_iso),
                    agy_runner=partial_gen_runner,
                    data_dir=data_dir,
                    save_dir=save_dir,
                    packet_input="Check no duplicate charge on partial generation",
                )
                self.assertEqual(code, 1)
                self.assertEqual(seen_tokens_calls, 1)

    def test_malformed_cli_model_envelope_falls_back_to_text(self) -> None:
        raw = json.dumps({"command": None, "response": "claude-sonnet-7-medium\tClaude Sonnet 7"})
        parsed = claude_review.parse_models_command_output(raw)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].id, "claude-sonnet-7-medium")


class QuotaGovernorReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = [
            claude_review.ModelEntry("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
            claude_review.ModelEntry("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
            claude_review.ModelEntry("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
            claude_review.ModelEntry("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
            claude_review.ModelEntry("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
            claude_review.ModelEntry("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
            claude_review.ModelEntry("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
        ]

    def test_multi_tick_pace_reserve_and_exhaustion_sequence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            save_dir = tmp_path / "save"
            now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
            # Halfway through the 7d window -> window_remaining = 0.50
            reset_iso = (now + timedelta(days=3.5)).isoformat().replace("+00:00", "Z")

            runner_calls: list[str] = []

            def fake_runner(*, spec, **kwargs):
                runner_calls.append(spec.model_id)
                return {
                    "status": "SUCCESS",
                    "_returncode": 0,
                    "response": f"Reviewed by {spec.model_id}",
                    "num_turns": 1,
                    "usage": {"input_tokens": 500, "thinking_tokens": 100, "output_tokens": 80},
                }

            # Tick 1: Healthy pace (weekly=65%, pace=+15%) -> max keeps opus-high
            code, _, err = claude_review.execute_review(
                make_args(mode="arch-simplify", tier="max"),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.65, reset_iso=reset_iso),
                agy_runner=fake_runner,
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Spec packet tick 1",
            )
            self.assertEqual(code, 0)
            self.assertEqual(runner_calls[-1], "claude-opus-5-5-high")

            # Tick 2: Mildly negative pace (weekly=46%, pace=-4%) -> max caps down to deep (opus-medium)
            code, _, err = claude_review.execute_review(
                make_args(mode="arch-simplify", tier="max"),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.46, reset_iso=reset_iso),
                agy_runner=fake_runner,
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Spec packet tick 2",
            )
            self.assertEqual(code, 0)
            self.assertEqual(runner_calls[-1], "claude-opus-5-5-medium")

            # Tick 3: Behind pace (weekly=32%, pace=-18%) -> deep (opus-medium) steps down to standard (sonnet-medium)
            code, _, err = claude_review.execute_review(
                make_args(mode="tie-breaker", tier="deep"),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.32, reset_iso=reset_iso),
                agy_runner=fake_runner,
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Tie-breaker packet tick 3",
            )
            self.assertEqual(code, 0)
            self.assertEqual(runner_calls[-1], "claude-sonnet-5-5-medium")

            # Tick 4: Reserve floor (8%) without --force on tie-breaker -> blocked even with --fallback-gemini, saves 0600 packet
            calls_before = len(runner_calls)
            code, _, err = claude_review.execute_review(
                make_args(mode="tie-breaker", fallback_gemini=True),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.08, reset_iso=reset_iso),
                agy_runner=fake_runner,
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Tie-breaker packet tick 4",
            )
            self.assertEqual(code, 2)
            self.assertEqual(len(runner_calls), calls_before)
            self.assertIn("reserve_floor", err)
            saved_files = list(save_dir.glob("claude-review-packet-*.md"))
            self.assertEqual(len(saved_files), 1)
            self.assertEqual(stat.S_IMODE(saved_files[0].stat().st_mode), 0o600)

            # Tick 5: Reserve floor (8%) WITH --force -> allowed
            code, _, _ = claude_review.execute_review(
                make_args(mode="tie-breaker", force=True),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.08, reset_iso=reset_iso),
                agy_runner=fake_runner,
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Tie-breaker packet tick 5",
            )
            self.assertEqual(code, 0)
            self.assertEqual(runner_calls[-1], "claude-opus-5-5-medium")

            # Tick 6: Exhausted (0%) WITH --force on tie-breaker -> STILL hard-blocked!
            calls_before = len(runner_calls)
            code, _, err = claude_review.execute_review(
                make_args(mode="tie-breaker", force=True),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.0, reset_iso=reset_iso),
                agy_runner=fake_runner,
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Tie-breaker packet tick 6",
            )
            self.assertEqual(code, 2)
            self.assertEqual(len(runner_calls), calls_before)
            self.assertIn("exhausted", err)

            # Tick 7: Exhausted (0%) on code-audit WITH --fallback-gemini -> routes to Gemini fallback
            code, _, err = claude_review.execute_review(
                make_args(mode="code-audit", fallback_gemini=True),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.0, reset_iso=reset_iso),
                agy_runner=fake_runner,
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Code audit tick 7",
            )
            self.assertEqual(code, 0)
            self.assertEqual(runner_calls[-1], "gemini-4-neon-xhigh")

            # Verify ledger recorded metadata-only rows without raw prompt bodies
            ledger_lines = (data_dir / "usage_ledger.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(ledger_lines), 7)
            for line in ledger_lines:
                self.assertNotIn("Spec packet tick", line)
                self.assertNotIn("Tie-breaker packet", line)

    def test_disabled_5h_bucket_does_not_block_healthy_weekly(self) -> None:
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        reset_iso = (now + timedelta(days=5)).isoformat().replace("+00:00", "Z")
        payload = make_usage_payload(
            weekly_fraction=0.80,
            reset_iso=reset_iso,
            five_h_fraction=0.0,
            five_h_disabled=True,
        )
        snap = claude_review.parse_usage_snapshot(payload, now)
        self.assertEqual(snap.status, "ok")
        self.assertTrue(snap.five_hour_disabled)
        ladder = claude_review.resolve_claude_ladder(self.catalog)
        dec = claude_review.decide_quota_routing(
            mode="code-audit",
            requested_tier="auto",
            pinned_model=None,
            force=False,
            fallback_gemini=False,
            reserve_fraction=0.10,
            quota=snap,
            ladder=ladder,
            gemini_fallback=None,
        )
        self.assertEqual(dec.action, "run_claude")

    def test_secret_scrubber_blocks_before_writing_or_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            save_dir = tmp_path / "save"
            called = False

            def fake_runner(**kwargs):
                nonlocal called
                called = True
                return {"status": "SUCCESS", "_returncode": 0, "response": "ok"}

            leaky_packet = (
                "config snippet\n"
                + "https://discord.com/api/"
                + "webhooks/000000000000000000/synthetic_test_token_value\n"
            )
            code, _, err = claude_review.execute_review(
                make_args(mode="code-audit"),
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.0),
                agy_runner=fake_runner,
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input=leaky_packet,
            )
            self.assertEqual(code, 3)
            self.assertFalse(called)
            self.assertIn("Discord webhook URL", err)
            self.assertNotIn("synthetic_test_token_value", err)
            self.assertEqual(list(save_dir.glob("*")), [])
            self.assertFalse((data_dir / "model_catalog_cache.json").exists())

    def test_boundary_validation_provider_guards_timeout_and_failover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            save_dir = tmp_path / "save"
            now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
            reset_iso = (now + timedelta(days=3.5)).isoformat().replace("+00:00", "Z")

            # NaN reserve_pct rejected cleanly
            code, _, err = claude_review.execute_review(
                make_args(reserve_pct=float("nan")),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.08, reset_iso=reset_iso),
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Check NaN reserve",
            )
            self.assertEqual(code, 2)
            self.assertIn("finite", err)

            # Malformed 5h with weekly=0 still hard-blocks even with --force
            code, _, err = claude_review.execute_review(
                make_args(force=True),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.0, five_h_fraction="bad", reset_iso=reset_iso),
                agy_runner=lambda **kw: {"status": "SUCCESS", "_returncode": 0, "response": "should not run"},
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Check weekly 0 with bad 5h",
            )
            self.assertEqual(code, 2)
            self.assertIn("exhausted", err)

            # Malformed active 5h with healthy weekly blocks silently unless --force
            code, _, err = claude_review.execute_review(
                make_args(force=False),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.80, five_h_fraction="bad", reset_iso=reset_iso),
                agy_runner=lambda **kw: {"status": "SUCCESS", "_returncode": 0, "response": "should not run"},
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Check healthy weekly with bad active 5h",
            )
            self.assertEqual(code, 2)
            self.assertIn("five_hour_quota_unavailable", err)

            # CLAUDE_REVIEW_TIER_MAP cannot route tie-breaker to Gemini
            with patch.dict(os.environ, {"CLAUDE_REVIEW_TIER_MAP": json.dumps({"deep": "gemini-4-neon-xhigh"})}):
                code, _, err = claude_review.execute_review(
                    make_args(mode="tie-breaker"),
                    now_fn=lambda: now,
                    models_fetcher=lambda _b: self.catalog,
                    usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.70, reset_iso=reset_iso),
                    data_dir=data_dir,
                    save_dir=save_dir,
                    packet_input="Reject Gemini tier override",
                )
            self.assertEqual(code, 2)
            self.assertIn("Claude model", err)

            # Claude model cannot be passed as --fallback-model
            code, _, err = claude_review.execute_review(
                make_args(fallback_gemini=True, fallback_model="claude-sonnet-5-5-medium"),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.0, reset_iso=reset_iso),
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Reject Claude fallback",
            )
            self.assertEqual(code, 2)
            self.assertIn("non-Claude", err)

            # Gemini model cannot be pinned on --mode tie-breaker
            code, _, err = claude_review.execute_review(
                make_args(mode="tie-breaker", model="gemini-4-neon-xhigh"),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.70, reset_iso=reset_iso),
                data_dir=data_dir,
                save_dir=save_dir,
                packet_input="Reject Gemini on tie-breaker",
            )
            self.assertEqual(code, 2)
            self.assertIn("tie-breaker", err)

            # TimeoutExpired is handled cleanly, saves packet, and logs outcome="timeout"
            save_timeout_dir = tmp_path / "save_timeout"
            code, _, err = claude_review.execute_review(
                make_args(mode="code-audit", timeout=5),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.70, reset_iso=reset_iso),
                agy_runner=lambda **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("agy", 5)),
                data_dir=data_dir,
                save_dir=save_timeout_dir,
                packet_input="Check timeout handling",
            )
            self.assertEqual(code, 1)
            self.assertIn("timed out", err)
            self.assertEqual(len(list(save_timeout_dir.glob("claude-review-packet-*.md"))), 1)

            # Successful runtime quota failover leaves zero orphan saved packets
            save_failover_dir = tmp_path / "save_failover"

            def quota_then_gemini(*, spec, **kw):
                if "claude" in spec.model_id:
                    return {"status": "ERROR", "_returncode": 1, "error": "weekly quota exhausted"}
                return {"status": "SUCCESS", "_returncode": 0, "response": "Gemini failover ok", "num_turns": 1, "usage": {}}

            code, out, _ = claude_review.execute_review(
                make_args(mode="code-audit", fallback_gemini=True),
                now_fn=lambda: now,
                models_fetcher=lambda _b: self.catalog,
                usage_fetcher=lambda _b: make_usage_payload(weekly_fraction=0.70, reset_iso=reset_iso),
                agy_runner=quota_then_gemini,
                data_dir=data_dir,
                save_dir=save_failover_dir,
                packet_input="Check runtime failover cleanup",
            )
            self.assertEqual(code, 0)
            self.assertIn("Gemini failover ok", out)
            self.assertEqual(list(save_failover_dir.glob("*")), [])

    def test_default_agy_runner_flags_isolation_and_no_danger_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "screen.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            captured: list[tuple[list[str], str]] = []

            def fake_subproc(cmd, **kwargs):
                captured.append((list(cmd), str(kwargs.get("cwd"))))
                self.assertEqual(kwargs.get("stdin"), subprocess.DEVNULL)
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "SUCCESS", "response": "ok"}), stderr="")

            with patch.object(claude_review.subprocess, "run", side_effect=fake_subproc):
                res_text = claude_review.default_agy_runner(
                    agy_bin="agy",
                    spec=claude_review.ModelSpec("claude-sonnet-5-5-medium"),
                    prompt_text="Review text",
                    attachments=[],
                    timeout_sec=30,
                )
                self.assertEqual(res_text["status"], "SUCCESS")
                cmd_text, cwd_text = captured[-1]
                self.assertNotIn("--dangerously-skip-permissions", cmd_text)
                self.assertNotIn("--add-dir", cmd_text)
                self.assertIn("--sandbox", cmd_text)
                self.assertFalse(Path(cwd_text).exists())

                res_img = claude_review.default_agy_runner(
                    agy_bin="agy",
                    spec=claude_review.ModelSpec("claude-sonnet-5-5-medium"),
                    prompt_text="Review UI",
                    attachments=[img],
                    timeout_sec=30,
                )
                self.assertEqual(res_img["status"], "SUCCESS")
                cmd_img, cwd_img = captured[-1]
                self.assertNotIn("--dangerously-skip-permissions", cmd_img)
                self.assertIn("--add-dir", cmd_img)
                self.assertFalse(Path(cwd_img).exists())


class OutboundHookTests(unittest.TestCase):
    def test_read_file_and_shell_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            big_file = tmp_path / "big.py"
            big_file.write_text("\n".join(f"line {i}" for i in range(400)) + "\n", encoding="utf-8")

            # Untargeted read on Claude -> deny
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": tmp,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(big_file)}},
            })
            self.assertEqual(res["decision"], "deny")

            # Targeted <=350 line slice on Claude -> allow
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": tmp,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(big_file), "StartLine": 1, "EndLine": 250}},
            })
            self.assertEqual(res["decision"], "allow")

            # Full read on Gemini -> allow
            res = run_hook({
                "modelName": "gemini-4-neon-xhigh",
                "cwd": tmp,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(big_file)}},
            })
            self.assertEqual(res["decision"], "allow")

            # Large sed -n range -> deny; small sed -n range -> allow
            res = run_hook({
                "modelName": "claude-opus-5-5-medium",
                "cwd": tmp,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": f"sed -n '1,390p' {big_file}"}},
            })
            self.assertEqual(res["decision"], "deny")

            res = run_hook({
                "modelName": "claude-opus-5-5-medium",
                "cwd": tmp,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": f"sed -n '1,50p' {big_file}"}},
            })
            self.assertEqual(res["decision"], "allow")

            # Multiple -e expressions summing > 350 lines -> deny
            res = run_hook({
                "modelName": "claude-opus-5-5-medium",
                "cwd": tmp,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": f"sed -n -e '1,50p' -e '51,400p' {big_file}"}},
            })
            self.assertEqual(res["decision"], "deny")

    def test_invoke_subagent_model_rewrites(self) -> None:
        # Omitted Model on research -> rewrite to flash
        res = run_hook({
            "modelName": "claude-opus-5-5-high",
            "cwd": os.getcwd(),
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "research", "Role": "Reader", "Prompt": "Find callers"}},
        })
        self.assertEqual(res, {"decision": "allow", "overwrite": {"Model": "flash"}})

        # Inherit Model on egm-design -> rewrite to pro
        res = run_hook({
            "modelName": "claude-sonnet-5-5-medium",
            "cwd": os.getcwd(),
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "egm-design", "Model": "inherit", "Role": "Critic", "Prompt": "Review"}},
        })
        self.assertEqual(res, {"decision": "allow", "overwrite": {"Model": "pro"}})

        # Explicit flash untouched
        res = run_hook({
            "modelName": "claude-sonnet-5-5-medium",
            "cwd": os.getcwd(),
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "egm-style", "Model": "flash", "Role": "Style", "Prompt": "Check"}},
        })
        self.assertEqual(res, {"decision": "allow"})

        # Gemini parent untouched
        res = run_hook({
            "modelName": "gemini-4-neon-xhigh",
            "cwd": os.getcwd(),
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Helper", "Prompt": "Run"}},
        })
        self.assertEqual(res, {"decision": "allow"})

    def test_git_diff_and_show_patch_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

            big_src = repo / "module.py"
            big_src.write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "module.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            # Modify 420 lines (exceeds 350)
            big_src.write_text("\n".join(f"line_{i} = {i}" for i in range(420)) + "\n", encoding="utf-8")

            # Raw `git diff` > 350 lines on Claude -> deny
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git diff"}},
            })
            self.assertEqual(res["decision"], "deny")

            # `git diff --stat` -> allow
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git diff --stat"}},
            })
            self.assertEqual(res["decision"], "allow")

            # Piped `git diff | grep line_419` -> allow
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git diff | grep line_419"}},
            })
            self.assertEqual(res["decision"], "allow")

            # Commit small 20-line file -> `git show HEAD` allowed
            small = repo / "small.py"
            small.write_text("\n".join(f"s_{i} = {i}" for i in range(20)) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "small.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "small"], cwd=repo, check=True)
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git show HEAD"}},
            })
            self.assertEqual(res["decision"], "allow")

            # Regression guards: --output never written by probe, --exit-code / --no-index / --stat :blob / --patch-with-stat
            out_target = repo / "must_not_exist.txt"
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": f"git diff --output={out_target}"}},
            })
            self.assertEqual(res["decision"], "deny")
            self.assertFalse(out_target.exists())

            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git diff --exit-code"}},
            })
            self.assertEqual(res["decision"], "deny")

            other_big = repo / "other.py"
            other_big.write_text("\n".join(f"other_{i} = {i}" for i in range(420)) + "\n", encoding="utf-8")
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": f"git diff --no-index {small} {other_big}"}},
            })
            self.assertEqual(res["decision"], "deny")

            # Large staged blob with --stat :path still prints full blob -> deny
            subprocess.run(["git", "add", "other.py"], cwd=repo, check=True)
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git show --stat :other.py"}},
            })
            self.assertEqual(res["decision"], "deny")

            # Large commit with --patch-with-stat -> deny
            subprocess.run(["git", "commit", "-q", "-m", "big"], cwd=repo, check=True)
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git log -1 --patch-with-stat"}},
            })
            self.assertEqual(res["decision"], "deny")

            # Regression guards: --unified --cached, --stat -U0, blob OID, multiple blobs, caller -c fsmonitor
            big_oid = subprocess.check_output(["git", "rev-parse", "HEAD:other.py"], cwd=repo, text=True).strip()
            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": f"git show --stat {big_oid}"}},
            })
            self.assertEqual(res["decision"], "deny")

            res = run_hook({
                "modelName": "claude-sonnet-5-5-medium",
                "cwd": str(repo),
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git show --stat HEAD:other.py HEAD:small.py"}},
            })
            self.assertEqual(res["decision"], "deny")

            big_src.write_text("\n".join(f"line_{i} = {i}" for i in range(420)) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "module.py"], cwd=repo, check=True)
            for cmd in (
                "git diff --unified --cached",
                "git diff --cached --stat -U0",
                "git -c core.fsmonitor=true diff --cached",
            ):
                res = run_hook({
                    "modelName": "claude-sonnet-5-5-medium",
                    "cwd": str(repo),
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                })
                self.assertEqual(res["decision"], "deny", f"Expected deny for: {cmd}")


if __name__ == "__main__":
    unittest.main()
