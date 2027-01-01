#!/usr/bin/env bash
# Run xbps-src with an explicitly selected, disposable WebDAV binpkg repository.
set -euo pipefail
# With job control off, each asynchronous setsid execs in place: $! is its PGID.
set +m

usage() {
    echo "Usage: ${0##*/} REMOTE:ARCH-DIRECTORY HOSTDIR -- XBPS-SRC [options] target [package]"
    echo 'For a dedicated trusted canary only. OCO_WEBDAV_UPLOAD_TIMEOUT sets seconds per drain (default 120).'
}

warn() {
    printf 'webdav-binpkgs: %s\n' "$*" >&2
}

fatal() {
    warn "$@"
    exit 1
}

validate-xbps-args() {
    # Match xbps-src's getopt, including clustered flags and flags after the
    # target. Its legacy getopt output is eval'd, so only allow simple words.
    local optstring='1A:a:bc:CEefgGhH:iIj:Lm:Nno:p:qsQKr:tvV'
    local arg parsed opt OPTIND=1 OPTARG
    local -a words
    for arg; do
        [[ $arg =~ ^[[:alnum:]_./@%+=:,~!-]+$ ]] || fatal 'unsafe xbps-src argument (use simple words)'
    done
    parsed=$(getopt "$optstring" "$@") || fatal 'invalid xbps-src options'
    IFS=' ' read -r -a words <<< "$parsed"
    while getopts ":$optstring" opt "${words[@]}"; do
        case $opt in
            H|r) fatal 'the wrapper supplies -H and -r; do not pass them to xbps-src' ;;
            :|\?) fatal 'invalid xbps-src options' ;;
        esac
    done
    ((OPTIND <= ${#words[@]})) || fatal 'specify an xbps-src target'
}

check-mount() {
    local status=0
    timeout --kill-after=1s 2s mountpoint -q "$mount_dir" || status=$?
    case $status in
        0) return 0 ;;
        32) return 1 ;;
        *) return 2 ;;
    esac
}

signal-group() {
    # A signal can arrive between spawning setsid and setting up its session.
    kill "-$1" -- "-$2" 2>/dev/null || kill "-$1" "$2" 2>/dev/null || :
}

on-signal() {
    ((signal_status != 0)) || signal_status=$1
    if [[ -n $build_pid ]]; then signal-group TERM "$build_pid"; fi
}

check-signal() {
    if ((signal_status != 0)); then exit "$signal_status"; fi
}

group-alive() {
    kill -0 "$1" 2>/dev/null || kill -0 -- "-$1" 2>/dev/null
}

wait-for-stop() {
    local pid=$1 deadline=$((SECONDS + 2))
    while group-alive "$pid"; do
        ((SECONDS < deadline)) || return 1
        sleep 0.1
    done
}

stop-child() {
    local pid=$1
    signal-group TERM "$pid"
    if ! wait-for-stop "$pid"; then
        signal-group KILL "$pid"
        wait-for-stop "$pid" || return 1
    fi
    wait "$pid" 2>/dev/null || :
}

wait-for-mount() {
    local deadline=$((SECONDS + 30)) probe
    while ((SECONDS < deadline)); do
        check-signal
        kill -0 "$mount_pid" 2>/dev/null || return 1
        probe=0
        check-mount || probe=$?
        case $probe in
            0) return 0 ;;
            2) return 1 ;;
        esac
        sleep 0.1
    done
    return 1
}

wait-for-uploads() {
    local samples=$1 stats consecutive=0 remaining
    local deadline=$((SECONDS + upload_timeout))
    while ((SECONDS < deadline)); do
        check-signal
        kill -0 "$mount_pid" 2>/dev/null || return 1
        remaining=$((deadline - SECONDS))
        ((remaining > 0)) || return 1
        ((remaining <= 5)) || remaining=5
        stats=$(timeout --kill-after=1s "${remaining}s" rclone rc --unix-socket "$socket" vfs/stats) || return 1
        if jq -e '.diskCache | (.uploadsQueued == 0 and .uploadsInProgress == 0 and .erroredFiles == 0 and .outOfSpace == false)' \
            >/dev/null <<< "$stats"; then
            ((++consecutive < samples)) || return 0
        else
            consecutive=0
        fi
        sleep 1
    done
    return 1
}

cleanup() {
    local status=$1 probe=0
    trap '' HUP INT TERM
    if ((signal_status != 0)); then
        status=$signal_status
        warn "interrupted; uploads were not confirmed; cache retained at $cache_dir"
    fi
    if [[ -n $build_pid ]] && ! stop-child "$build_pid"; then
        warn 'could not confirm the build process group stopped'
        status=1
    fi
    if [[ -n $mount_pid ]]; then
        check-mount || probe=$?
        if ((probe != 1)); then
            if ! timeout --kill-after=1s 3s fusermount3 -u "$mount_dir"; then
                warn "could not unmount $mount_dir normally; cache retained at $cache_dir"
                status=1
            elif wait-for-stop "$mount_pid" && wait "$mount_pid"; then
                mount_pid=
            else
                warn "rclone did not exit cleanly; see $log"
                status=1
            fi
        elif ((mount_ready)); then
            warn "mount disappeared before cleanup; cache retained at $cache_dir"
            status=1
        fi
        if [[ -n $mount_pid ]] && ! stop-child "$mount_pid"; then
            warn "could not stop rclone; see $log"
            status=1
        fi
        # A failed unmount or a mount that appeared during startup cancellation
        # must not leave the FUSE path active. A lazy detach is never success.
        probe=0
        check-mount || probe=$?
        if ((probe != 1)); then
            status=1
            if ! timeout --kill-after=1s 3s fusermount3 -uz "$mount_dir"; then
                warn "could not detach $mount_dir; inspect it before reusing this hostdir"
            fi
            probe=0
            check-mount || probe=$?
            if ((probe != 1)); then warn "could not confirm $mount_dir is unmounted"; fi
        fi
    fi
    if [[ -n $run_dir ]] && ! { rm -f -- "$run_dir/rc.sock" && rmdir -- "$run_dir"; }; then
        warn "could not remove runtime directory $run_dir"
        status=1
    fi
    exit "$status"
}

main() {
    if [[ ${1:-} == --help || ${1:-} == -h ]]; then
        usage
        return
    fi
    if [[ $# -lt 5 || $3 != -- ]]; then
        usage >&2
        exit 2
    fi
    local remote=$1 hostdir=$2 command=$4 lock existing tool probe=0 build_status=0 LC_ALL=C
    shift 4
    [[ $remote =~ ^[[:alnum:]_][[:alnum:]_.-]*:[[:alnum:]_][[:alnum:]_.-]*(/[[:alnum:]_][[:alnum:]_.-]*)*$ ]] ||
        fatal 'specify a named rclone remote and a directory (for example canary:x86_64)'
    [[ $hostdir =~ ^[[:alnum:]_./@%+=:,-]+$ ]] || fatal 'unsafe or empty xbps-src hostdir'
    upload_timeout=${OCO_WEBDAV_UPLOAD_TIMEOUT:-120}
    if [[ ! $upload_timeout =~ ^[1-9][0-9]{0,3}$ ]] || ((upload_timeout < 2 || upload_timeout > 3600)); then
        fatal 'OCO_WEBDAV_UPLOAD_TIMEOUT must be an integer from 2 to 3600 seconds'
    fi
    command -v getopt >/dev/null || fatal 'required command not found: getopt'
    validate-xbps-args "$@"

    mkdir -p -- "$hostdir"
    hostdir=$(CDPATH='' cd -- "$hostdir" && pwd -P)
    [[ $hostdir =~ ^[[:alnum:]_./@%+=:,-]+$ ]] || fatal 'unsafe resolved xbps-src hostdir'
    mount_dir=$hostdir/binpkgs/webdav
    lock=$hostdir/.webdav-binpkgs.lock
    cache_dir=$hostdir/.webdav-cache
    log=$hostdir/.webdav-rclone.log
    [[ ! -L $hostdir/binpkgs && ! -L $mount_dir ]] || fatal 'mount point must not use a symbolic link'
    [[ ! -L $lock ]] || fatal 'lock file must not be a symbolic link'
    [[ ! -L $cache_dir && ! -L $log ]] || fatal 'cache directory and log file must not be symbolic links'
    [[ ! -e $lock || -f $lock ]] || fatal 'lock path must be a regular file'
    [[ ! -e $log || -f $log ]] || fatal 'log path must be a regular file'
    [[ ! -e $cache_dir || -d $cache_dir ]] || fatal 'cache path must be a directory'

    for tool in flock mountpoint timeout; do
        command -v "$tool" >/dev/null || fatal "required command not found: $tool"
    done
    exec 9>>"$lock"
    flock -n 9 || fatal 'another WebDAV build is using this hostdir'
    mkdir -p -- "$mount_dir"
    check-mount || probe=$?
    case $probe in
        0) fatal 'mount point is already mounted' ;;
        2) fatal 'could not check mount point' ;;
    esac
    existing=$(find "$mount_dir" -mindepth 1 -maxdepth 1 -printf x -quit) ||
        fatal 'could not inspect mount point'
    [[ -z $existing ]] || fatal 'mount point is not empty'

    for tool in rclone fusermount3 jq setsid; do
        command -v "$tool" >/dev/null || fatal "required command not found: $tool"
    done
    run_dir='' mount_pid='' build_pid='' mount_ready=0 signal_status=0
    trap 'cleanup "$?"' EXIT
    trap 'on-signal 129' HUP
    trap 'on-signal 130' INT
    trap 'on-signal 143' TERM
    run_dir=$(mktemp -d "${TMPDIR:-/tmp}/oco-dav.XXXXXX")
    socket=$run_dir/rc.sock
    ((${#socket} < 108)) || fatal 'TMPDIR is too long for the rclone control socket'
    (umask 077; mkdir -p -- "$cache_dir"; : >> "$log")
    check-signal

    # Own the foreground rclone child and let it inherit the hostdir lock:
    # even if the wrapper is killed, another invocation can't reuse its cache.
    # Keep delayed writeback: XBPS closes temporary files before renaming them.
    setsid rclone mount --daemon=false --vfs-cache-mode full --vfs-write-back 5s \
        --cache-dir "$cache_dir" --rc --rc-addr "unix://$socket" \
        --log-file "$log" -- "$remote" "$mount_dir" </dev/null &
    mount_pid=$!
    wait-for-mount || fatal "could not mount $mount_dir; see $log"
    mount_ready=1
    # rclone reloads pending cache entries on startup. Don't start another
    # build against a repository whose previous writes have not reached DAV.
    wait-for-uploads 1 || fatal "could not confirm previous WebDAV uploads; cache retained at $cache_dir; see $log"
    check-signal

    setsid -- "$command" -H "$hostdir" -r webdav "$@" 9>&- &
    build_pid=$!
    check-signal
    wait "$build_pid" || build_status=$?
    check-signal
    if group-alive "$build_pid"; then fatal 'build left processes running; uploads were not confirmed'; fi
    build_pid=
    # FUSE may deliver a file release just after its writer exits. Require
    # consecutive idle samples; cached clean files don't prevent draining.
    wait-for-uploads 2 || fatal "could not confirm WebDAV uploads (build status $build_status); cache retained at $cache_dir; see $log"
    return "$build_status"
}

main "$@"
