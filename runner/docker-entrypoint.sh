#!/bin/bash
# Entrypoint of the QC runner image: `docker run <image> <qc-runner arguments>`.
#
# For `run`, it fills in the default --pipeline, --session-table, --output and --mount that are not given (so
# `docker run <image> run --dry-run --limit 3` works), and mounts s3://aind-open-data read-only at
# /mnt/aind-open-data with Mountpoint, unless something is already mounted there (for example a bind mount of a
# host-side mount). `run --help`/`-h` and other subcommands (`pipelines`) run as given, without a mount. qc-runner
# rejects abbreviated options, so an option given as `--out` cannot be followed by the default `--output` here.
#
# `serve <qc-runner-service arguments>` mounts the bucket the same way and starts the runner service, whose runs
# are `qc-runner run` subprocesses that read the sessions through that mount.
set -euo pipefail

MOUNT_POINT=/mnt/aind-open-data

mount_raw() {
    if ! mountpoint -q "$MOUNT_POINT"; then
        mkdir -p "$MOUNT_POINT"
        if ! mount-s3 --read-only --no-sign-request aind-open-data "$MOUNT_POINT"; then
            cat >&2 <<EOF
error: could not mount s3://aind-open-data at $MOUNT_POINT with mount-s3.
Mountpoint needs FUSE inside the container: run it with --device /dev/fuse --cap-add SYS_ADMIN
(or mount the bucket on the host and bind it with -v <host folder>:$MOUNT_POINT:ro).
EOF
            exit 1
        fi
    fi
}

is_help() {
    local arg
    for arg in "$@"; do
        [[ $arg == -h || $arg == --help ]] && return 0
    done
    return 1
}

if [[ ${1:-} == serve ]]; then
    shift
    is_help "$@" || mount_raw
    exec qc-runner-service "$@"
fi

if [[ ${1:-} == run ]] && ! is_help "$@"; then
    args=("$@")
    has() {
        local arg
        for arg in "${args[@]}"; do
            [[ $arg == "$1" || $arg == "$1="* ]] && return 0
        done
        return 1
    }
    has --pipeline || args+=(--pipeline vr_foraging)
    has --session-table ||
        args+=(--session-table https://aind-scratch-data.s3.amazonaws.com/vr-foraging/vr-foraging-dataset/session.parquet)
    has --output || args+=(--output s3://aind-scratch-data/vr-foraging/contraqctor-qc)
    has --mount || args+=(--mount "s3://aind-open-data/=$MOUNT_POINT")
    set -- "${args[@]}"

    mount_raw
fi

exec qc-runner "$@"
