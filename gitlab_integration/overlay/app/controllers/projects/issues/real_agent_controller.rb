# frozen_string_literal: true

module Projects
  module Issues
    class RealAgentController < Projects::ApplicationController
      include ::RealAgentPanel

      before_action :authorize_panel_issue!
      feature_category :team_planning

      private

      def panel_noteable
        @panel_noteable ||= project.issues.find_by_iid!(params[:id])
      end

      def authorize_panel_issue!
        render_404 unless panel_noteable.work_item_type&.issue? && can?(current_user, :read_issue, panel_noteable)
      end
    end
  end
end
