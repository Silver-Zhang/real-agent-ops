# frozen_string_literal: true

class RealHubController < ApplicationController
  feature_category :team_planning
  wrap_parameters false
  before_action :authenticate_user!
  before_action :require_real_hub!
  rescue_from ::RealAgent::ProgressBridge::Unavailable, with: :bridge_unavailable

  def show
    if params[:origin].present?
      discussion = source_discussion(params[:origin])
      return render_404 unless discussion

      @hub_project, @origin = discussion.values_at(:project, :url)
      return
    end

    return unless params[:project_id].present?

    @hub_project = Project.find_by_id(params[:project_id])
    render_404 unless @hub_project && can?(current_user, :download_code, @hub_project)
  end

  def exchange
    response.headers['Cache-Control'] = 'no-store'
    operation = params[:operation]
    unless %w[list read send act thread followup].include?(operation) && request.content_length.to_i <= 32.kilobytes
      return render json: { status: 'invalid_request' }, status: :bad_request
    end

    fields = request.request_parameters.except('operation')
    return read_thread(fields) if operation == 'thread'
    return followup(fields) if operation == 'followup'

    data, status = ::RealAgent::ProgressBridge.new.hub(operation, current_user, fields)
    render json: data, status: status
  end

  private

  def append_info_to_payload(payload)
    super
    payload[:params] = {} if action_name == 'exchange'
  end

  def source_discussion(value)
    return unless value.is_a?(String) && value.bytesize <= 1200

    parsed = URI.parse(value)
    local = URI.parse(Gitlab.config.gitlab.url)
    return if parsed.opaque || parsed.path.nil? || (parsed.scheme && parsed.host.nil?)
    return unless parsed.host.nil? || [parsed.scheme, parsed.host, parsed.port] == [local.scheme, local.host, local.port]
    return if parsed.userinfo || parsed.query

    path = parsed.path.delete_prefix(local.path.to_s.delete_suffix('/'))
    match = %r{\A/([a-zA-Z0-9._/-]+)/-/(issues|work_items|merge_requests)/([1-9][0-9]{0,14})\z}.match(path)
    note_id = /\Anote_([1-9][0-9]{0,14})\z/.match(parsed.fragment.to_s)
    return unless match && note_id

    project = Project.find_by_full_path(match[1])
    return unless project

    merge_request = match[2] == 'merge_requests'
    target = (merge_request ? project.merge_requests : project.issues).find_by_iid(match[3])
    permission = merge_request ? :read_merge_request : :read_issue
    return unless target && can?(current_user, permission, target)
    return unless merge_request || target.work_item_type&.issue?

    service = ::RealAgent::Discussions.new(noteable: target, project: project, user: current_user)
    note = service.note(note_id[1])
    root = service.origin(note.discussion_id) if note
    return unless root && !root.internal? && !note.internal?

    { project: project, target: target, service: service, root: root, url: Gitlab::UrlBuilder.build(root) }
  rescue URI::InvalidURIError
    nil
  end

  def read_thread(fields)
    source = source_discussion(fields['origin'])
    return render_404 unless source

    tracked = fields.fetch('tracked', [])
    valid_ids = tracked.is_a?(Array) && tracked.size <= 20 && tracked.all? do |id|
      id.is_a?(Integer) && id.between?(1, ::RealAgent::ProgressBridge::MAX_CURSOR)
    end
    return render json: { status: 'invalid_note_ids' }, status: :bad_request unless valid_ids

    project, target, service, root = source.values_at(:project, :target, :service, :root)
    bridge = ::RealAgent::ProgressBridge.new(noteable_type: target.class.polymorphic_name)
    data = bridge.progress(project.id, target.iid, discussion_id: root.discussion_id)
    progress = data['tasks']
    if tracked.present?
      missing = tracked - progress.pluck('note_id')
      owned = service.visible_notes.with_discussion_ids(root.discussion_id)
        .where(id: missing, author_id: current_user.id).select { |note| service.visible?(note) }.map(&:id)
      if owned.present?
        progress += bridge.progress(project.id, target.iid, discussion_id: root.discussion_id,
          tracked_note_ids: owned)['tasks']
      end
    end
    visible = service.visible_notes.where(id: progress.pluck('note_id'))
    visible_ids = visible.select { |note| service.visible?(note) }.map(&:id).to_set
    tasks = progress.filter_map do |task|
      task.slice('note_id', 'state', 'updated_at') if visible_ids.include?(task['note_id'])
    end
    render json: { thread: service.thread(root.discussion_id), tasks: tasks, bot: data['bot_username'],
                   can_reply: can_assign?(bridge, project, target) }
  end

  def followup(fields)
    source = source_discussion(fields['origin'])
    return render_404 unless source

    project, target, service, root = source.values_at(:project, :target, :service, :root)
    body, request_id = fields.values_at('body', 'request_id')
    unless body.is_a?(String) && body.present? && body.bytesize <= 24_000 &&
        request_id.is_a?(String) && request_id.match?(/\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\z/)
      return render json: { status: 'invalid_message' }, status: :bad_request
    end

    bridge = ::RealAgent::ProgressBridge.new(noteable_type: target.class.polymorphic_name)
    return render_404 unless can_assign?(bridge, project, target)

    bot = bridge.progress(project.id, target.iid, discussion_id: root.discussion_id).fetch('bot_username')
    marker = "<!-- real-agent-thread-reply:#{root.discussion_id}:#{request_id} -->"
    content = "@#{bot} #{body.strip.gsub(/^([ \t]*)\//, '\\1​/')}\n\n#{marker}"
    note = root.with_lock do
      existing = service.visible_notes.with_discussion_ids(root.discussion_id).where(author_id: current_user.id)
        .where('notes.note LIKE ?', "%#{marker}").first
      next existing if existing

      ::Notes::CreateService.new(project, current_user, note: content, noteable_type: target.class.polymorphic_name,
        noteable_id: target.id, in_reply_to_discussion_id: root.discussion_id).execute
    end
    unless note&.persisted? && note.note == content && note.discussion_id == root.discussion_id
      return render json: { status: 'followup_unconfirmed' }, status: :conflict
    end

    render json: { note_id: note.id, url: Gitlab::UrlBuilder.build(note) }, status: :accepted
  end

  def can_assign?(bridge, project, target)
    return false unless can?(current_user, :create_note, target)
    return false if target.is_a?(Issue) && target.confidential?

    data, status = bridge.hub('comment', current_user, { project_id: project.id, project_path: project.full_path,
      iid: target.iid, kind: target.class.polymorphic_name })
    status == 200 && data['allowed'] == true
  end

  def require_real_hub!
    render_404 unless ::RealAgent::ProgressBridge.configured?
  end

  def bridge_unavailable
    render json: { status: 'hub_unavailable' }, status: :service_unavailable
  end
end
