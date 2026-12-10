#!/usr/bin/env python3
"""Antigravity PreToolUse hook for claude-shunt (stateless v2.0).

Activates ONLY when the active model matches `claude-*` (or a Claude display name).
Blocks or redirects high-burn operations on Claude:
- Untargeted `read_file`/`view_file` calls and raw shell dumps (`cat`, `less`,
  `more`, `bat`, `nl`, `head`, `tail`, `sed`) exceeding SHUNT_MIN_LINES (default: 350).
- Large unpiped `git diff` / `git show` / `git log -p` patch dumps (> SHUNT_MIN_LINES
  changed lines), probed safely via `--no-ext-diff --no-textconv --numstat`.
- `invoke_subagent` calls omitting `Model` or passing `"inherit"`, rewriting them
  to `"flash"` (`shunt-*`, `research`, `browser`) or `"pro"` (`egm-*`, `self`, etc.)
  so Claude never spawns parallel Claude child agents by accident.

Allows through immediately:
- Any non-Claude model (Gemini, Flash, Pro, Orchestrator, etc.).
- Targeted line-range reads (span <= SHUNT_MIN_LINES).
- Piped/filtered shell commands, summary git commands (`--stat`, `--name-only`, etc.),
  media/binary files, and Antigravity instruction files (SKILL.md, AGENTS.md).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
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

# Agents whose subagent tasks are I/O or lookup oriented and belong on Flash
FLASH_SUBAGENT_EXACT = {"research", "browser"}

# Match claude-* slugs and Claude display names (future-proof across versions/tiers)
CLAUDE_MODEL_RE = re.compile(r"(?:^|[/\s])claude(?:[-_\s]|$)", re.IGNORECASE)

# Git summary flags that suppress patch output unless -p/--patch is also supplied
GIT_SUMMARY_FLAGS = {
    "--stat", "--shortstat", "--numstat", "--dirstat", "--summary",
    "--name-only", "--name-status", "--raw",
    "-s", "--no-patch", "--quiet", "-q",
}
GIT_PATCH_FLAGS = {"-p", "--patch", "-u", "--cc", "--patch-with-stat", "--patch-with-raw"}

# Git output-formatting and file-writing flags stripped when probing --numstat
GIT_STRIP_FLAGS_NO_VAL = {
    "-p", "--patch", "-u", "--cc", "-s", "--no-patch",
    "--patch-with-stat", "--patch-with-raw",
    "--stat", "--shortstat", "--numstat", "--dirstat", "--summary",
    "--name-only", "--name-status", "--raw", "--color", "--no-color",
    "--word-diff", "--no-ext-diff", "--ext-diff", "--textconv", "--no-textconv",
    "--oneline", "--abbrev-commit", "--no-abbrev-commit", "--exit-code", "--check",
}
GIT_STRIP_FLAGS_WITH_VAL = {
    "--format", "--pretty", "--output",
    "--output-indicator-new", "--output-indicator-old", "--output-indicator-context",
}
GIT_STRIP_FLAGS_OPT_INT_VAL = {"-U", "--unified"}
GIT_GLOBAL_FLAGS_WITH_VAL = {"-C", "-c", "--git-dir", "--work-tree"}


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


def allow_overwrite(overwrite: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps({"decision": "allow", "overwrite": overwrite}) + "\n")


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

        size = file_path.stat().st_size
        if size == 0:
            return 0

        # Quick binary sniff on the first 4KB
        with file_path.open("rb") as f:
            head = f.read(4096)
            if b"\x00" in head:
                return None

        lines = 0
        with file_path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                lines += chunk.count(b"\n")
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


def handle_invoke_subagent(args: dict[str, Any]) -> None:
    """Prevent Claude sessions from accidentally spawning inherited Claude subagents."""
    if os.environ.get("SHUNT_ALLOW_CLAUDE_SUBAGENTS", "").strip() == "1":
        allow()
        return

    # Act only on known flat {TypeName, Model} schema; fail open on unknown/array payloads
    if "Subagents" in args:
        allow()
        return
    type_name = args.get("TypeName")
    if not isinstance(type_name, str) or not type_name.strip():
        allow()
        return

    raw_model = args.get("Model")
    if raw_model is not None and (not isinstance(raw_model, str) or raw_model.strip().lower() not in ("", "inherit")):
        allow()
        return

    tn = type_name.strip().lower()
    target_model = "flash" if (tn.startswith("shunt-") or tn in FLASH_SUBAGENT_EXACT) else "pro"
    allow_overwrite({"Model": target_model})


def split_shell_segments(cmd: str) -> list[str]:
    """Split a shell command on &&, ||, and ; outside quotes (keeping piped commands intact)."""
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


def _check_sed_dump(tokens: list[str], cmd_cwd: str, min_lines: int) -> str | None:
    """Return deny reason if `sed` is a simple large print-range or full-file dump."""
    quiet = False
    in_place = False
    has_complex = False
    expressions: list[str] = []
    positionals: list[str] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            positionals.extend(tokens[i + 1 :])
            break
        if tok.startswith("-i") or tok == "--in-place" or tok.startswith("--in-place="):
            in_place = True
            i += 1
            continue
        if tok in ("-n", "--quiet", "--silent"):
            quiet = True
            i += 1
            continue
        if tok.startswith("-n") and len(tok) > 2:
            quiet = True
            expressions.append(tok[2:])
            i += 1
            continue
        if tok in ("-e", "--expression") and i + 1 < len(tokens):
            expressions.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--expression="):
            expressions.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok in ("-f", "--file"):
            has_complex = True
            break
        if tok.startswith("-"):
            i += 1
            continue
        positionals.append(tok)
        i += 1

    if in_place or has_complex:
        return None

    if expressions:
        file_args = positionals
    elif len(positionals) >= 2:
        expressions = [positionals[0]]
        file_args = positionals[1:]
    else:
        return None

    if not file_args:
        return None

    if quiet:
        parsed_ranges: list[tuple[int, int | None]] = []
        for expr in expressions:
            m = re.fullmatch(r"(\d+)\s*,\s*(\d+|\$)\s*p", expr.strip())
            if not m:
                return None
            start = int(m.group(1))
            end_raw = m.group(2)
            end = None if end_raw == "$" else int(end_raw)
            parsed_ranges.append((start, end))

        for raw in file_args:
            p = resolve_path(raw, cmd_cwd)
            cnt = count_text_lines(p)
            if cnt is None:
                continue
            total_span = 0
            for start, end in parsed_ranges:
                eff_end = cnt if end is None else min(end, cnt)
                eff_start = max(1, start)
                if eff_end >= eff_start:
                    total_span += eff_end - eff_start + 1
            if total_span > min_lines:
                return (
                    f"[claude-shunt] Blocked large `sed -n` read of {p.name} "
                    f"({total_span} lines > {min_lines}-line threshold). "
                    f"Delegate to `shunt-bulk-reader` via `invoke_subagent` "
                    f"(TypeName='shunt-bulk-reader', Model='flash'), or narrow the range to <= {min_lines} lines."
                )
        return None

    # Non-quiet `sed '' file` dumps the entire file untouched
    if len(expressions) == 1 and expressions[0].strip() == "":
        for raw in file_args:
            p = resolve_path(raw, cmd_cwd)
            cnt = count_text_lines(p)
            if cnt is not None and cnt > min_lines:
                return (
                    f"[claude-shunt] Blocked full `sed` dump of {p.name} "
                    f"({cnt} lines > {min_lines}-line threshold). "
                    f"Delegate reading large files to `shunt-bulk-reader` via `invoke_subagent` "
                    f"(TypeName='shunt-bulk-reader', Model='flash')."
                )
    return None


def _git_suppresses_patch(subcmd: str, opts: list[str]) -> bool:
    has_patch = any(
        o in GIT_PATCH_FLAGS or o == "--unified" or o.startswith("--unified=") or bool(re.fullmatch(r"-U\d*", o))
        for o in opts
    )
    if any(o in ("-s", "--no-patch", "-q", "--quiet") for o in opts) and not has_patch:
        return True
    has_summary = any(
        o in GIT_SUMMARY_FLAGS or o.startswith("--stat=") or o.startswith("--dirstat=")
        for o in opts
    )
    if subcmd == "log":
        return not has_patch
    if has_summary and not has_patch:
        return True
    return False


def _sanitize_git_numstat_args(subcmd: str, opts: list[str], pathspecs: list[str]) -> list[str]:
    cleaned: list[str] = []
    i = 0
    while i < len(opts):
        tok = opts[i]
        if tok in GIT_STRIP_FLAGS_NO_VAL:
            i += 1
            continue
        if tok in GIT_STRIP_FLAGS_OPT_INT_VAL:
            if i + 1 < len(opts) and opts[i + 1].isdigit():
                i += 2
            else:
                i += 1
            continue
        if tok in GIT_STRIP_FLAGS_WITH_VAL:
            i += 2
            continue
        if any(
            tok.startswith(p + "=")
            for p in (
                "--stat",
                "--dirstat",
                "--color",
                "--word-diff",
                "--unified",
                "--format",
                "--pretty",
                "--output",
                "--output-indicator-new",
                "--output-indicator-old",
                "--output-indicator-context",
            )
        ):
            i += 1
            continue
        if re.fullmatch(r"-U\d*", tok):
            i += 1
            continue
        cleaned.append(tok)
        i += 1
    out = ["--no-ext-diff", "--no-textconv", "--numstat"]
    if subcmd in ("show", "log"):
        out.append("--format=")
    out.extend(cleaned)
    if pathspecs:
        out.append("--")
        out.extend(pathspecs)
    return out


def _check_git_patch(tokens: list[str], cmd_cwd: str, min_lines: int) -> str | None:
    """Return deny reason if unpiped `git diff|show|log` emits > min_lines of patch/blob output."""
    if os.environ.get("SHUNT_ALLOW_RAW_GIT_DIFF", "").strip() == "1":
        return None

    repo_dir = cmd_cwd or os.getcwd()
    extra_globals: list[str] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            repo_dir = str(resolve_path(tokens[i + 1], repo_dir))
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            repo_dir = str(resolve_path(tok[2:], repo_dir))
            i += 1
            continue
        if tok in GIT_GLOBAL_FLAGS_WITH_VAL and i + 1 < len(tokens):
            extra_globals.extend([tok, tokens[i + 1]])
            i += 2
            continue
        if any(tok.startswith(p + "=") for p in ("--git-dir", "--work-tree")):
            extra_globals.append(tok)
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break

    if i >= len(tokens):
        return None

    subcmd = tokens[i]
    if subcmd not in ("diff", "show", "log"):
        return None

    rest = tokens[i + 1 :]
    if "--" in rest:
        sep_idx = rest.index("--")
        opts = rest[:sep_idx]
        pathspecs = rest[sep_idx + 1 :]
    else:
        opts = rest
        pathspecs = []

    # Place safety overrides AFTER caller-supplied globals so -c cannot re-enable fsmonitor/ext-diff
    base_git = [
        "git",
        "--no-pager",
        *extra_globals,
        "-c",
        "core.fsmonitor=false",
        "-c",
        "diff.external=",
        "-C",
        repo_dir,
    ]

    # Check `git show` blob arguments (OIDs, :path, rev:path; git ignores --stat on blobs)
    if subcmd == "show":
        positionals = [o for o in opts if not o.startswith("-")]
        if positionals:
            blob_lines = 0
            blob_specs: list[str] = []
            non_blob_specs: list[str] = []
            for spec in positionals[:10]:
                try:
                    type_proc = subprocess.run(
                        [*base_git, "cat-file", "-t", spec],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=1.5,
                    )
                    if type_proc.returncode == 0 and type_proc.stdout.strip() == "blob":
                        blob_specs.append(spec)
                        sz_proc = subprocess.run(
                            [*base_git, "cat-file", "-s", spec],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            timeout=1.5,
                        )
                        if sz_proc.returncode == 0:
                            byte_len = parse_int(sz_proc.stdout.strip())
                            if byte_len is not None and byte_len > 500_000:
                                return (
                                    f"[claude-shunt] Blocked large `git show {spec}` blob ({byte_len} bytes). "
                                    f"Use a piped filter (`| grep`/`| head`) or targeted range instead."
                                )
                            blob_proc = subprocess.run(
                                [*base_git, "cat-file", "-p", spec],
                                stdin=subprocess.DEVNULL,
                                capture_output=True,
                                text=True,
                                timeout=1.5,
                            )
                            if blob_proc.returncode == 0:
                                cnt = blob_proc.stdout.count("\n")
                                if blob_proc.stdout and not blob_proc.stdout.endswith("\n"):
                                    cnt += 1
                                blob_lines += cnt
                                if blob_lines > min_lines:
                                    label = blob_specs[0] if len(blob_specs) == 1 else f"{len(blob_specs)} blobs"
                                    return (
                                        f"[claude-shunt] Blocked large `git show` blob dump ({label}: "
                                        f"{blob_lines} lines > {min_lines}-line threshold). "
                                        f"Pipe through `grep`/`sed -n` or inspect the working file via `shunt-bulk-reader`."
                                    )
                    else:
                        non_blob_specs.append(spec)
                except Exception:
                    return None
            if blob_specs and not non_blob_specs:
                return None

    if _git_suppresses_patch(subcmd, opts):
        return None

    probe_args = _sanitize_git_numstat_args(subcmd, opts, pathspecs)
    try:
        probe = subprocess.run(
            [*base_git, subcmd, *probe_args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        valid_codes = (0, 1) if subcmd == "diff" else (0,)
        if probe.returncode not in valid_codes:
            return None
        changed_lines = 0
        file_count = 0
        for row in probe.stdout.splitlines():
            parts = row.split("\t")
            if len(parts) < 3:
                continue
            file_count += 1
            added = parse_int(parts[0]) or 0
            deleted = parse_int(parts[1]) or 0
            changed_lines += added + deleted
        if changed_lines > min_lines:
            return (
                f"[claude-shunt] Blocked large `git {subcmd}` patch "
                f"({changed_lines} changed lines across {file_count} files > {min_lines}-line threshold). "
                f"Inspect summary first with `git {subcmd} --stat`, narrow to a single file (`-- path/to/file`), "
                f"or use `shunt-bulk-reader` for large file context."
            )
    except Exception:
        return None
    return None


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

        elif binary == "sed":
            reason = _check_sed_dump(tokens, cmd_cwd, min_lines)
            if reason:
                deny(reason)
                return

        elif binary == "git":
            reason = _check_git_patch(tokens, cmd_cwd, min_lines)
            if reason:
                deny(reason)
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
        elif tool_name == "invoke_subagent":
            handle_invoke_subagent(args)
        else:
            allow()
    except Exception:
        # Fail open so the hook never blocks normal agent operation on unexpected input
        allow()


if __name__ == "__main__":
    main()
