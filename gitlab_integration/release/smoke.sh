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
  require "socket"
  require "tempfile"
  require "securerandom"

  Tempfile.create("real-hub-smoke") do |key_file|
    key = SecureRandom.hex(24)
    key_file.write(key)
    key_file.flush
    TCPServer.open("127.0.0.1", 0) do |server|
      ENV["REAL_AGENT_PROGRESS_URL"] = "http://127.0.0.1:#{server.addr[1]}"
      ENV["REAL_AGENT_PROGRESS_KEY_FILE"] = key_file.path
      fixture = Thread.new do
        socket = server.accept
        begin
          line = socket.gets
          headers = []
          while (header = socket.gets) && header != "\r\n"
            headers << header
          end
          length = headers.find { |h| h.downcase.start_with?("content-length:") }.to_s.split(":").last.to_i
          payload = Gitlab::Json.parse(socket.read(length))
          expected = { "operation" => "list", "actor_id" => 7, "username" => "smoke", "fields" => {} }
          valid = line&.start_with?("POST /progress/hub ") && payload == expected &&
            headers.any? { |h| h.split(":", 2).first.casecmp?("Authorization") && h.strip.end_with?("Bearer #{key}") }
          response = valid ? %q({"projects":[],"conversations":[]}) : "{}"
          status = valid ? "200 OK" : "400 Bad Request"
          socket.write("HTTP/1.1 #{status}\r\nContent-Type: application/json\r\n" \
            "Content-Length: #{response.bytesize}\r\nConnection: close\r\n\r\n#{response}")
        ensure
          socket.close
        end
      end
      actor = Struct.new(:id, :username).new(7, "smoke")
      data, status = RealAgent::ProgressBridge.new.hub("list", actor, {})
      abort "Real Hub bridge smoke failed" unless fixture.join(5) && status == 200 && data["projects"] == []
    end
  end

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
    manifest_filename: manifest::RSPACK_MANIFEST_FILENAME).reverse.find { |path| path.end_with?(".js") }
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
for path in "$asset" "$issue" "$hub"; do
    "$@" exec "$container" curl --fail --silent --show-error --max-time 10 "http://127.0.0.1:8181$path" >/dev/null
done
printf 'Verified Rails routes, served MR, Issue and Real Hub assets, and Rspack HTML from %s\n' "$image"
