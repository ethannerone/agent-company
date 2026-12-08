#!/bin/zsh
# Install (or reinstall) the dispatcher and office UI as launchd agents for this user.
# They start at login, restart if they crash, and log to ~/Library/Logs/agentco/.
# The dispatcher keeps the Mac awake only while the company has work (agentco/power.py).
# For the morning brief, wake the Mac daily (once, needs your password):
#   sudo pmset repeat wakeorpoweron MTWRFSU 06:20:00
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
LOGS="$HOME/Library/Logs/agentco"
UID_NUM="$(id -u)"

for f in .venv/bin/python config.yaml .env; do
  [[ -e "$REPO/$f" ]] || { echo "missing $REPO/$f (see README)"; exit 1; }
done
"$REPO/.venv/bin/python" -c "from agentco.config import load; c = load('$REPO/config.yaml'); print(f'config ok: mode={c.mode}')"

mkdir -p "$AGENTS" "$LOGS"
for svc in dispatcher api; do
  label="com.agentco.$svc"
  dest="$AGENTS/$label.plist"
  sed -e "s#__REPO__#$REPO#g" -e "s#__HOME__#$HOME#g" "$REPO/deploy/$label.plist" > "$dest"
  plutil -lint "$dest" >/dev/null
  launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
  for _ in {1..20}; do   # bootout is asynchronous: wait until the old job is gone
    launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1 || break
    sleep 0.5
  done
  launchctl bootstrap "gui/$UID_NUM" "$dest"
  echo "installed $label"
done
pmset -g sched | grep -qi "repeating" || echo "tip: sudo pmset repeat wakeorpoweron MTWRFSU 06:20:00  (wakes the Mac for the morning brief)"
echo "logs: $LOGS   status: launchctl print gui/$UID_NUM/com.agentco.dispatcher | grep state"
