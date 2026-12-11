# frozen_string_literal: true

module RealAgentPanel
  extend ActiveSupport::Concern

  included do
    before_action :authenticate_user!
    before_action :require_bridge!
    rescue_from ::RealAgent::ProgressBridge::Unavailable, with: :bridge_unavailable
  end

  PUBLIC_FAILURES = %w[
    stream rate_limit quota auth reply_unconfirmed reply_refused baseline_unavailable preflight_timeout
    developer_access_required source_access workspace_conflict task_route_unavailable execution_timeout
    execution_failed outcome_unconfirmed
  ].freeze
  PUBLIC_STAGES = %w[
    checking_mr checking_issue selecting_route preparing_worker running_agent waiting_compute running_compute
    waiting_retry manual_retry stop_requested pause_requested agent_update execution_route context_usage agent_message
  ].freeze
  PUBLIC_ACTIVITIES = %w[
    inspect_diff inspect_ci compare_versions verify_finding prepare_check confirmed_finding
    unconfirmed_finding build_passed build_failed tests_result writing_summary
  ].freeze
  PUBLIC_RETRY_REASONS = %w[stream rate_limit].freeze
  EXECUTION_BACKENDS = %w[opencode claude-code].freeze
  EXECUTION_CONTEXTS = %w[new resumed isolated].freeze
  EXECUTION_ROUTE_FIELDS = %w[provider profile model effort selector selector_protocol].freeze
  EXECUTION_LABEL = /\A[A-Za-z0-9][A-Za-z0-9._\/:@+-]{0,119}\z/
  VENDOR_LABEL = /\A[A-Za-z0-9\u3400-\u9fff][A-Za-z0-9_. \u3400-\u9fff-]{0,63}\z/
  EVENT_TIMESTAMP = /\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)\z/
  DISCUSSION_ID = /\A[0-9a-f]{40}\z/
  NOTE_ID = /\A[1-9][0-9]{0,18}\z/

  def show
    id = discussion_id
    return discussion_not_found if params.key?(:discussion_id) && !id

    before_id = progress_cursor
    if params.key?(:before_note_id) && (!id || !before_id)
      return render json: { status: 'invalid_progress_cursor' }, status: :bad_request
    end

    return discussion_not_found if id && !discussion_service.origin(id)

    payload = progress_page(id, before_id)
    unless id
      response.headers['Cache-Control'] = 'no-store'
      payload[:hub_conversations] = private_hub_conversations
    end
    render json: payload
  end

  def stop
    change_task_state(:stop)
  end

  def pause
    change_task_state(:pause)
  end

  def resume
    change_task_state(:resume)
  end

  def retry
    change_task_state(:retry)
  end

  def discussions
    render json: discussion_service.list(params.permit(:cursor)[:cursor])
  end

  def thread
    if params.key?(:note_id)
      origin = discussion_service.note(note_id)
      id = origin&.discussion_id
    else
      id = discussion_id
    end

    result = discussion_service.thread(id) if id
    return discussion_not_found unless result

    render json: result
  end

  private

  def private_hub_conversations
    return [] unless can?(current_user, :push_code, project)

    kind = panel_noteable.is_a?(Issue) ? 'issue' : 'mr'
    data, status = bridge.hub('related', current_user, { project_id: project.id, iid: panel_noteable.iid, kind: kind })
    return [] unless status == 200 && data['conversations'].is_a?(Array)

    data['conversations'].filter_map do |item|
      id = item['id']
      title = item['title']
      next unless id.is_a?(Integer) && id.between?(1, ::RealAgent::ProgressBridge::MAX_CURSOR) && title.is_a?(String)

      { id: id, title: title, url: real_hub_path(project_id: project.id, conversation: id) }
    end
  rescue ::RealAgent::ProgressBridge::Unavailable
    []
  end

  def progress_page(id, before_id)
    loop do
      query = { discussion_id: id, before_note_id: before_id }.compact
      data = bridge.progress(project.id, panel_noteable.iid, **query)
      tasks = visible_tasks(data.fetch('tasks'), discussion_id: id, before_id: before_id)
      next_id = data['next_before_note_id'] if id

      # Resume from the last visible row. A page of hidden notes is never sent to the browser.
      if next_id && tasks.empty?
        before_id = next_id
        next
      end

      return {
        project_id: project.id, iid: panel_noteable.iid, bot_username: data.fetch('bot_username'),
        tasks: tasks
      }.tap do |payload|
        payload[:next_before_note_id] = next_id ? tasks.last.fetch('note_id') : nil if id
      end
    end
  end

  def visible_tasks(tasks, discussion_id:, before_id:)
    ids = tasks.flat_map { |task| task.values_at('note_id', 'reply_note_id') }
      .select { |note_id| note_id.is_a?(Integer) && note_id.positive? }
    notes = discussion_service.visible_notes.where(id: ids).preload(:author, :noteable).index_by(&:id)
    tasks.filter_map do |task|
      note = notes[task['note_id']]
      next unless discussion_service.visible?(note)
      next if discussion_id && note.discussion_id != discussion_id
      next if before_id && note.id >= before_id

      projected = task.slice('note_id', 'state', 'created_at', 'updated_at', 'started_at', 'finished_at')
      attempts = task['attempts']
      if attempts.is_a?(Integer) && attempts.between?(0, ::RealAgent::ProgressBridge::MAX_CURSOR)
        projected['attempts'] = attempts
      end
      restricted = panel_noteable.is_a?(Issue) && !can?(current_user, :download_code, project)
      projected['failure'] = task['failure'] if PUBLIC_FAILURES.include?(task['failure']) && !restricted
      if discussion_id && panel_noteable.is_a?(Issue) && !restricted && (report = task['issue_report']).is_a?(Hash)
        source = report['source_mr']
        source_project = report['source_project']
        readable_source = source_project.nil? || (source_project.is_a?(Integer) &&
          (origin = Project.find_by_id(source_project)) && can?(current_user, :download_code, origin))
        if readable_source && (source.nil? || (source.is_a?(Integer) && (mr = project.merge_requests.find_by_iid(source)) &&
            can?(current_user, :read_merge_request, mr)))
          projected['issue_report'] = report['text'].truncate(12_000) if report['text'].is_a?(String)
        end
      end
      if discussion_id && panel_noteable.is_a?(Issue) && !restricted && task['delivery_mr'].is_a?(Integer)
        mr = project.merge_requests.find_by_iid(task['delivery_mr'])
        if mr && can?(current_user, :read_merge_request, mr)
          projected['delivery_mr'] = { iid: mr.iid, url: project_merge_request_path(project, mr) }
        end
      end
      events = task['events'].filter_map { |event| public_event(event, restricted: restricted) }
      reply = notes[task['reply_note_id']]
      can_control = can_control?(note)
      projected.merge(
        discussion_id: note.discussion_id,
        reply_note_id: discussion_service.visible?(reply) && reply.discussion_id == note.discussion_id ? reply.id : nil,
        events: events,
        can_stop: task['can_stop'] != false && %w[queued running paused].include?(task['state']) &&
          events.none? { |event| event['stage'] == 'stop_requested' } && can_control,
        can_pause: task['can_pause'] == true && can_control,
        can_resume: task['can_resume'] == true && can_control,
        can_retry: task['can_retry'] == true && projected['attempts'].to_i.positive? && can_control
      )
    end
  end

  def change_task_state(action)
    note = selected_note
    return task_not_found unless discussion_service.visible?(note)
    return render json: { status: "cannot_#{action}" }, status: :forbidden unless can_control?(note)

    options = {}
    if action == :retry
      attempt = positive_integer_parameter(:expected_attempt)
      return render json: { status: 'invalid_expected_attempt' }, status: :bad_request unless attempt

      options[:expected_attempt] = attempt
    end

    status, outcome = bridge.public_send(action, project.id, panel_noteable.iid, note.id, current_user.id, **options)
    render json: { status: outcome }, status: status
  end

  def discussion_service
    @discussion_service ||= ::RealAgent::Discussions.new(noteable: panel_noteable, project: project, user: current_user)
  end

  def discussion_id
    id = params.permit(:discussion_id)[:discussion_id].to_s
    id if DISCUSSION_ID.match?(id)
  end

  def public_event(event, restricted: false)
    stage = event['stage']
    return unless PUBLIC_STAGES.include?(stage)
    if panel_noteable.is_a?(Issue)
      return if stage == 'agent_message'
      return if %w[agent_update execution_route context_usage].include?(stage) && restricted
    end

    projection = { 'stage' => stage }
    at = event['at']
    projection['at'] = at if at.is_a?(String) && EVENT_TIMESTAMP.match?(at)

    if stage == 'agent_update'
      activity = event['activity']
      return unless PUBLIC_ACTIVITIES.include?(activity)

      projection['activity'] = activity
      if activity == 'tests_result'
        passed, failed = event.values_at('passed', 'failed')
        return unless [passed, failed].all? { |count| count.is_a?(Integer) && count.between?(0, 99_999) }

        projection.merge!('passed' => passed, 'failed' => failed)
      end
    elsif stage == 'execution_route'
      return public_execution_route(event, projection)
    elsif stage == 'context_usage'
      return public_context_usage(event, projection)
    elsif stage == 'agent_message'
      message = event['message']
      return unless message.is_a?(String) && message.present? &&
        message.length <= 500 && !message.match?(/[[:cntrl:]]/)

      projection['message'] = message
    elsif stage == 'manual_retry'
      reason = event['reason']
      projection['reason'] = reason if PUBLIC_FAILURES.include?(reason) && !restricted
    elsif stage == 'waiting_retry'
      retry_number, retry_at, reason = event.values_at('retry', 'retry_at', 'reason')
      return unless retry_number.is_a?(Integer) && retry_number.between?(1, 3) &&
        retry_at.is_a?(Numeric) && retry_at.finite? && PUBLIC_RETRY_REASONS.include?(reason)

      projection.merge!('retry' => retry_number, 'retry_at' => retry_at, 'reason' => reason)
    end

    projection
  end

  def public_execution_route(event, projection)
    backend = event['backend']
    return unless EXECUTION_BACKENDS.include?(backend)

    projection['backend'] = backend
    context = event['context']
    projection['context'] = context if EXECUTION_CONTEXTS.include?(context)
    vendor = event['vendor']
    projection['vendor'] = vendor if vendor.is_a?(String) && VENDOR_LABEL.match?(vendor)
    EXECUTION_ROUTE_FIELDS.each do |name|
      value = event[name]
      projection[name] = value if value.is_a?(String) && EXECUTION_LABEL.match?(value)
    end
    projection
  end

  def public_context_usage(event, projection)
    input = event['input_tokens']
    if input.is_a?(Integer) && input.between?(0, ::RealAgent::ProgressBridge::MAX_CURSOR)
      projection['input_tokens'] = input
    end
    model = event['reported_model']
    projection['reported_model'] = model if model.is_a?(String) && EXECUTION_LABEL.match?(model)
    return unless projection.key?('input_tokens') || projection.key?('reported_model')

    window = event['context_window']
    if window.is_a?(Integer) && window.between?(1, ::RealAgent::ProgressBridge::MAX_CURSOR)
      projection['context_window'] = window
      source = event['window_source']
      projection['window_source'] = source if %w[configured cli].include?(source)
    end
    projection
  end

  def require_bridge!
    response.headers['Cache-Control'] = 'no-store'
    head :not_found unless ::RealAgent::ProgressBridge.configured?
  end

  def bridge
    @bridge ||= ::RealAgent::ProgressBridge.new(noteable_type: panel_noteable.class.polymorphic_name)
  end

  def selected_note
    id = note_id
    discussion_service.note(id) if id
  end

  def note_id
    id = params.permit(:note_id)[:note_id].to_s
    id if NOTE_ID.match?(id)
  end

  def progress_cursor
    positive_integer_parameter(:before_note_id)
  end

  def positive_integer_parameter(name)
    value = params.permit(name)[name].to_s
    return unless NOTE_ID.match?(value)

    number = value.to_i
    number if number <= ::RealAgent::ProgressBridge::MAX_CURSOR
  end

  def can_control?(note)
    access = project.team.max_member_access_for_user(current_user)
    access >= Gitlab::Access::MAINTAINER ||
      (note.author_id == current_user.id && (!panel_noteable.is_a?(Issue) || access >= Gitlab::Access::DEVELOPER))
  end

  def task_not_found
    render json: { status: 'task_not_found' }, status: :not_found
  end

  def discussion_not_found
    render json: { status: 'discussion_not_found' }, status: :not_found
  end

  def bridge_unavailable
    render json: { status: 'agent_unavailable' }, status: :service_unavailable
  end
end
