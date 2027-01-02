#!/usr/bin/env bash
# Publish all images from one tagged checkout, then announce that tag as a GitHub release.
set -euo pipefail

release=${1:-}
if [[ $# != 1 || ! $release =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "Usage: $0 vX.Y.Z" >&2
    exit 2
fi
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
repo=AllenNeuralDynamics/contraqctor-qc-browser
registry=ghcr.io/allenneuraldynamics/contraqctor-qc

commit="$(gh api "repos/$repo/commits/refs/tags/$release" --jq .sha)"
if [[ $(git rev-parse HEAD) != "$commit" || -n $(git status --porcelain) ]]; then
    echo "Use a clean checkout of the GitHub tag $release." >&2
    exit 1
fi
if gh release view "$release" --repo "$repo" >/dev/null 2>&1; then
    echo "Release $release already exists." >&2
    exit 1
fi

build() {
    local name=$1 dockerfile=$2 context=$3
    docker buildx build --platform linux/amd64 --push \
        --file "$dockerfile" \
        --tag "$registry-$name:${release#v}" \
        --label "org.opencontainers.image.source=https://github.com/$repo" \
        --label "org.opencontainers.image.revision=$commit" \
        --build-arg "GIT_SHA=$commit" "$context"
}

for pipeline in vr-foraging dynamic-foraging fip; do
    build "$pipeline" "runner/pipelines/$pipeline/Dockerfile" runner
done
build prefect runner/orchestration/Dockerfile runner/orchestration

gh release create "$release" --repo "$repo" --verify-tag --generate-notes
