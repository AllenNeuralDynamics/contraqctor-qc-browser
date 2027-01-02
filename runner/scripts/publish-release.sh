#!/usr/bin/env bash
# Publish all images from one tagged checkout, then announce that tag as a GitHub release.
set -euo pipefail

repo=AllenNeuralDynamics/contraqctor-qc-browser
registry=ghcr.io/allenneuraldynamics/contraqctor-qc
root="$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)"
release=${1:-}
if [[ ! $release =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ || $# != 1 ]]; then
    echo "Usage: $0 vX.Y.Z" >&2
    exit 2
fi
version=${release#v}
commit="$(git -C "$root" rev-parse "refs/tags/$release^{commit}")"
if [[ $(git -C "$root" rev-parse HEAD) != "$commit" || -n $(git -C "$root" status --porcelain) ]]; then
    echo "Check out $release with a clean worktree before publishing." >&2
    exit 1
fi
# Check GitHub for the tag and release before pushing any images.
remote_commit="$(gh api "repos/$repo/commits/$release" --jq .sha)"
if [[ $remote_commit != "$commit" ]]; then
    echo "Push $release for this exact commit to GitHub before publishing." >&2
    exit 1
fi
if gh release view "$release" --repo "$repo" >/dev/null 2>&1; then
    echo "Release $release already exists." >&2
    exit 1
fi

build() {
    local name=$1 dockerfile=$2 context=$3
    docker buildx build --platform linux/amd64 --push \
        --file "$root/$dockerfile" \
        --tag "$registry-$name:$version" \
        --label "org.opencontainers.image.source=https://github.com/$repo" \
        --label "org.opencontainers.image.revision=$commit" \
        --build-arg "GIT_SHA=$commit" "$root/$context"
}

for pipeline in vr-foraging dynamic-foraging fip; do
    build "$pipeline" "runner/pipelines/$pipeline/Dockerfile" runner
done
build prefect runner/orchestration/Dockerfile runner/orchestration

gh release create "$release" --repo "$repo" --verify-tag --generate-notes
