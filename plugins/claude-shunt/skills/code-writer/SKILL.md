---
name: code-writer
description: >-
  Claude-only token saver: offload writing repetitive boilerplate, unit tests,
  config scaffolding, or type stubs directly to disk via the `shunt-code-writer`
  Flash subagent using an existing reference file. Only use when running on a
  `claude-*` model; do NOT activate on Gemini models.
---

# Code Writer (`claude-shunt`)

Offload output-heavy, pattern-driven code generation to the `shunt-code-writer` Flash subagent so boilerplate is written **directly to disk** without consuming Claude input or output tokens.

## When to Use (Claude Models Only)
Use when creating predictable files whose structure can be copied from an existing reference file in the repository:
* Unit tests mirroring an existing test file
* Config/YAML/JSON scaffolding, schema definitions, or type stubs
* Repetitive CRUD handlers, fixtures, mocks, or migration boilerplate

## Requirements
Always supply **all three** inputs in the subagent prompt:
1. **Reference file path(s)**: At least one existing file whose style, imports, and conventions should be matched.
2. **Target file path(s)**: Exact path(s) to create or update on disk.
3. **Clear spec**: Exact behaviors, edge cases, names, and inputs/outputs required.

## How to Invoke

Call `invoke_subagent` with:
* **`TypeName`**: `"shunt-code-writer"`
* **`Model`**: `"flash"`
* **`Role`**: `"Boilerplate Code Writer"`
* **`Prompt`**: Provide the reference path(s), target path(s), and spec.

Example prompt:
```text
Reference file: /abs/path/to/tests/order_service_test.py
Target file: /abs/path/to/tests/user_service_test.py

Spec:
Write unit tests for UserService (defined in /abs/path/to/src/user_service.py) covering:
- create_user happy path and duplicate email ValueError
- get_user found vs None
- deactivate_user updates status and timestamp
Match fixtures, assertions, and naming conventions from order_service_test.py.
Write directly to disk and reply only with a 1-3 line summary (do not echo code).
```

## When NOT to Delegate (Write Directly on Claude)
* Novel architecture, complex algorithms, or ambiguous requirements with no reference pattern
* Subtle bug fixes, concurrency/thread-safety fixes, or security/auth-critical code
* Tiny edits (a few lines) where a direct `edit_file` is faster than delegating
