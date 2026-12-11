# frozen_string_literal: true

require 'spec_helper'

RSpec.describe 'REAL Agent issue panel', feature_category: :team_planning do
  let_it_be(:project) { create(:project, :private) }
  let_it_be(:guest) { create(:user) }
  let_it_be(:developer) { create(:user) }
  let_it_be(:issue) { create(:issue, project: project, author: developer) }
  let_it_be(:note) { create(:note, project: project, noteable: issue, author: developer) }
  let_it_be(:internal_note) { create(:note, :internal, project: project, noteable: issue, author: developer) }
  let(:path) { "#{project_issue_path(project, issue)}/real_agent" }
  let(:bridge) { instance_double(RealAgent::ProgressBridge) }

  before_all do
    project.add_guest(guest)
    project.add_developer(developer)
  end

  before do
    login_as(guest)
    allow(RealAgent::ProgressBridge).to receive(:configured?).and_return(true)
  end

  it 'checks Issue access before fetching progress, including on direct requests' do
    private_issue = create(:issue, :confidential, project: project, author: developer)
    expect(RealAgent::ProgressBridge).not_to receive(:new)

    get "#{project_issue_path(project, private_issue)}/real_agent"
    expect(response).to have_gitlab_http_status(:not_found)
  end

  it 'rejects every control when the triggering author only has Guest access' do
    own_note = create(:note, project: project, noteable: issue, author: guest)
    expect(RealAgent::ProgressBridge).not_to receive(:new)
    %w[pause resume stop retry].each do |action|
      post "#{path}/#{action}", params: { note_id: own_note.id, expected_attempt: 1 }, as: :json
      expect(response).to have_gitlab_http_status(:forbidden)
    end
  end

  it 'shows native comments to the guest and filters the corresponding task controls and internal notes' do
    expect(RealAgent::ProgressBridge).to receive(:new).with(noteable_type: 'Issue').and_return(bridge)
    tasks = [note, internal_note].map { |n| { 'note_id' => n.id, 'state' => 'running', 'events' => [{ 'stage' => 'running_agent' }, { 'stage' => 'agent_message', 'message' => 'hidden' },
      { 'stage' => 'agent_update', 'activity' => 'build_failed' }] } }
    allow(bridge).to receive(:progress).with(project.id, issue.iid)
      .and_return({ 'tasks' => tasks, 'bot_username' => 'real-agent' })

    get path
    expect(json_response['tasks']).to contain_exactly(include('note_id' => note.id, 'can_stop' => false,
      'events' => [{ 'stage' => 'running_agent' }]))

    get "#{path}/thread", params: { note_id: internal_note.id }
    expect(response).to have_gitlab_http_status(:not_found)
    post "#{path}/stop", params: { note_id: note.id }, as: :json
    expect(response).to have_gitlab_http_status(:forbidden)
  end
end
