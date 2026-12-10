# agent-plugins

A collection of reusable custom plugins for **Google Antigravity**.

## Available Plugins

| Plugin | Path | Description |
| :--- | :--- | :--- |
| **[Claude Shunt](./plugins/claude-shunt)** | `plugins/claude-shunt` | Protects Claude quota via stateless `PreToolUse` shunting hooks (large reads, git/sed dumps, subagent inheritance) and a quota-governed, dynamic-model single-shot `claude-reviewer` skill. |

## Installing a Plugin

### Option 1: Install directly from GitHub via `agy` CLI

```bash
agy plugin install https://github.com/as10103/agent-plugins/tree/main/plugins/claude-shunt
```

- Installs `claude-shunt` directly from its subfolder URL in this repository into `~/.gemini/config/plugins/`.

### Option 2: Clone and install locally

```bash
git clone https://github.com/as10103/agent-plugins.git
agy plugin install ./agent-plugins/plugins/claude-shunt
```

- Clones the repository locally and installs the plugin for straightforward `git pull` updates.

### Option 3: Scope to a single repository

Copy `plugins/claude-shunt/` into your target project's `.agents/plugins/claude-shunt/` directory and commit it so Remote/Cloud Agent sessions pick it up automatically.

## Validating and Testing

```bash
agy plugin validate ./plugins/claude-shunt --strict
python3 -m unittest discover -s tests -v
```

- `agy plugin validate ... --strict`: Verifies the plugin manifest, hooks, skills, agents, and assets with zero errors or warnings.
- `python3 -m unittest ...`: Runs the deterministic hook, dynamic model discovery, secret scrubber, and multi-tick quota governor test suite.
