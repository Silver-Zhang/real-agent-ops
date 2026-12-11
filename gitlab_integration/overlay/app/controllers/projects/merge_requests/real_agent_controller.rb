# frozen_string_literal: true

module Projects
  module MergeRequests
    class RealAgentController < Projects::MergeRequests::ApplicationController
      include ::RealAgentPanel

      private

      def panel_noteable
        @merge_request
      end
    end
  end
end
