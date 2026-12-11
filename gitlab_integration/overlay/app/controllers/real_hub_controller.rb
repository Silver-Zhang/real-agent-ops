# frozen_string_literal: true

class RealHubController < ApplicationController
  feature_category :team_planning
  before_action :authenticate_user!
  before_action :require_real_hub!
  rescue_from ::RealAgent::ProgressBridge::Unavailable, with: :bridge_unavailable

  def show
    return unless params[:project_id].present?

    @hub_project = Project.find_by_id(params[:project_id])
    render_404 unless @hub_project && can?(current_user, :download_code, @hub_project)
  end

  def exchange
    response.headers['Cache-Control'] = 'no-store'
    operation = params[:operation]
    unless %w[list read send act].include?(operation) && request.content_length.to_i <= 32.kilobytes
      return render json: { status: 'invalid_request' }, status: :bad_request
    end

    fields = request.request_parameters.except('operation')
    data, status = ::RealAgent::ProgressBridge.new.hub(operation, current_user, fields)
    render json: data, status: status
  end

  private

  def require_real_hub!
    render_404 unless ::RealAgent::ProgressBridge.configured?
  end

  def bridge_unavailable
    render json: { status: 'hub_unavailable' }, status: :service_unavailable
  end
end
