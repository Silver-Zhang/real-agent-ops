#!/usr/bin/env bash
set -euo pipefail

image=$1
shift
fixture=$(cat <<'RUBY'
external_url 'http://127.0.0.1:8181'
puma['worker_processes'] = 0
sidekiq['concurrency'] = 5
gitlab_rails['env'] = { 'ENABLE_RSPACK' => 'true' }
prometheus_monitoring['enable'] = false
registry['enable'] = false
gitlab_exporter['enable'] = false
RUBY
)
container=$("$@" run --detach --network none --shm-size 256m \
    --env "GITLAB_OMNIBUS_CONFIG=$fixture" "$image")
trap '"$@" rm --force --volumes "$container" >/dev/null' EXIT

timeout 10m "$@" exec "$container" bash -ec '
    until curl --fail --silent --max-time 3 "http://127.0.0.1:8181/-/readiness?all=1" >/dev/null &&
        curl --fail --silent --max-time 10 http://127.0.0.1:8181/users/sign_in >/dev/null; do
        sleep 2
    done
'
assets=$("$@" exec "$container" gitlab-rails runner '
  has_route = Rails.application.routes.routes.any? do |route|
    route.defaults[:controller] == "projects/merge_requests/real_agent" &&
      route.defaults[:action] == "thread"
  end
  abort "Missing REAL Agent routes" unless has_route
  abort "Rspack disabled" unless ENV["ENABLE_RSPACK"] == "true"
  manifest = Gitlab::Webpack::Manifest
  asset = manifest.entrypoint_paths("pages.projects.merge_requests.show",
    manifest_filename: manifest::RSPACK_MANIFEST_FILENAME).find { |path| path.end_with?(".js") }
  runtime = manifest.entrypoint_paths("pages.sessions.new",
    manifest_filename: manifest::RSPACK_MANIFEST_FILENAME).find { |path| File.basename(path).start_with?("runtime.") }
  abort "Missing MR asset or login runtime" unless asset && runtime
  puts "#{asset} #{runtime}"
')
read -r asset runtime <<< "$assets"
[[ $asset == /assets/webpack/*.js && $runtime == /assets/webpack/runtime.*.js ]]
page=$("$@" exec "$container" curl --fail --silent --show-error --max-time 10 http://127.0.0.1:8181/users/sign_in)
if [[ $page != *"$runtime"* ]]; then
    printf 'GitLab HTML did not select the Rspack runtime %s\n' "$runtime" >&2
    exit 1
fi
"$@" exec "$container" curl --fail --silent --show-error --max-time 10 "http://127.0.0.1:8181$asset" >/dev/null
printf 'Verified GitLab Rails route, served MR asset and Rspack HTML from %s\n' "$image"
