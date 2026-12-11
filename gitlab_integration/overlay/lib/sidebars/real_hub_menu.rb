# frozen_string_literal: true

module Sidebars
  class RealHubMenu < ::Sidebars::Menu
    override :title
    def title
      _('Real Hub')
    end

    override :sprite_icon
    def sprite_icon
      'comment'
    end

    override :link
    def link
      real_hub_path(project_id: project&.id)
    end

    override :active_routes
    def active_routes
      { path: 'real_hub#show' }
    end

    override :render?
    def render?
      context.current_user && ::RealAgent::ProgressBridge.configured? &&
        (!project || can?(context.current_user, :download_code, project))
    end

    private

    def project
      context.container if context.container.is_a?(::Project)
    end
  end
end
