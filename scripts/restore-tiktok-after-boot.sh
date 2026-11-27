#!/bin/sh
# Run on the Synology host after boot as a user with Docker access.
set -eu

docker_bin=${TIKTOK_BOOT_DOCKER:-/usr/local/bin/docker}
deadline=$(( $(date +%s) + 1200 ))

wait_for() {
    label=$1
    shift
    until "$@"; do
        if [ "$(date +%s)" -ge "$deadline" ]; then
            printf 'TikTok boot: timeout waiting for %s\n' "$label" >&2
            return 1
        fi
        sleep 5
    done
    printf 'TikTok boot: %s ready\n' "$label"
}

docker_ready() {
    "$docker_bin" info >/dev/null 2>&1
}

start_existing() {
    state=$("$docker_bin" inspect -f '{{.State.Status}}' "$1" 2>/dev/null) || return 1
    case "$state" in
        running) return 0 ;;
        created|exited) "$docker_bin" start "$1" >/dev/null 2>&1 ;;
        *) return 1 ;;
    esac
}

healthy() {
    state=$("$docker_bin" inspect -f '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$1" 2>/dev/null) || return 1
    [ "$state" = running/healthy ]
}

resolver_ready() {
    "$docker_bin" exec "$1" python -c '
import os
from urllib.request import urlopen

port = int(os.getenv("RESOLVER_PORT", "8787"))
with urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as response:
    assert response.status == 200
' >/dev/null 2>&1
}

restore_network() {
    vpn=$1
    resolver=$2
    wait_for "$vpn running" start_existing "$vpn" || return 1
    wait_for "$vpn healthy" healthy "$vpn" || return 1
    wait_for "$resolver running" start_existing "$resolver" || return 1
    wait_for "$resolver HTTP" resolver_ready "$resolver" || return 1
}

restore_primary() {
    restore_network social-media-stalker-tiktok-vpn-1 social-media-stalker-tiktok-browser-resolver-1 || return 1
    wait_for 'shared Telegram healthy' healthy social-media-stalker-stalker-telegram-1 || return 1
    wait_for 'TikTok Catalog running' start_existing social-media-stalker-tiktok-catalog-1 || return 1
    wait_for 'TikTok LIVE running' start_existing social-media-stalker-tiktok-watch-1 || return 1
}

restore_independent() {
    restore_network surfshark-vpn tiktok-browser-resolver || return 1
    wait_for 'independent TikTok recorder running' start_existing tiktok-recorder-record-only || return 1
}

wait_for 'Docker daemon' docker_ready
restore_primary &
primary=$!
restore_independent &
independent=$!
result=0
wait "$primary" || result=1
wait "$independent" || result=1
exit "$result"
