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
  %w[issues merge_requests].each do |kind|
    has_route = Rails.application.routes.routes.any? do |route|
      route.defaults[:controller] == "projects/#{kind}/real_agent" && route.defaults[:action] == "thread"
    end
    abort "Missing REAL Agent #{kind} route" unless has_route
  end
  abort "Missing Real Hub routes" unless %w[show exchange].all? do |action|
    Rails.application.routes.routes.any? do |route|
      route.defaults[:controller] == "real_hub" && route.defaults[:action] == action
    end
  end
  abort "Rspack disabled" unless ENV["ENABLE_RSPACK"] == "true"
  manifest = Gitlab::Webpack::Manifest
  asset = manifest.entrypoint_paths("pages.projects.merge_requests.show",
    manifest_filename: manifest::RSPACK_MANIFEST_FILENAME).find { |path| path.end_with?(".js") }
  issue = manifest.entrypoint_paths("pages.projects.work_items",
    manifest_filename: manifest::RSPACK_MANIFEST_FILENAME).reverse.find { |path| path.end_with?(".js") }
  hub = manifest.entrypoint_paths("pages.real_hub.show",
    manifest_filename: manifest::RSPACK_MANIFEST_FILENAME).reverse.find { |path| path.end_with?(".js") }
  runtime = manifest.entrypoint_paths("pages.sessions.new",
    manifest_filename: manifest::RSPACK_MANIFEST_FILENAME).find { |path| File.basename(path).start_with?("runtime.") }
  abort "Missing REAL Agent page asset or login runtime" unless asset && issue && hub && runtime
  puts "#{asset} #{issue} #{hub} #{runtime}"
')
read -r asset issue hub runtime <<< "$assets"
[[ $asset == /assets/webpack/*.js && $issue == /assets/webpack/*.js && $hub == /assets/webpack/*.js && $runtime == /assets/webpack/runtime.*.js ]]
page=$("$@" exec "$container" curl --fail --silent --show-error --max-time 10 http://127.0.0.1:8181/users/sign_in)
if [[ $page != *"$runtime"* ]]; then
    printf 'GitLab HTML did not select the Rspack runtime %s\n' "$runtime" >&2
    exit 1
fi
"$@" exec "$container" curl --fail --silent --show-error --max-time 10 \
    "http://127.0.0.1:8181$asset" "http://127.0.0.1:8181$issue" "http://127.0.0.1:8181$hub" >/dev/null
printf 'Verified Rails routes, served MR, Issue and Real Hub assets, and Rspack HTML from %s\n' "$image"
