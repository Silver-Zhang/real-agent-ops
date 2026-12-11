# frozen_string_literal: true

module RealAgent
  # Project GitLab's native discussions and rendered notes for the sidebar.
  class Discussions
    def initialize(noteable:, project:, user:)
      @noteable = noteable
      @project = project
      @user = user
    end

    def list(cursor)
      finder = Issuable::DiscussionsListService.new(@user, @noteable, {
        notes_filter: UserPreference::NOTES_FILTERS.fetch(:only_comments),
        include_synthetic_notes: false,
        sort: :created_desc,
        cursor: cursor
      })
      discussions = finder.execute.filter_map do |discussion|
        notes = discussion.notes.select { |note| visible?(note) }
        next if notes.empty?

        summary(notes)
      end

      { discussions: discussions, next_cursor: finder.paginator&.cursor_for_next_page.presence }
    end

    def thread(discussion_id)
      notes = visible_notes.with_discussion_ids(discussion_id)
        .with_web_entity_associations.inc_relations_for_view(@noteable)
        .order_created_at_id_asc
        .select { |note| visible?(note) }
      return if notes.empty?

      first = notes.first
      {
        id: first.discussion_id,
        root_note_id: first.id,
        title: excerpt(first),
        discussion_url: discussion_url(first),
        notes: notes.map { |note| present_note(note) }
      }
    end

    def note(id)
      found = visible_notes.find_by_id(id)
      found if visible?(found)
    end

    def origin(discussion_id)
      root = @noteable.notes.where(project_id: @project.id).with_discussion_ids(discussion_id).order_created_at_id_asc.first
      root if visible?(root)
    end

    def visible_notes
      NotesFinder.new(@user, target: @noteable, project: @project, # rubocop:disable CodeReuse/Finder
        notes_filter: UserPreference::NOTES_FILTERS.fetch(:only_comments)).execute
        .where(project_id: @project.id, noteable_type: @noteable.class.polymorphic_name, noteable_id: @noteable.id)
    end

    def visible?(note)
      note && !note.system? && note.noteable_type == @noteable.class.polymorphic_name &&
        note.noteable_id == @noteable.id && note.project_id == @project.id &&
        (!note.hidden? || @user.can_admin_all_resources?) && note.readable_by?(@user) &&
        (!note.internal? || Ability.allowed?(@user, :read_internal_note, @project))
    end

    private

    def summary(notes)
      first = notes.first
      latest = notes.last
      {
        id: first.discussion_id,
        root_note_id: first.id,
        title: excerpt(first),
        author: author(first),
        updated_at: latest.created_at,
        note_count: notes.length,
        location: location(first),
        latest: { author: author(latest), title: excerpt(latest) }
      }
    end

    def location(note)
      return unless note.is_a?(DiffNote) && (position = note.position)

      if position.new_line
        { path: position.new_path, line: position.new_line, side: 'new' }
      elsif position.old_line
        { path: position.old_path, line: position.old_line, side: 'old' }
      else
        { path: position.new_path || position.old_path }
      end
    end

    def excerpt(note)
      html = presenter(note).note_first_line_html
      CGI.unescapeHTML(ActionView::Base.full_sanitizer.sanitize(html).to_s).squish.truncate(125).presence || _('Comment')
    end

    def present_note(note)
      {
        id: note.id,
        html: presenter(note).note_html,
        author: author(note),
        created_at: note.created_at,
        url: Gitlab::UrlBuilder.build(note)
      }
    end

    def discussion_url(note)
      discussion = note.to_discussion
      if discussion.diff_discussion? && (versions = discussion.merge_request_version_params)
        return Gitlab::Routing.url_helpers.diffs_project_merge_request_path(
          @project, @noteable, versions.merge(anchor: discussion.line_code)
        )
      end

      Gitlab::UrlBuilder.build(note)
    end

    def presenter(note)
      NotePresenter.new(note, current_user: @user) # rubocop:disable CodeReuse/Presenter
    end

    def author(note)
      user = note.author
      return unless user

      { name: user.name, username: user.username, avatar_url: user.avatar_url }
    end
  end
end
