# frozen_string_literal: true

module RealAgent
  class ProgressBridge
    Unavailable = Class.new(StandardError)

    URL_ENV = 'REAL_AGENT_PROGRESS_URL'
    KEY_FILE_ENV = 'REAL_AGENT_PROGRESS_KEY_FILE'
    PATH = '/progress/mr'
    USERNAME = /\A[a-zA-Z0-9_.-]{1,255}\z/
    MAX_CURSOR = (1 << 53) - 1

    def self.configured?
      ENV[URL_ENV].present? && ENV[KEY_FILE_ENV].present?
    end

    def initialize(noteable_type: 'MergeRequest')
      @path = { 'MergeRequest' => PATH, 'Issue' => '/progress/issue' }.fetch(noteable_type)
      @origin = URI.parse(ENV.fetch(URL_ENV))
      validate_origin!
      @key = File.read(ENV.fetch(KEY_FILE_ENV), 130).strip
      raise Unavailable unless @key.match?(/\A[a-zA-Z0-9]{32,128}\z/)
    rescue URI::InvalidURIError, SystemCallError, KeyError
      raise Unavailable
    end

    def progress(project_id, iid, discussion_id: nil, before_note_id: nil, tracked_note_ids: nil)
      query = { project_id: project_id, iid: iid, discussion_id: discussion_id, before_note_id: before_note_id,
                tracked_note_ids: tracked_note_ids&.join(',') }.compact
      response = Gitlab::HTTP.get(endpoint(@path), **options, query: query)
      raise Unavailable unless response.code == 200

      data = Gitlab::Json.parse(response.body)
      unless data.is_a?(Hash) && data['project_id'] == project_id && data['iid'] == iid &&
          data['bot_username'].is_a?(String) && USERNAME.match?(data['bot_username']) &&
          data['tasks'].is_a?(Array) && data['tasks'].all? { |task| valid_task?(task) } &&
          valid_cursor?(data, discussion_id, before_note_id)
        raise Unavailable
      end

      data
    rescue JSON::ParserError, Gitlab::HTTP::Error, *Gitlab::HTTP::HTTP_ERRORS
      raise Unavailable
    end

    def stop(project_id, iid, note_id, actor_id)
      change_task_state('stop', %w[stopping canceled], project_id, iid, note_id, actor_id)
    end

    def pause(project_id, iid, note_id, actor_id)
      change_task_state('pause', %w[pausing paused], project_id, iid, note_id, actor_id)
    end

    def resume(project_id, iid, note_id, actor_id)
      change_task_state('resume', %w[queued], project_id, iid, note_id, actor_id)
    end

    def retry(project_id, iid, note_id, actor_id, expected_attempt:)
      change_task_state('retry', %w[queued], project_id, iid, note_id, actor_id, expected_attempt: expected_attempt)
    end

    def hub(operation, user, fields)
      body = Gitlab::Json.dump(operation: operation, actor_id: user.id, username: user.username, fields: fields)
      response = Gitlab::HTTP.post(endpoint('/progress/hub'), **options, body: body)
      unless [200, 202, 400, 404, 409].include?(response.code)
        raise Unavailable
      end

      data = Gitlab::Json.parse(response.body)
      raise Unavailable unless data.is_a?(Hash)

      [data, response.code]
    rescue JSON::ParserError, Gitlab::HTTP::Error, *Gitlab::HTTP::HTTP_ERRORS
      raise Unavailable
    end

    private

    def change_task_state(action, outcomes, project_id, iid, note_id, actor_id, **extra)
      body = Gitlab::Json.dump(project_id: project_id, iid: iid, note_id: note_id, actor_id: actor_id, **extra)
      response = Gitlab::HTTP.post(endpoint("#{@path}/#{action}"), **options, body: body)

      case response.code
      when 202
        data = Gitlab::Json.parse(response.body)
        status = data['status'] if data.is_a?(Hash)
        raise Unavailable unless outcomes.include?(status)

        [:accepted, status]
      when 404
        [:not_found, 'task_not_found']
      when 409
        [:conflict, "cannot_#{action}"]
      else
        raise Unavailable
      end
    rescue JSON::ParserError, Gitlab::HTTP::Error, *Gitlab::HTTP::HTTP_ERRORS
      raise Unavailable
    end

    def validate_origin!
      loopback = %w[127.0.0.1 ::1].include?(@origin.hostname)
      tls_or_loopback = @origin.is_a?(URI::HTTPS) || (@origin.is_a?(URI::HTTP) && loopback)
      return if tls_or_loopback && @origin.hostname.present? && @origin.userinfo.nil? &&
        @origin.query.nil? && @origin.fragment.nil? && ['', '/'].include?(@origin.path)

      raise Unavailable
    end

    def valid_task?(task)
      task.is_a?(Hash) && task['note_id'].is_a?(Integer) && task['note_id'].positive? &&
        task['events'].is_a?(Array) && task['events'].all? { |event| event.is_a?(Hash) }
    end

    def valid_cursor?(data, discussion_id, before_note_id)
      cursor = data['next_before_note_id']
      return true if cursor.nil?

      discussion_id && cursor.is_a?(Integer) && cursor.between?(1, MAX_CURSOR) &&
        (!before_note_id || cursor < before_note_id) && cursor == data['tasks'].last&.fetch('note_id')
    end

    def endpoint(path)
      @origin.merge(path).to_s
    end

    def options
      {
        headers: {
          'Authorization' => "Bearer #{@key}",
          'Accept' => 'application/json',
          'Content-Type' => 'application/json'
        },
        extra_allowed_uris: [@origin],
        follow_redirects: false,
        timeout: 4,
        max_bytes: 1.megabyte
      }
    end
  end
end
