#!/bin/zsh
# Stop and remove the launchd agents. Data (SQLite, vault, logs) is left alone.
set -uo pipefail
for svc in dispatcher api; do
  label="com.agentco.$svc"
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null && echo "stopped $label"
  rm -f "$HOME/Library/LaunchAgents/$label.plist"
done
