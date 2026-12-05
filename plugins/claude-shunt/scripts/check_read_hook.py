#!/usr/bin/env python3
"""Antigravity PreToolUse hook for claude-shunt.

Activates ONLY when the active model matches `claude-*` (or a Claude display name).
Blocks untargeted full-file reads and raw shell file dumps exceeding SHUNT_MIN_LINES
(default: 350), redirecting Claude to the `shunt-bulk-reader` Flash subagent.

Allows through:
- Any non-Claude model (Gemini, Flash, Orchestrator, etc.) — also prevents loops
  when `shunt-bulk-reader` runs on Flash.
- Targeted line-range reads (span <= SHUNT_MIN_LINES).
- Piped/filtered shell commands (e.g., `cat big.py | grep foo`).
- Binary/media files and Antigravity instruction files (SKILL.md, AGENTS.md).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

DEFAULT_MIN_LINES = 350

# Binary/media extensions handled natively by read_file (never shunt these)
MEDIA_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tiff", ".heic",
    ".pdf", ".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac",
    ".mp4", ".mov", ".avi", ".mkv", ".webm",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".woff", ".woff2", ".ttf", ".otf",
}

# Instruction/rule filenames that should always be readable directly
ALWAYS_ALLOW_BASENAMES = {
    "SKILL.md",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
}

# Shell commands that dump file contents to stdout
FULL_DUMP_CMDS = {"cat", "less", "more", "bat", "nl"}
SLICE_DUMP_CMDS = {"head", "tail"}

# Match claude-* slugs and Claude display names (future-proof across versions/tiers)
CLAUDE_MODEL_RE = re.compile(r"(?:^|[/\s])claude(?:[-_\s]|$)", re.IGNORECASE)


def get_min_lines() -> int:
    raw = os.environ.get("SHUNT_MIN_LINES", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MIN_LINES


def is_claude_model(model_name: str) -> bool:
    if os.environ.get("SHUNT_FORCE_CLAUDE", "").strip() == "1":
        return True
    if not model_name:
        return False
    return bool(CLAUDE_MODEL_RE.search(model_name.strip()))


def allow() -> None:
    sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")


def deny(reason: str) -> None:
    sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}) + "\n")


def count_text_lines(file_path: Path) -> int | None:
    """Return total line count of a readable text file, or None if binary/unreadable."""
    try:
        if not file_path.is_file():
            return None
        if file_path.suffix.lower() in MEDIA_EXTENSIONS:
            return None
        if file_path.name in ALWAYS_ALLOW_BASENAMES:
            return None

        # Quick binary sniff on the first 4KB
        with file_path.open("rb") as f:
            head = f.read(4096)
            if b"\x00" in head:
                return None

        lines = 0
        with file_path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                lines += chunk.count(b"\n")
            if file_path.stat().st_size > 0 and not head.endswith(b"\n"):
                # Handle last line without trailing newline accurately
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    lines += 1
        return lines
    except OSError:
        return None


def resolve_path(raw_path: str, cwd: str) -> Path:
    p = Path(os.path.expanduser(raw_path))
    if not p.is_absolute() and cwd:
        p = Path(cwd) / p
    return p


def parse_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def handle_file_read(args: dict[str, Any], cwd: str, min_lines: int) -> None:
    raw_path = args.get("Path") or args.get("AbsolutePath") or args.get("path") or ""
    if not isinstance(raw_path, str) or not raw_path.strip():
        allow()
        return

    file_path = resolve_path(raw_path.strip(), cwd)
    total_lines = count_text_lines(file_path)
    if total_lines is None or total_lines <= min_lines:
        allow()
        return

    start_line = parse_int(args.get("StartLine") or args.get("startLine"))
    end_line = parse_int(args.get("EndLine") or args.get("endLine"))

    effective_start = max(1, start_line) if start_line is not None else 1
    effective_end = min(total_lines, end_line) if end_line is not None else total_lines
    requested_lines = max(0, effective_end - effective_start + 1)

    # Allow targeted line-range reads (e.g., inspecting a specific function before editing)
    if requested_lines <= min_lines:
        allow()
        return

    deny(
        f"[claude-shunt] Blocked untargeted read of {file_path.name} "
        f"({total_lines} lines > {min_lines}-line threshold; requested {requested_lines} lines). "
        f"To save Claude context tokens, delegate reading this file to the `shunt-bulk-reader` "
        f"subagent via `invoke_subagent` (TypeName='shunt-bulk-reader', Model='flash') with your "
        f"specific question, OR re-issue `read_file` with a targeted StartLine/EndLine range "
        f"(<= {min_lines} lines) if you already know the exact section to edit. "
        f"See the `bulk-reader` skill for details."
    )


def split_shell_segments(cmd: str) -> list[str]:
    """Split a shell command on &&, ||, and ; outside quotes (skipping piped segments)."""
    segments: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(cmd)

    while i < n:
        ch = cmd[i]
        if escaped:
            current.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            current.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            current.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            current.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch == ";":
                segments.append("".join(current).strip())
                current = []
                i += 1
                continue
            if cmd[i : i + 2] in ("&&", "||"):
                segments.append("".join(current).strip())
                current = []
                i += 2
                continue
        current.append(ch)
        i += 1

    tail = "".join(current).strip()
    if tail:
        segments.append(tail)
    return segments


def has_unquoted_pipe(segment: str) -> bool:
    in_single = False
    in_double = False
    escaped = False
    for ch in segment:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == "|" and not in_single and not in_double:
            return True
    return False


def parse_slice_limit(tokens: list[str]) -> tuple[int | None, list[str]]:
    """Extract requested line count and file paths for `head` or `tail`."""
    # Default Unix head/tail limit is 10 lines
    limit: int | None = 10
    files: list[str] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            files.extend(tokens[i + 1 :])
            break
        if tok in ("-n", "--lines") and i + 1 < len(tokens):
            val = tokens[i + 1].strip()
            if val.startswith("+"):
                # e.g., `tail -n +1` dumps from line 1 to EOF
                limit = None
            else:
                parsed = parse_int(val.lstrip("-"))
                limit = parsed if parsed is not None else None
            i += 2
            continue
        if tok.startswith("-n") and len(tok) > 2:
            val = tok[2:]
            limit = None if val.startswith("+") else parse_int(val.lstrip("-"))
            i += 1
            continue
        if tok.startswith("--lines="):
            val = tok.split("=", 1)[1]
            limit = None if val.startswith("+") else parse_int(val.lstrip("-"))
            i += 1
            continue
        if re.fullmatch(r"-\d+", tok):
            limit = parse_int(tok[1:])
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        files.append(tok)
        i += 1
    return limit, files


def handle_run_command(args: dict[str, Any], cwd: str, min_lines: int) -> None:
    cmd = args.get("CommandLine") or args.get("command") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        allow()
        return

    cmd_cwd = args.get("Cwd") or cwd

    for segment in split_shell_segments(cmd):
        # Piped commands (e.g., `cat big.py | grep foo`) are targeted reads — allow them
        if not segment or has_unquoted_pipe(segment):
            continue

        try:
            tokens = shlex.split(segment)
        except ValueError:
            continue

        # Strip leading VAR=val env assignments and sudo
        while tokens and (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]) or tokens[0] == "sudo"):
            tokens.pop(0)
        if not tokens:
            continue

        binary = os.path.basename(tokens[0])

        if binary in FULL_DUMP_CMDS:
            file_args = [t for t in tokens[1:] if not t.startswith("-") and t != "--"]
            large_files: list[tuple[str, int]] = []
            combined_lines = 0
            for raw in file_args:
                p = resolve_path(raw, cmd_cwd)
                cnt = count_text_lines(p)
                if cnt is not None:
                    combined_lines += cnt
                    if cnt > min_lines:
                        large_files.append((p.name, cnt))
            if large_files or (len(file_args) > 1 and combined_lines > min_lines):
                summary = (
                    ", ".join(f"{name} ({cnt} lines)" for name, cnt in large_files)
                    if large_files
                    else f"{len(file_args)} files ({combined_lines} combined lines)"
                )
                deny(
                    f"[claude-shunt] Blocked `{binary}` dump of {summary} "
                    f"(exceeds {min_lines}-line threshold). "
                    f"Delegate reading large files to `shunt-bulk-reader` via `invoke_subagent` "
                    f"(TypeName='shunt-bulk-reader', Model='flash'), or use a piped search "
                    f"(e.g., `grep`/`rg`) or targeted `read_file` with StartLine/EndLine."
                )
                return

        elif binary in SLICE_DUMP_CMDS:
            limit, file_args = parse_slice_limit(tokens)
            # If limit is explicitly <= min_lines (including default 10), allow it
            if limit is not None and limit <= min_lines:
                continue
            for raw in file_args:
                p = resolve_path(raw, cmd_cwd)
                cnt = count_text_lines(p)
                if cnt is not None and cnt > min_lines:
                    deny(
                        f"[claude-shunt] Blocked large `{binary}` read of {p.name} "
                        f"({cnt} lines > {min_lines}-line threshold). "
                        f"Delegate to `shunt-bulk-reader` via `invoke_subagent` "
                        f"(TypeName='shunt-bulk-reader', Model='flash'), or narrow the slice "
                        f"to <= {min_lines} lines."
                    )
                    return

    allow()


def main() -> None:
    try:
        raw_input = sys.stdin.read()
        if not raw_input.strip():
            allow()
            return

        payload = json.loads(raw_input)
        model_name = str(payload.get("modelName") or "")

        # Gate strictly to claude-* models; non-Claude sessions (including Flash subagents) pass immediately
        if not is_claude_model(model_name):
            allow()
            return

        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "").lower()
        args = tool_call.get("args") or {}
        cwd = str(payload.get("cwd") or "")
        min_lines = get_min_lines()

        if tool_name in ("read_file", "view_file"):
            handle_file_read(args, cwd, min_lines)
        elif tool_name == "run_command":
            handle_run_command(args, cwd, min_lines)
        else:
            allow()
    except Exception:
        # Fail open so the hook never blocks normal agent operation on unexpected input
        allow()


if __name__ == "__main__":
    main()
