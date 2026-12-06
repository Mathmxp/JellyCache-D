#!/usr/bin/env bash
# Build the image, then render mounts from the Unraid host's live inventory.
set -euo pipefail

mode=${1:-compose}
if [[ $# -gt 2 || ( $mode != compose && $mode != template ) || ( $# -eq 2 && $2 != --enable-writes ) ]]; then
    echo "Usage: bash install-unraid.sh [compose|template] [--enable-writes]" >&2
    exit 2
fi
write_args=()
if [[ $# -eq 2 ]]; then write_args+=(--enable-writes); fi
cd "$(dirname "$0")"
repo=$(pwd -P)
if [[ ! -r /proc/self/mountinfo ]]; then
    echo "Run this installer from the Unraid host terminal with the array started." >&2
    exit 1
fi

input="$repo/templates/jellycache-d.xml"
if [[ $mode == compose ]]; then
    target="$repo/docker/docker-compose.disks.json"
    compose=(docker compose --env-file "$repo/.env" -f "$repo/docker/docker-compose.yml")
    # Validate settings and required credentials before replacing the override.
    "${compose[@]}" config --quiet
else
    target=/boot/config/plugins/dockerMan/templates-user/my-jellycache-d.xml
    if [[ -f $target ]]; then
        input=$target
    elif [[ ! -d $(dirname "$target") ]]; then
        echo "Unraid's Docker user-template directory is missing. Enable Docker and retry." >&2
        exit 1
    fi
fi

docker build -t jellycache-d:local -f docker/Dockerfile .
umask 077
staged=$(mktemp "${target}.XXXXXX")
trap 'rm -f -- "$staged"' EXIT
# Redirect on the host. A container's own mountinfo describes a different namespace.
docker run --rm -i --read-only --network none \
    --mount "type=bind,source=$input,target=/template.xml,readonly" \
    jellycache-d:local python -m core.unraid_install "$mode" --template /template.xml "${write_args[@]}" \
    </proc/self/mountinfo >"$staged"
if [[ $mode == compose ]]; then
    "${compose[@]}" -f "$staged" config --quiet
fi
if ! cmp -s -- "$staged" "$target"; then
    mv -f -- "$staged" "$target"
fi

if [[ $mode == compose ]]; then
    "${compose[@]}" -f "$target" up -d --no-build
else
    echo "Template saved to $target. Select my-jellycache-d in the Docker tab and apply it."
fi
