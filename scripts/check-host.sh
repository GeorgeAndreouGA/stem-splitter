#!/bin/sh
# Check that this machine really enforces what compose.yaml asks for.
# Run from the repository, as the user that runs the containers, after
# `docker compose up -d`.
set -u
cd "$(dirname "$0")/.." || exit 1
failures=0

ok()   { echo "  ok    $1"; }
fail() { echo "  FAIL  $1"; failures=$((failures + 1)); }
in_worker() { docker compose exec -T worker "$@" 2>/dev/null; }

echo "Docker daemon"
if docker info >/dev/null 2>&1; then ok "reachable"; else fail "docker info fails"; exit 1; fi
case "$(docker info -f '{{json .SecurityOptions}}')" in
  *rootless*) ok "rootless" ;;
  *) fail "not rootless: see docs/raspberry-pi.md" ;;
esac
[ "$(docker info -f '{{.CgroupVersion}}')" = 2 ] && ok "cgroup v2" || fail "cgroup v1: limits are unreliable"

echo "Limits on the worker"
memory=$(in_worker cat /sys/fs/cgroup/memory.max)
case "$memory" in
  ''|max) fail "no memory limit (on a Pi, enable the memory cgroup: docs/raspberry-pi.md)" ;;
  *) ok "memory $((memory / 1024 / 1024)) MB" ;;
esac
case "$(in_worker cat /sys/fs/cgroup/cpu.max)" in
  ''|max*) fail "no CPU limit (delegate the cpu controller)" ;;
  *) ok "CPU quota" ;;
esac
case "$(in_worker cat /sys/fs/cgroup/pids.max)" in
  ''|max) fail "no process limit (delegate the pids controller)" ;;
  *) ok "process limit" ;;
esac

echo "Nothing kept on disk"
for service in web worker; do
  [ "$(docker compose exec -T "$service" stat -f -c %T /data 2>/dev/null)" = tmpfs ] \
    && ok "$service: tracks are held in memory" || fail "$service: /data is not in memory"
  [ "$(docker compose exec -T "$service" cat /sys/fs/cgroup/memory.swap.max 2>/dev/null)" = 0 ] \
    && ok "$service: cannot swap to the SD card" \
    || fail "$service: may swap (enable the memory cgroup: docs/raspberry-pi.md)"
done

echo "Isolation"
[ "$(in_worker ls /sys/class/net)" = lo ] && ok "worker has no network" || fail "worker has a network"
[ "$(in_worker id -u)" = 10001 ] && ok "runs as an unprivileged user" || fail "unexpected user"
case "$(docker compose port web 8080)" in
  127.0.0.1:*) ok "web listens on localhost only" ;;
  *) fail "web is published beyond localhost (BIND_ADDRESS)" ;;
esac

echo "Host"
if [ -f .env ]; then
  [ "$(stat -c %a .env)" = 600 ] && ok ".env is private" || fail "run: chmod 600 .env"
fi
if command -v loginctl >/dev/null && [ "$(id -u)" != 0 ]; then
  [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" = yes ] \
    && ok "containers start at boot" || fail "run: sudo loginctl enable-linger $(id -un)"
fi
if command -v vcgencmd >/dev/null; then
  [ "$(vcgencmd get_throttled)" = "throttled=0x0" ] && ok "no throttling or under-voltage" \
    || fail "the Pi has throttled ($(vcgencmd get_throttled)): check cooling and power"
fi

echo
[ "$failures" = 0 ] && echo "All checks passed." || echo "$failures check(s) failed."
exit "$failures"
