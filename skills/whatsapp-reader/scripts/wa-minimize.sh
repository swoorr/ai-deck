#!/bin/bash
# Minimize all WhatsApp Desktop windows to the Dock (macOS). Needs Accessibility permission.
# If this shell lacks it, set WA_TMUX_SOCKET to a tmux server (tmux -L <name>) that has it;
# WA_TMUX_LAUNCHD_LABEL optionally names a launchd job that starts that server.
# Restore: click the WhatsApp icon in the Dock.
set -u

OSA='tell application "System Events"
  if not (exists process "WhatsApp") then return "WhatsApp is not running"
  tell process "WhatsApp"
    repeat with w in windows
      try
        set value of attribute "AXMinimized" of w to true
      end try
    end repeat
    if (count of windows) is 0 then return "minimized=no-windows"
    return "minimized=" & (value of attribute "AXMinimized" of window 1)
  end tell
end tell'

if [ -z "${WA_TMUX_SOCKET:-}" ] || ! command -v tmux >/dev/null 2>&1; then
  exec osascript -e "$OSA"
fi

SOCK=(tmux -L "$WA_TMUX_SOCKET")
if ! "${SOCK[@]}" has-session 2>/dev/null; then
  if [ -n "${WA_TMUX_LAUNCHD_LABEL:-}" ]; then
    launchctl kickstart "gui/$(id -u)/$WA_TMUX_LAUNCHD_LABEL" >/dev/null 2>&1
    for _ in $(seq 1 25); do "${SOCK[@]}" has-session 2>/dev/null && break; sleep 0.2; done
  fi
  "${SOCK[@]}" has-session 2>/dev/null || exec osascript -e "$OSA"
fi

TMP=$(mktemp -d "${TMPDIR:-/tmp}/wa-min.XXXXXX")
trap 'rm -rf "$TMP"' EXIT
OUT="$TMP/out"; RC="$TMP/rc"
NAME="wa-min-$$"
"${SOCK[@]}" new-session -d -s "$NAME" "osascript -e $(printf %q "$OSA") > $(printf %q "$OUT") 2>&1; echo \$? > $(printf %q "$RC")"
for _ in $(seq 1 50); do [ -s "$RC" ] && break; sleep 0.2; done
[ -s "$RC" ] || "${SOCK[@]}" kill-session -t "$NAME" 2>/dev/null
cat "$OUT" 2>/dev/null
R=$(cat "$RC" 2>/dev/null)
exit "${R:-1}"
