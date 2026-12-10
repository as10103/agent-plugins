# Claude Shunt (`claude-shunt`)

An Antigravity plugin for preserving Claude quota across both workflows:

1. **Outbound Hook Guardrails (when chatting on Claude directly)** — blocks untargeted large reads, raw shell/git patch dumps, and accidental inherited-Claude subagent fan-outs.
2. **Inbound Single-Shot Reviewer (when working on Gemini/Orchestrator)** — lets Gemini drive codebase reading, diffs, and builds, while invoking Claude **only after explicit user approval** through a strict 1-turn scrubbed packet with live quota governance and dynamic model discovery.

## How It Works

### 1. Stateless Outbound Gatekeeper (`hooks.json` + `scripts/check_read_hook.py`)
- Inspects `modelName` on every `read_file`, `view_file`, `run_command`, and `invoke_subagent` `PreToolUse` call.
- Immediately allows all non-Claude models (`gemini-*`, `flash`, `pro`, Orchestrator, etc.) with zero overhead.
- When running on any `claude-*` model:
  - **File reads**: Blocks untargeted reads exceeding `SHUNT_MIN_LINES` (default `350`) and raw dumps (`cat`, `less`, `more`, `bat`, `nl`, large `head`/`tail`, or simple `sed -n` ranges), redirecting Claude to `shunt-bulk-reader` or targeted `<= 350`-line slices.
  - **Git patch dumps**: Probes unpiped `git diff`, `git show`, and `git log -p` using `--no-ext-diff --no-textconv --numstat` (fail-open, `1.5s` timeout) and blocks patches exceeding `350` changed lines while allowing `--stat`, `--name-only`, piped searches, and small diffs.
  - **Subagent inheritance guard**: Rewrites `invoke_subagent` calls that omit `Model` or pass `"inherit"` to `"flash"` (`shunt-*`, `research`, `browser`) or `"pro"` (`egm-*`, `self`, etc.), preventing accidental parallel Claude subagents.

### 2. Dynamic-Model Quota-Governed Reviewer (`skills/claude-reviewer/` + `scripts/claude_review.py`)
- **Zero hardcoded model versions or codenames**: Queries `agy --output-format json models` (cached 24h in `PLUGIN_DATA` / `~/.cache/claude-shunt`, auto-invalidated on unknown-model errors), dynamically builds the 4-rung Claude ladder (`fast`, `standard`, `deep`, `max`) plus frontier Gemini fallback from whatever models are live, and automatically adds `--effort` if a future model ID does not bake effort into its suffix.
- **Quota governor (`agy usage --json`)**:
  - **0% Exhaustion**: Hard block (cannot be bypassed with `--force`).
  - **< 10% Reserve Floor**: Blocks unless `--force` is passed (or `--fallback-gemini` on non-`tie-breaker` modes).
  - **Pace & Low-Quota Step-Down**: Steps down one rung when `pace_delta < -10%` or weekly remaining `< 25%`, and caps `max` down to `deep` whenever `pace_delta < 0`.
  - **Packet Retention & Independence**: When blocked, saves the secret-scrubbed packet to a `0600` temp file (`exit 2`). `tie-breaker` never falls back to Gemini so its independent critique stays intact.
- **1-Turn Packet Isolation & Secret Scrubber**: Runs `agy --print --output-format json --disable-slash-commands --sandbox` inside an empty `0700` temp directory (`cwd=run_dir`, `stdin=DEVNULL`), aborts before writing/calling if credentials or webhook URLs match, prints clean output to `stdout` and a 1-line receipt to `stderr`, and appends metadata-only telemetry to `usage_ledger.jsonl`.

### 3. Flash Worker Subagents & Skills
- `shunt-bulk-reader` (`model: flash`, read-only) + `bulk-reader` skill
- `shunt-code-writer` (`model: flash`, write-enabled) + `code-writer` skill
- `claude-reviewer` skill (`arch-simplify`, `ui-critique`, `tie-breaker`, `code-audit`)

## Usage & Environment Variables

```bash
python3 ~/.gemini/config/plugins/claude-shunt/scripts/claude_review.py --preflight
```

- Runs a zero-token preflight check printing live `3p-weekly` %, 7-day pace delta, dynamically discovered model ladder, and current tier resolutions.

```bash
python3 ~/.gemini/config/plugins/claude-shunt/scripts/claude_review.py --mode arch-simplify --packet-file /tmp/packet.md
```

- `--mode`: Selects the review rubric and default tier (`code-audit` / `ui-critique` default to `standard`; `arch-simplify` / `tie-breaker` default to `deep`).
- `--attach <path>`: Stages `.png`/`.jpg`/`.webp`/`.gif`/`.pdf` assets for `ui-critique` in the isolated temp run folder.
- `--fallback-gemini`: Fails over non-`tie-breaker` reviews to the dynamically discovered frontier Gemini model when Claude quota is blocked.
- `--force`: Uses reserve-floor quota (`< 10%`) or skips pace step-downs (never overrides `0%` exhaustion).
- `--refresh-models`: Bypasses the 24h `model_catalog_cache.json` and re-queries `agy models`.

Optional environment variables:

```bash
export SHUNT_MIN_LINES=500
export SHUNT_ALLOW_CLAUDE_SUBAGENTS=1
export SHUNT_ALLOW_RAW_GIT_DIFF=1
export CLAUDE_REVIEW_RESERVE_PCT=15
```

- `SHUNT_MIN_LINES`: Overrides the `350`-line threshold for read and diff gates.
- `SHUNT_ALLOW_CLAUDE_SUBAGENTS=1`: Disables the `invoke_subagent` `Model` rewrite.
- `SHUNT_ALLOW_RAW_GIT_DIFF=1`: Disables `git diff` / `git show` / `git log -p` size gating.
- `CLAUDE_REVIEW_RESERVE_PCT`: Adjusts the weekly reserve floor percentage (default `10`).
