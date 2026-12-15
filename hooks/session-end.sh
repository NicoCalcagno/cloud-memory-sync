#!/bin/sh
# Start the sync in the background and return at once: the first copy of a long
# session history can take minutes, and Claude Code must not wait for it.
# On Windows this runs in Git Bash, where `python3` may be a Microsoft Store stub.
SCRIPT="$(dirname "$0")/../scripts/ccsync.py"
case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*)
    if command -v py >/dev/null 2>&1; then py -3 "$SCRIPT" sync --detach && exit 0; fi
    python "$SCRIPT" sync --detach ;;
  *) python3 "$SCRIPT" sync --detach ;;
esac </dev/null >/dev/null 2>&1
exit 0
