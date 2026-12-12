#!/bin/sh
# Start the daemon container, wait for it to exit, and mark an idle exit for
# speech-gpu-idle.service. The daemon exits with its IDLE_EXIT_CODE (from the compose file's
# environment, taken from the container itself) only when it had no job for
# IDLE_EXIT_AFTER_SECS. That exit ends this script with 0, so speech-gpu.service ends
# successfully (OnSuccess= starts speech-gpu-idle.service, which checks the marker). Any other
# exit ends it with the container's code: a stop, a redeploy or a failure never leaves the marker.
set -eu

MARKER="${SPEECH_GPU_IDLE_MARKER:-/run/speech-gpu-idle}"

docker compose up -d daemon
id=$(docker compose ps -aq daemon)
code=$(docker wait "$id")
expected=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$id" |
    sed -n 's/^IDLE_EXIT_CODE=//p')

# 0 (or no code) is the plain exit, not an idle one: with it, no exit can be told from a stop, so
# the host action never runs. Say so, every time, rather than fail silently.
if [ -z "$expected" ] || [ "$expected" = 0 ]; then
    echo "run-gpu-daemon.sh: IDLE_EXIT_CODE is 0 or unset in the container: an idle exit cannot" \
        "be told from a stop, so the idle action never runs. Set it to 3..124 (the compose file gives 99)." >&2
fi
if [ -n "$expected" ] && [ "$expected" != 0 ] && [ "$code" = "$expected" ]; then
    touch "$MARKER"
    exit 0
fi
exit "$code"
