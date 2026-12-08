#!/usr/bin/env bash
set -euo pipefail

release=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$1
revision=$2
shift 2
source "$release/../source.sh"
baseline=$(read_gitlab_base "$release/base.json")
read -r version source_commit manifest_digest config_digest <<< "$baseline"
base_manifest=${manifest_digest#sha256:}
base_config=${config_digest#sha256:}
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
checkout_gitlab_source "$source_dir" "$version" "$source_commit"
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
