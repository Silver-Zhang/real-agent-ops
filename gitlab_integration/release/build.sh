#!/usr/bin/env bash
set -euo pipefail

release=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$1
revision=$2
shift 2
upstream=428faaab5de7c7ad87af213696091c1ac1954b5d
base_manifest=5d1a00cb49a3f0817547d47d8bceca2d67e8fe6591984a0e6a3e8deb94ff90fb
base_config=a79271602ff46e487761e9ca1c9003fc0197cadbbaa7bef507e5847c9a7a2f9d
base_archive="${RA_GITLAB_WEB_BASE_DIR:-/var/cache/real-gitlab-web}/$base_manifest.tar"
base="localhost/real-gitlab-base:$base_manifest"
source_dir="$scratch/gitlab"

if [[ ! -r $base_archive || ! -r $base_archive.sha256 ]]; then
    printf 'GitLab base archive or checksum is missing: %s\n' "$base_archive" >&2
    exit 1
fi
archive_digest=$(<"$base_archive.sha256")
if [[ ! $archive_digest =~ ^[a-f0-9]{64}$ ]] ||
    ! printf '%s  %s\n' "$archive_digest" "$base_archive" | sha256sum --check --status; then
    printf 'GitLab base archive checksum mismatch: %s\n' "$base_archive" >&2
    exit 1
fi
"$@" load --input "$base_archive"
image_id=$("$@" image inspect --format '{{.Id}}' "$base_config")
if [[ ${image_id#sha256:} != "$base_config" ]]; then
    printf 'GitLab base image configuration digest mismatch\n' >&2
    exit 1
fi
"$@" tag "$base_config" "$base"

cd "$scratch"
git init --quiet "$source_dir"
git -C "$source_dir" fetch --depth=1 https://gitlab.com/gitlab-org/gitlab.git refs/tags/v19.5.8-ee
git -C "$source_dir" checkout --quiet --detach FETCH_HEAD
test "$(git -C "$source_dir" rev-parse HEAD)" = "$upstream"
bash "$release/../apply.sh" "$source_dir"

# Keep dependency downloads job-local. Use the supported GitLab Node and Yarn line.
node_version=22.23.1
node_archive="node-v$node_version-linux-x64.tar.xz"
curl --fail --silent --show-error --retry 2 --remote-name "https://nodejs.org/dist/v$node_version/$node_archive"
curl --fail --silent --show-error --retry 2 "https://nodejs.org/dist/v$node_version/SHASUMS256.txt" |
    awk -v archive="$node_archive" '$2 == archive {print}' | sha256sum --check -
tar xf "$node_archive"
export PATH="$scratch/node-v$node_version-linux-x64/bin:$PATH"
export COREPACK_HOME="$scratch/corepack" YARN_CACHE_FOLDER="$scratch/yarn-cache"
export NPM_CONFIG_USERCONFIG=/dev/null
cd "$source_dir"
corepack yarn install --frozen-lockfile --non-interactive
corepack yarn jest spec/frontend/real_agent --runInBand --ci
# Browser source maps and precompressed copies are unnecessary in the deployed layer.
export FE_SOURCEMAPS=false FE_COMPRESSION=false
export NODE_ENV=production ENABLE_RSPACK=true
corepack yarn tailwindcss:build
NODE_OPTIONS=--max-old-space-size=3072 RAYON_NUM_THREADS=2 MALLOC_ARENA_MAX=2 corepack yarn build

cd "$scratch"
context="$scratch/context"
mkdir -p "$context/rails/app/"{controllers,services,views}
bash "$release/package.sh" "$source_dir" "$context" "$revision" "$base" "$@"
