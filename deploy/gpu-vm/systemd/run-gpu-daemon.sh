#!/bin/sh
# Start the daemon container, wait for it to exit, and tell speech-gpu.service whether the
# exit was an idle exit: code 0 while the unit is still active (not being stopped). Then
# the unit ends successfully and speech-gpu-idle.service may run; any other exit code is a
# failure, which that unit ignores.
set -eu

docker compose up -d daemon
id=$(docker compose ps -aq daemon)
code=$(docker wait "$id")

if [ "$code" = 0 ] && [ "$(systemctl show --property=ActiveState --value speech-gpu.service)" = active ]; then
    touch /run/speech-gpu-idle
fi
exit "$code"
