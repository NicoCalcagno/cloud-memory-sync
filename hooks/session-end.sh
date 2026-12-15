#!/bin/sh
# Start the sync in the background and return at once: the first copy of a long
# session history can take minutes, and Claude Code must not wait for it.
cat >/dev/null 2>&1   # discard the hook's JSON input
LOG="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/cloud-sync.log"
nohup python3 "$(dirname "$0")/../scripts/ccsync.py" sync --quiet </dev/null >>"$LOG" 2>&1 &
exit 0
