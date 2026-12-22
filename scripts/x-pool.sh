#!/bin/sh
# Safe operator helper for inspecting and updating the X twscrape account pool.
# Never passes cookies on the command line and never prints credentials or usernames.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
CONTAINER_DB="/app/x-accounts/accounts.db"
CONTAINER_WORKER="/app/x_worker/x_history_worker.py"
LOCAL_WORKER="$REPO_ROOT/x_worker/x_history_worker.py"

usage() {
    cat <<'EOF' >&2
Usage:
  ./scripts/x-pool.sh status [--detail] [--endpoint <name>] [--local-db <path>]
  ./scripts/x-pool.sh add-cookie --account <local-id> [--cookie-file <path>] [--proxy <url|none>] [--user-agent <ua>] [--no-restart] [--local-db <path>]

Notes:
  - twscrape automatic login is broken (X error 366). Log in manually in a browser,
    export auth_token + ct0 (JSON, Netscape cookies.txt, or Cookie header), and import via
    --cookie-file, stdin pipe, or the masked interactive prompt.
  - Never pass cookie values as command-line arguments.
EOF
    exit 2
}

die() {
    printf 'ERROR: %s\n' "$1" >&2
    exit 1
}

valid_account() {
    case "$1" in
        ""|.|..) return 1 ;;
    esac
    printf '%s' "$1" | grep -Eq '^[A-Za-z0-9_.-]{1,64}$'
}

x_watch_running() {
    cid=$("$REPO_ROOT/igctl" ps -q x-watch 2>/dev/null || true)
    [ -n "$cid" ]
}

run_status_container() {
    if x_watch_running; then
        "$REPO_ROOT/igctl" exec -T x-watch python3 "$CONTAINER_WORKER" status --accounts-db "$CONTAINER_DB" "$@"
    else
        "$REPO_ROOT/igctl" run --rm -T --no-deps x-watch python3 "$CONTAINER_WORKER" status --accounts-db "$CONTAINER_DB" "$@"
    fi
}

cmd_status() {
    detail=0
    endpoint=""
    local_db=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --detail) detail=1; shift ;;
            --endpoint) [ $# -ge 2 ] || usage; endpoint=$2; shift 2 ;;
            --local-db) [ $# -ge 2 ] || usage; local_db=$2; shift 2 ;;
            -h|--help) usage ;;
            *) usage ;;
        esac
    done

    set --
    if [ "$detail" = 1 ]; then
        set -- "$@" --detail
    fi
    if [ -n "$endpoint" ]; then
        set -- "$@" --endpoint "$endpoint"
    fi

    if [ -n "$local_db" ]; then
        python3 "$LOCAL_WORKER" status --accounts-db "$local_db" "$@"
    else
        run_status_container "$@"
    fi
}

restore_watcher() {
    trap - 0
    trap '' HUP INT TERM
    "$REPO_ROOT/igctl" up -d --no-build tiktok-vpn x-watch >/dev/null
}

cmd_add_cookie() {
    account=""
    cookie_file=""
    proxy=""
    has_proxy=0
    user_agent=""
    has_ua=0
    no_restart=0
    local_db=""

    while [ $# -gt 0 ]; do
        case "$1" in
            --account) [ $# -ge 2 ] || usage; account=$2; shift 2 ;;
            --cookie-file) [ $# -ge 2 ] || usage; cookie_file=$2; shift 2 ;;
            --proxy) [ $# -ge 2 ] || usage; proxy=$2; has_proxy=1; shift 2 ;;
            --user-agent) [ $# -ge 2 ] || usage; user_agent=$2; has_ua=1; shift 2 ;;
            --no-restart) no_restart=1; shift ;;
            --local-db) [ $# -ge 2 ] || usage; local_db=$2; shift 2 ;;
            -h|--help) usage ;;
            *) die "Unexpected argument. Never pass cookies on the command line; use --cookie-file or stdin." ;;
        esac
    done

    valid_account "$account" || die "Valid --account local identifier is required (e.g. archive04)."

    if [ -n "$cookie_file" ]; then
        [ ! -L "$cookie_file" ] || die "Refusing symlink cookie file."
        [ -f "$cookie_file" ] || die "Cookie file not found."
    fi

    set -- add-cookie --account "$account"
    if [ "$has_proxy" = 1 ]; then
        set -- "$@" --proxy "$proxy"
    fi
    if [ "$has_ua" = 1 ]; then
        set -- "$@" --user-agent "$user_agent"
    fi

    if [ -n "$local_db" ]; then
        if [ -n "$cookie_file" ]; then
            python3 "$LOCAL_WORKER" "$@" --accounts-db "$local_db" < "$cookie_file"
        else
            python3 "$LOCAL_WORKER" "$@" --accounts-db "$local_db"
        fi
        python3 "$LOCAL_WORKER" status --accounts-db "$local_db" --detail
        return 0
    fi

    was_running=0
    if [ "$no_restart" = 0 ] && x_watch_running; then
        was_running=1
        trap 'restore_watcher' 0
        trap 'exit 129' HUP
        trap 'exit 130' INT
        trap 'exit 143' TERM
        "$REPO_ROOT/igctl" stop x-watch >/dev/null
    fi

    status_rc=0
    if [ -n "$cookie_file" ]; then
        "$REPO_ROOT/igctl" run --rm -T --no-deps x-watch python3 "$CONTAINER_WORKER" "$@" --accounts-db "$CONTAINER_DB" < "$cookie_file" || status_rc=$?
    elif [ -t 0 ]; then
        "$REPO_ROOT/igctl" run --rm --no-deps x-watch python3 "$CONTAINER_WORKER" "$@" --accounts-db "$CONTAINER_DB" || status_rc=$?
    else
        "$REPO_ROOT/igctl" run --rm -T --no-deps x-watch python3 "$CONTAINER_WORKER" "$@" --accounts-db "$CONTAINER_DB" || status_rc=$?
    fi

    if [ "$was_running" = 1 ]; then
        restore_watcher
        trap - HUP INT TERM
    fi

    if [ "$status_rc" -ne 0 ]; then
        exit "$status_rc"
    fi

    run_status_container --detail
}

[ $# -ge 1 ] || usage
cmd=$1
shift
case "$cmd" in
    status) cmd_status "$@" ;;
    add-cookie|import-cookie) cmd_add_cookie "$@" ;;
    -h|--help) usage ;;
    *) usage ;;
esac
