---
name: claude-reviewer
description: >-
  Run a single, user-approved, quota-governed Claude review (`arch-simplify`,
  `ui-critique`, `tie-breaker`, or `code-audit`) from a Gemini/Orchestrator
  session using `claude_review.py`, dynamic `agy models` discovery, secret
  scrubbing, and strict 1-turn packet isolation. Never run multi-reviewer
  Claude sweeps or call Claude without explicit user approval.
---

# Claude Reviewer (`claude-shunt`)

Call Claude **surgically and only with explicit user approval** from a Gemini or Orchestrator session—spending zero Claude quota on file hunting, boilerplate, or routine sweeps (which stay on Gemini or read-only Codex).

## Mandatory Guardrails

1. **Single User-Approved Prompt Only**: Never run automated multi-reviewer Claude sweeps (`egm` style) or retry loops against Claude. Present the preflight quota status and get explicit user approval before invoking `claude_review.py` without `--preflight`.
2. **Preflight First (`0` LLM tokens)**: Run `--preflight` first so you can tell the user the exact remaining `3p-weekly` %, reset time, and which model tier will run (`fast` / `standard` / `deep` / `max`).
3. **Strict Self-Contained Packet Mode (`< 15 KB` ideal, `100 KB` max)**: Assemble a clean Markdown packet containing ONLY:
   - Goal & non-negotiable invariants
   - Relevant `git diff` / code slices with `file:line` context (prepared by Gemini/Flash)
   - Concrete failing test, error output, or the two contested options
   - 1–3 sharp questions
   Never dump whole large files, `AGENTS.md`, or credentials into the packet.
4. **Preserve `tie-breaker` Independence**: On `--mode tie-breaker`, Gemini fallback is automatically disabled—if Claude quota is `0%` or below the `10%` reserve floor (without `--force`), `claude_review.py` saves the `0600` scrubbed packet to `/tmp` so the user can review or paste it into `claude.ai` manually.

## Locating the Script Portably

Resolve `SCRIPT` relative to this skill or installed plugin path without hardcoding usernames:

```bash
SCRIPT=""
for cand in \
  "${HOME}/.gemini/config/plugins/claude-shunt/scripts/claude_review.py" \
  ".agents/plugins/claude-shunt/scripts/claude_review.py"; do
  if [ -f "$cand" ]; then
    SCRIPT="$cand"
    break
  fi
done
```

## Review Modes & Default Tiers

| Mode | When to Use | Default Tier | Attachments |
| :--- | :--- | :--- | :--- |
| `arch-simplify` | `design-spec-collab` Step 4a: cut subsystems/complexity before building | `deep` | No |
| `ui-critique` | `design-spec-collab` Step 4b: layout, hierarchy, contrast, UX friction | `standard` | Optional `--attach <img/pdf>` |
| `tie-breaker` | `codex-build-collab` Step 4.2: resolve contested Gemini-vs-Codex tradeoff | `deep` | No |
| `code-audit` | Explicit user request for high-stakes logic/security review (including repos where Codex is off-limits) | `standard` | No |

## Dynamic Model Discovery & Quota Governor

`claude_review.py` **never hardcodes model version strings or codenames**. It queries `agy --output-format json models` (cached 24h in `PLUGIN_DATA` / `~/.cache/claude-shunt`, auto-invalidated on unknown-model errors), maps the live catalog structurally into `fast`, `standard`, `deep`, and `max` (and resolves the frontier Gemini fallback), then enforces:

1. **Exhaustion (`0%` `3p-weekly` or active `0%` `3p-5h`)**: Hard block (cannot be bypassed with `--force`). Saves `0600` scrubbed packet (exit `2`) or runs Gemini fallback if `--fallback-gemini` is passed on non-`tie-breaker` modes.
2. **Reserve Floor (`< 10%` `3p-weekly`, configurable via `--reserve-pct`)**: Blocks unless `--force` is explicitly approved.
3. **Pace & Low-Quota Step-Down (`pace_delta < -10%` or `< 25%` remaining, unless `--force`)**: Steps down one rung (`max -> deep -> standard -> fast`); `max` also steps down to `deep` whenever `pace_delta < 0`.

## Workflow

1. **Check live quota upfront**:

```bash
python3 "$SCRIPT" --preflight --mode arch-simplify
```

2. **Ask the user concisely in regular chat**, citing the live `3p-weekly` %, resolved model, and review question. Wait for explicit confirmation.

3. **Assemble the scrubbed packet** (for example in `/tmp/review-packet.md`, removing it when done) and run once:

```bash
python3 "$SCRIPT" --mode arch-simplify --packet-file /tmp/review-packet.md
```

- Add `--attach /path/to/mockup.png` for `ui-critique` screenshots/diagrams.
- Add `--fallback-gemini` only if the user opted in to Gemini fallback on non-`tie-breaker` reviews when Claude quota is blocked.
- Standard output receives **only** the clean review text; standard error prints a single-line token & quota delta receipt (`3p-weekly` before/after) and writes a metadata-only record to `usage_ledger.jsonl`.
- Exit code `2` means quota blocked execution cleanly and printed the path to the saved `0600` scrubbed packet; exit code `3` means the pre-flight secret scrubber caught a credential and aborted before writing or calling any model.
