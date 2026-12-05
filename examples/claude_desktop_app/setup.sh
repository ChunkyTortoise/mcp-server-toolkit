#!/usr/bin/env bash
# One-command Claude Desktop setup for mcp-server-toolkit
# Usage: bash examples/claude_desktop_app/setup.sh
set -euo pipefail

PYTHON="${PYTHON:-python3}"
TOOLKIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

echo "=== mcp-server-toolkit Claude Desktop Setup ==="
echo "Toolkit root: $TOOLKIT_DIR"

# 1. Resolve Claude Desktop config path
if [[ "$OSTYPE" == "darwin"* ]]; then
    CONFIG_DIR="$HOME/Library/Application Support/Claude"
elif [[ "$OSTYPE" == "linux"* ]]; then
    CONFIG_DIR="$HOME/.config/claude"
else
    echo "Unsupported OS: $OSTYPE" >&2
    exit 1
fi

CONFIG_FILE="$CONFIG_DIR/claude_desktop_config.json"

# 2. Locate the Python interpreter that has mcp-server-toolkit installed
PYTHON_BIN="$($PYTHON -c 'import sys; print(sys.executable)')"
echo "Python: $PYTHON_BIN"

# Verify toolkit is importable
if ! "$PYTHON_BIN" -c "import mcp_toolkit" 2>/dev/null; then
    echo "mcp-server-toolkit not found. Installing from $TOOLKIT_DIR ..."
    "$PYTHON_BIN" -m pip install -e "$TOOLKIT_DIR[auth]" --quiet
fi

# 3. Build the server entries
WEB_SERVER="$TOOLKIT_DIR/mcp_toolkit/servers/web_scraping/server.py"
FILE_SERVER="$TOOLKIT_DIR/mcp_toolkit/servers/file_processing/server.py"
MULTI_LLM_SERVER="$TOOLKIT_DIR/mcp_toolkit/servers/multi_llm/server.py"

NEW_SERVERS=$(cat <<JSONEOF
{
    "web-scraping": {
        "command": "$PYTHON_BIN",
        "args": ["$WEB_SERVER"],
        "description": "Web scraping + search tools"
    },
    "file-processing": {
        "command": "$PYTHON_BIN",
        "args": ["$FILE_SERVER"],
        "description": "File reading, writing, PDF/DOCX/CSV parsing"
    },
    "multi-llm": {
        "command": "$PYTHON_BIN",
        "args": ["$MULTI_LLM_SERVER"],
        "description": "Multi-LLM routing (GPT, Gemini, Claude, Grok)"
    }
}
JSONEOF
)

# 4. Merge with existing config (if present)
mkdir -p "$CONFIG_DIR"

if [[ -f "$CONFIG_FILE" ]]; then
    echo "Merging into existing config: $CONFIG_FILE"
    # Merge in Python (handles the nested mcpServers key safely). The merged
    # config can hold API keys, so print only the names of the servers set.
    # mktemp creates the file with mode 0600 in the same directory, so the final
    # mv is an atomic rename on one filesystem and the keys are never world-readable.
    TMP_CONFIG="$(mktemp "$CONFIG_DIR/.claude_desktop_config.XXXXXX")"
    trap 'rm -f "$TMP_CONFIG"' EXIT
    NEW_SERVERS="$NEW_SERVERS" CONFIG_FILE="$CONFIG_FILE" "$PYTHON_BIN" - > "$TMP_CONFIG" <<'PYEOF'
import json, os, sys

with open(os.environ["CONFIG_FILE"]) as handle:
    existing = json.load(handle)
new_servers = json.loads(os.environ["NEW_SERVERS"])

existing.setdefault("mcpServers", {}).update(new_servers)

print(json.dumps(existing, indent=2))
print("Servers added or updated: " + ", ".join(new_servers), file=sys.stderr)
PYEOF
    chmod 600 "$TMP_CONFIG"
    mv "$TMP_CONFIG" "$CONFIG_FILE"
    trap - EXIT
else
    echo "Creating new config: $CONFIG_FILE"
    ( umask 077; cat > "$CONFIG_FILE" ) <<JSONEOF
{
    "mcpServers": $NEW_SERVERS
}
JSONEOF
fi

echo ""
echo "Done. Config written to: $CONFIG_FILE"
echo ""
echo "Next steps:"
echo "  1. Quit Claude Desktop (if running)"
echo "  2. Reopen Claude Desktop"
echo "  3. You should see tools from: web-scraping, file-processing, multi-llm"
echo ""
echo "Verify with: cat '$CONFIG_FILE'"
