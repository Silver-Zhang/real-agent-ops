#!/usr/bin/env bash
set -euo pipefail
umask 077

release=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch="/tmp/ra-ci-gitlab-web.$CI_JOB_ID"
engine=(podman --root "$scratch/store" --runroot "$scratch/run")

clean() {
    local directory=$1
    [[ -d $directory && ! -L $directory && -O $directory ]] || return 0
    if [[ -d $directory/store ]]; then
        podman --root "$directory/store" --runroot "$directory/run" system reset --force >/dev/null
    fi
    podman unshare rm -rf -- "$directory"
}

if [[ ${1:-} == --clean ]]; then
    clean "$scratch"
    exit
fi

# CI's existing resource group serializes jobs using this Runner-local workspace.
for abandoned in /tmp/ra-ci-gitlab-web.*; do
    [[ ${abandoned##*.} =~ ^[0-9]+$ && $abandoned != "$scratch" ]] || continue
    clean "$abandoned"
done
mkdir "$scratch"
trap 'clean "$scratch"' EXIT
revision=$CI_COMMIT_SHA
ref="localhost/real-gitlab-web:$revision"
bash "$release/build.sh" "$scratch" "$revision" "${engine[@]}"
bash "$release/smoke.sh" "$ref" "${engine[@]}"
read -r config_digest < <("${engine[@]}" image inspect --format '{{.Id}}' "$ref")
config_digest=${config_digest#sha256:}
"${engine[@]}" save --format docker-archive "$ref" | gzip -1 > "$scratch/image.tar.gz"
read -r digest _ < <(sha256sum "$scratch/image.tar.gz")
printf 'GitLab web configuration SHA256 %s, archive SHA256 %s\n' "$config_digest" "$digest"

# Skip this candidate if main now contains different GitLab image inputs.
git fetch --quiet --no-tags origin "refs/heads/$CI_DEFAULT_BRANCH"
if ! git diff --quiet "$revision" FETCH_HEAD -- \
    gitlab_integration/apply.sh \
    gitlab_integration/mr-19.5.8-ee.patch \
    ':(glob)gitlab_integration/overlay/app/**/*' \
    gitlab_integration/release/build.sh \
    gitlab_integration/release/package.sh; then
    printf 'A newer GitLab web candidate supersedes %s\n' "$revision"
    exit 0
fi
{
    printf '%s\n' "$revision" "$digest" "$config_digest"
    cat "$scratch/image.tar.gz"
} | ssh -T -F "$HOME/.ssh/real-gitlab-web-deploy.conf" real-gitlab-production
