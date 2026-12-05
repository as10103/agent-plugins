# Claude Shunt (`claude-shunt`)

An Antigravity plugin inspired by Spotify Engineering's `shunt` approach for cutting Claude token consumption by offloading heavy I/O (large file reads and repetitive boilerplate generation) to lightweight Flash subagents.

## How It Works

1. **Claude-Only Gatekeeper (`hooks.json` + `scripts/check_read_hook.py`)**:
   - Inspects `modelName` on every `read_file`, `view_file`, and `run_command` tool call.
   - Immediately allows all non-Claude models (`gemini-*`, `flash`, Orchestrator on Gemini, etc.) with zero overhead.
   - When running on any `claude-*` model, blocks untargeted reads exceeding `SHUNT_MIN_LINES` (default: **350 lines**) and raw shell dumps (`cat`, `less`, `more`, `bat`, `nl`, or large `head`/`tail`) of large files.
   - Always allows targeted line-range reads (`StartLine`/`EndLine` span `<= 350` lines), piped searches (`cat file | grep ...`), media/binary files, and `SKILL.md`/`AGENTS.md`.
2. **Flash Worker Subagents (`agents/`)**:
   - `shunt-bulk-reader` (`model: flash`, read-only): Reads large files in full and returns concise, structured bullet points with exact symbol names and line ranges.
   - `shunt-code-writer` (`model: flash`, write-enabled): Reads reference files, writes repetitive boilerplate/tests/configs directly to disk, and replies with only a short 1–3 line receipt so Claude never pays tokens for generated boilerplate.
3. **Skills (`skills/`)**:
   - `bulk-reader` and `code-writer` teach Claude when to delegate vs. when to handle tasks directly (targeted edits, subtle debugging, concurrency/security-critical code).

## Configuration

Set `SHUNT_MIN_LINES` in your shell environment to change the line cutoff (default `350`):

```bash
export SHUNT_MIN_LINES=500
```
