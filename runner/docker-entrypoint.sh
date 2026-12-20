#!/bin/bash
# Entrypoint of the QC runner image: `docker run <image> <qc-runner arguments>`.
#
# For `run`, it fills in the default --pipeline, --output and --mount that are not given (so
# `docker run <image> run --dry-run --limit 3` works; the sessions are found in the metadata database through the
# platform's query, or read from a --session-table when one is given), and mounts s3://aind-open-data read-only at
# /mnt/aind-open-data with Mountpoint, unless something is already mounted there (for example a bind mount of a
# host-side mount). `run --help`/`-h` and other subcommands (`pipelines`) run as given, without a mount. qc-runner
# rejects abbreviated options, so an option given as `--out` cannot be followed by the default `--output` here.
#
# `serve <qc-runner-service arguments>` mounts the bucket the same way and starts the runner service, whose runs
# are `qc-runner run` subprocesses that read the sessions through that mount.
set -euo pipefail

MOUNT_POINT=/mnt/aind-open-data

# Mountpoint's memory target, in MiB (QC_RUNNER_MOUNT_MEMORY_MB, default 512): part of the container's memory budget
# (see the runner's Memory safety design). The flag the deployment design names, --max-memory-target, does not exist
# in the pinned mount-s3 1.26.0 (Dockerfile MOUNTPOINT_VERSION): there the documented equivalent is --memory-target
# (MiB, minimum 512; a target Mountpoint manages its buffers to stay within, not a hard limit), per the 1.26.0
# doc/CONFIGURATION.md "Configuring memory usage" and CHANGELOG. The flag is picked from `mount-s3 --help`, so a
# later mount-s3 that adds --max-memory-target gets it; one with neither runs without a target.
mount_memory_args() {
    local mib="${QC_RUNNER_MOUNT_MEMORY_MB:-512}" help
    help=$(mount-s3 --help 2>&1 || true)
    if grep -q -- '--max-memory-target' <<<"$help"; then
        memory_args=(--max-memory-target "$mib")
    elif grep -q -- '--memory-target' <<<"$help"; then
        memory_args=(--memory-target "$mib")
    else
        echo "warning: mount-s3 has no memory target option; mounting without one." >&2
        memory_args=()
    fi
}

mount_raw() {
    if ! mountpoint -q "$MOUNT_POINT"; then
        mkdir -p "$MOUNT_POINT"
        local memory_args errors
        mount_memory_args
        # mount-s3's stderr goes to a file, not a pipe: it daemonizes, and its daemon would hold a pipe open.
        errors=$(mktemp)
        if ! mount-s3 --read-only --no-sign-request "${memory_args[@]}" aind-open-data "$MOUNT_POINT" 2>"$errors"; then
            cat >&2 <<EOF
error: could not mount s3://aind-open-data at $MOUNT_POINT with mount-s3 ${memory_args[*]}. mount-s3 said:
$(cat "$errors")
If it is FUSE: run the container with --device /dev/fuse --cap-add SYS_ADMIN (or mount the bucket on the host and
bind it with -v <host folder>:$MOUNT_POINT:ro). If it is the memory target: QC_RUNNER_MOUNT_MEMORY_MB must be at
least 512 (MiB).
EOF
            rm -f "$errors"
            exit 1
        fi
        cat "$errors" >&2
        rm -f "$errors"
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
    has --output || args+=(--output s3://aind-scratch-data/vr-foraging/contraqctor-qc)
    has --mount || args+=(--mount "s3://aind-open-data/=$MOUNT_POINT")
    set -- "${args[@]}"

    mount_raw
fi

exec qc-runner "$@"
