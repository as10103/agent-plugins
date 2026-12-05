# Agent Operating Rules (`agent-plugins`)

1. **No Build Code Before Explicit Confirmation**:
   - Review architecture, plugin structure, and design tradeoffs with the user first.
   - Present a concise recap of planned changes (why, how, and which files) and wait for explicit confirmation before writing code, pushing to GitHub, or modifying installed plugins.

2. **Same-Turn Write-Through Persistence**:
   - Never hold agreed design decisions only in chat memory. Write agreed specs and updates through to `README.md` or plugin documentation in the same turn.

3. **Credential & Secret Hygiene**:
   - This is a **public** repository. Never commit API keys, OAuth tokens, webhook URLs, personal machine paths, or private credentials anywhere in this repo.

4. **Plugin Validation Gate**:
   - Run `agy plugin validate plugins/<plugin-name>` before committing any plugin changes.
