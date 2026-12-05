#!/bin/sh
# Start the daemon container, wait for it to exit, and tell speech-gpu.service whether the
# exit was an idle exit: code 0 and the daemon's "IDLE_EXIT_AFTER_SECS" log line. Then
# the unit ends successfully and speech-gpu-idle.service may run; any other exit code is a
# failure, which that unit ignores.
set -eu

docker compose up -d daemon
id=$(docker compose ps -aq daemon)
code=$(docker wait "$id")

# Exit code 0 also follows any clean stop (docker compose stop, a redeploy), so the idle exit
# is recognised by the daemon's own log line, not by the code alone.
if [ "$code" = 0 ] && docker logs --tail 20 "$id" 2>&1 | grep -q 'IDLE_EXIT_AFTER_SECS'; then
    touch /run/speech-gpu-idle
fi
exit "$code"
