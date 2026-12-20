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
#
# Root is used for the mount only. The container starts as root; as root this script only mounts the bucket (FUSE
# needs it; `--allow-other` lets the other users read the mount), checks that the service user can read the mount,
# and hands the service's data folder to that user. It then execs the command as `qcrunner` (SERVICE_UID) with no
# capabilities (setpriv: no inheritable or bounding capabilities, and no_new_privs so no setuid program can gain any
# back), so uvicorn, the MCP endpoint, the scheduler, `qc-runner run` and the QC processes all run unprivileged.
# Started as another user (`docker run --user ...`), it runs the command as that user.
#
# Unmounting: the mount belongs to root and to the container's mount namespace. Nothing unmounts it on stop: once
# tini (PID 1) exits after `docker stop`, the kernel kills the rest of the container (the mount-s3 daemon included)
# and drops its mount namespace with the mount in it. Nothing is mounted on the host, so no stale mount is left, and
# a restarted container mounts afresh.
#
# The functions are sourced by the runner's tests (tests/test_entrypoint.py), which stub mount-s3, setpriv and id.
set -euo pipefail

MOUNT_POINT=/mnt/aind-open-data
SERVICE_USER=qcrunner
SERVICE_UID=10001
SERVICE_GID=10001
SERVICE_HOME=/home/qcrunner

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

is_root() {
    [[ $(id -u) == 0 ]]
}

# The command line that runs "$@" as the service user with no capabilities, in the array `dropped` (as given when
# not root). HOME is the service user's, so matplotlib and the other caches write there rather than in /root.
as_service_user() {
    if is_root; then
        dropped=(
            setpriv --reuid="$SERVICE_UID" --regid="$SERVICE_GID" --init-groups --inh-caps=-all --bounding-set=-all
            --no-new-privs -- env HOME="$SERVICE_HOME" USER="$SERVICE_USER" LOGNAME="$SERVICE_USER" "$@"
        )
    else
        dropped=("$@")
    fi
}

mount_raw() {
    if ! mountpoint -q "$MOUNT_POINT"; then
        mkdir -p "$MOUNT_POINT"
        local memory_args errors
        mount_memory_args
        # mount-s3's stderr goes to a file, not a pipe: it daemonizes, and its daemon would hold a pipe open.
        # --allow-other: the service runs as another user than the one mounting (root); as root it needs no
        # user_allow_other in /etc/fuse.conf.
        errors=$(mktemp)
        if ! mount-s3 --read-only --no-sign-request --allow-other "${memory_args[@]}" aind-open-data "$MOUNT_POINT" \
            2>"$errors"; then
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
    check_mount
}

# Readiness: the user the command runs as must be able to read the mount (a FUSE mount without allow_other refuses
# every other user, root included). Only the mount's root is looked at: listing the bucket would take minutes.
check_mount() {
    local dropped
    as_service_user stat -- "$MOUNT_POINT"
    if ! "${dropped[@]}" >/dev/null 2>&1; then
        echo "error: $MOUNT_POINT is mounted, but the user the runner runs as cannot read it. A FUSE mount must" \
            "allow other users (mount-s3 --allow-other); a host bind mount must be readable by uid $SERVICE_UID." >&2
        exit 1
    fi
}

# The service's data folder: --data-dir if given, else $QC_RUNNER_SERVICE_DATA (the image sets /data).
data_dir() {
    local previous="" arg
    for arg in "$@"; do
        if [[ $previous == --data-dir ]]; then
            echo "$arg"
            return
        fi
        if [[ $arg == --data-dir=* ]]; then
            echo "${arg#--data-dir=}"
            return
        fi
        previous=$arg
    done
    echo "${QC_RUNNER_SERVICE_DATA:-qc-runner-service}"
}

# A data folder owned by root (a volume made by an image that ran the service as root), or with anything in it not
# owned by the service user (files a root `docker exec` left), is handed to the service user with everything in it
# (chown -R does not follow symbolic links). One owned by anyone else (a host bind mount) is left alone.
own_data_dir() {
    is_root || return 0
    local dir owner
    dir=$(data_dir "$@")
    [[ -d $dir ]] || return 0
    owner=$(stat -c %u -- "$dir")
    if [[ $owner == 0 || ($owner == "$SERVICE_UID" && -n $(find "$dir" ! -user "$SERVICE_UID" -print -quit)) ]]; then
        echo "Giving $dir to $SERVICE_USER (uid $SERVICE_UID): some of it was not theirs." >&2
        chown -R "$SERVICE_UID:$SERVICE_GID" -- "$dir"
    fi
}

is_help() {
    local arg
    for arg in "$@"; do
        [[ $arg == -h || $arg == --help ]] && return 0
    done
    return 1
}

run_args() {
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
}

main() {
    local dropped args
    if [[ ${1:-} == serve ]]; then
        shift
        if ! is_help "$@"; then
            mount_raw
            own_data_dir "$@"
        fi
        as_service_user qc-runner-service "$@"
        exec "${dropped[@]}"
    fi

    if [[ ${1:-} == run ]] && ! is_help "$@"; then
        run_args "$@"
        set -- "${args[@]}"
        mount_raw
    fi

    as_service_user qc-runner "$@"
    exec "${dropped[@]}"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    main "$@"
fi
