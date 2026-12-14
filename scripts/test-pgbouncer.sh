#!/bin/sh
# The tests marked `pgbouncer` through PgBouncer in front of the tmpfs test database
# (deploy/test/compose.yml, compose project specivo-speech-test, port 5456).
#   make test-pgbouncer                          # transaction mode
#   make test-pgbouncer PGBOUNCER_MODE=session   # session mode
# Refuses to start (exit 2) with less than PGBOUNCER_MIN_FREE_GB (10) GB free on the disk
# that holds Docker's data. Takes the test stack down (with its tmpfs data) on every way out.
# PGBOUNCER_RMI=1 also deletes the PgBouncer image, only if this run pulled it. Never prunes.
# The tests marked s3 are left out (they need the S3 test server, which this does not start).
set -eu

MODE="${PGBOUNCER_MODE:-transaction}"
case "$MODE" in
  transaction|session) ;;
  *) echo "PGBOUNCER_MODE must be transaction or session, not $MODE" >&2; exit 2 ;;
esac
MIN_FREE_GB="${PGBOUNCER_MIN_FREE_GB:-10}"
PORT="${TEST_PGBOUNCER_PORT:-5456}"
DB_PORT="${TEST_POSTGRES_PORT:-5455}"
IMAGE="$(sed -n 's/^ *image: \(edoburu\/pgbouncer:[^ ]*\)$/\1/p' deploy/test/compose.yml | head -1)"

stack() {
  docker compose -p specivo-speech-test -f deploy/test/compose.yml --profile pgbouncer "$@"
}

free_kb="$(df -Pk "$HOME" | awk 'NR == 2 {print $4}')"
if [ "$free_kb" -lt $((MIN_FREE_GB * 1024 * 1024)) ]; then
  echo "test-pgbouncer: $((free_kb / 1024 / 1024)) GB free, ${MIN_FREE_GB} GB needed (PGBOUNCER_MIN_FREE_GB); not starting" >&2
  exit 2
fi

pulled=0
if ! docker image inspect "$IMAGE" > /dev/null 2>&1; then
  pulled=1
fi

cleanup() {
  status=$?
  trap - EXIT INT TERM
  stack down -v --remove-orphans > /dev/null 2>&1 || true
  if [ "${PGBOUNCER_RMI:-0}" = 1 ] && [ "$pulled" = 1 ]; then
    docker image rm "$IMAGE" > /dev/null 2>&1 || true
  fi
  echo "docker system df after:"
  docker system df
  exit "$status"
}
trap cleanup EXIT INT TERM

echo "docker system df before:"
docker system df
PGBOUNCER_MODE="$MODE" stack up -d --wait test-db test-pgbouncer

echo "Tests marked pgbouncer through PgBouncer ($MODE mode) on 127.0.0.1:$PORT"
DATABASE_URL="postgresql://localhost:$PORT/transcribe" \
  TEST_DIRECT_DATABASE_URL="postgresql://localhost:$DB_PORT/transcribe" \
  SPEECH_TEST_POOLER="$MODE" \
  DATABASE_USER=transcribe DATABASE_PASSWORD=devpassword ENVIRONMENT=development \
  uv run --frozen pytest -q -m "pgbouncer and not s3" ${PYTEST_ARGS:-}
