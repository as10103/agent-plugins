---
name: bulk-reader
description: >-
  Claude-only token saver: offload reading large files (>350 lines) or multi-file
  exploration to the `shunt-bulk-reader` Flash subagent. Activate when running on
  a `claude-*` model and blocked by the claude-shunt hook or exploring large files.
  Do NOT activate on Gemini models.
---

# Bulk Reader (`claude-shunt`)

Offload heavy file I/O to the `shunt-bulk-reader` Flash subagent so raw multi-hundred-line files never bloat Claude's context window.

## When to Use
* Any time the `claude-shunt` hook blocks an untargeted `read_file` or shell dump (`cat`/`less`/`more`/`head`/`tail`) on a file exceeding `SHUNT_MIN_LINES` (default: 350 lines).
* Proactively whenever you are running on a `claude-*` model and need to understand or answer a question across one or more large files.

## How to Invoke

Call `invoke_subagent` with:
* **`TypeName`**: `"shunt-bulk-reader"`
* **`Model`**: `"flash"`
* **`Role`**: `"Bulk File Reader"`
* **`Prompt`**: Include the exact absolute file path(s) and a sharp, specific question (ask for exact line numbers if you plan to edit afterward).

Example prompt:
```text
Files:
- /abs/path/to/src/service.ts
- /abs/path/to/src/handler.ts

Question:
How are auth tokens validated and refreshed? List exact function names, call chain, and L<start>-L<end> line ranges.
```

## Follow-Up Questions
If you have a second question about the same files, message the existing `shunt-bulk-reader` subagent via `send_message` using its `conversationId` (or launch a fresh one)—either way the raw file contents stay out of Claude's context.

## When NOT to Delegate (Do Directly on Claude)
* **Before making edits:** Never edit blind from a summary. Use the `L<start>-L<end>` ranges returned by `shunt-bulk-reader` to issue a **targeted** `read_file(Path=..., StartLine=..., EndLine=...)` covering `<= 350` lines—targeted reads pass straight through the hook.
* **Subtle debugging & safety-critical logic:** Concurrency/race conditions, security bugs, and tricky state transitions require reading the relevant targeted slice directly on Claude.
* **Small files (`<= 350` lines):** Read them directly with `read_file`.
