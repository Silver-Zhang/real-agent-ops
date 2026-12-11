#!/usr/bin/env bash
set -euo pipefail

# The caller owns this fresh build context and may remove it after packaging.
source_dir=$1
context=$2
revision=$3
base=$4
shift 4
test -f "$source_dir/public/assets/webpack/manifest.rspack.json"
test -d "$context/rails"
integration=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
git -C "$source_dir" apply --reverse --check "$integration/mr.patch"

cd "$source_dir"
for file in config/routes.rb config/routes/{issues,merge_requests}.rb \
        lib/sidebars/{projects,your_work}/panel.rb lib/sidebars/real_hub_menu.rb \
        app/views/projects/merge_requests/_page.html.haml \
        app/views/projects/work_items/{index,show}.html.haml; do
    install -D -m 0644 "$file" "$context/rails/$file"
done
for directory in controllers services views; do
    cp -a "$integration/overlay/app/$directory/." "$context/rails/app/$directory/"
done
install -m 0644 app/assets/builds/tailwind.css "$context/tailwind.css"
mv public/assets/webpack "$context/webpack"
# The private CI umask must not restrict the Rails user inside the image.
chmod -R u=rwX,go=rX "$context/rails" "$context/webpack"
cat > "$context/Containerfile" <<'CONTAINERFILE'
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG REVISION
LABEL org.opencontainers.image.revision=${REVISION}
ENV ENABLE_RSPACK=true
WORKDIR /opt/gitlab/embedded/service/gitlab-rails
COPY rails/ ./
COPY webpack/ public/assets/webpack/
COPY tailwind.css /tmp/real-gitlab-web/tailwind.css
RUN PATH="/opt/gitlab/embedded/bin:$PATH" bundle exec ruby -rsprockets -e 'assets = Sprockets::Environment.new; assets.append_path("/tmp/real-gitlab-web"); Sprockets::Manifest.new(assets, "public/assets").compile("tailwind.css")' \
    && rm /tmp/real-gitlab-web/tailwind.css
WORKDIR /
CONTAINERFILE
"$@" build --format docker --pull=never --network=none --file "$context/Containerfile" --build-arg "BASE_IMAGE=$base" \
    --build-arg "REVISION=$revision" --tag "localhost/real-gitlab-web:$revision" "$context"
