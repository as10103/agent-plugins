# agent-plugins

A collection of reusable custom plugins for **Google Antigravity**.

## Available Plugins

| Plugin | Path | Description |
| :--- | :--- | :--- |
| **[Claude Shunt](./plugins/claude-shunt)** | `plugins/claude-shunt` | Cuts Claude token usage by routing large untargeted file reads (>350 lines) and repetitive boilerplate generation to Flash subagents. Auto-activates only on `claude-*` models. |

## Installing a Plugin

### Option 1: Install directly from GitHub via `agy` CLI
```bash
# Install claude-shunt directly from its subfolder URL in this repo
agy plugin install https://github.com/as10103/agent-plugins/tree/main/plugins/claude-shunt
```

### Option 2: Clone and install locally (easy `git pull` updates)
```bash
# Clone the repo locally
git clone https://github.com/as10103/agent-plugins.git

# Install the plugin into your global Antigravity config (~/.gemini/config/plugins/)
agy plugin install ./agent-plugins/plugins/claude-shunt
```

### Option 3: Scope to a single repository (works in Remote/Cloud Agent sessions too)
Copy `plugins/claude-shunt/` into your target project's `.agents/plugins/claude-shunt/` directory and commit it.

## Validating Plugins
```bash
# Validate a plugin before committing changes
agy plugin validate ./plugins/claude-shunt
```
