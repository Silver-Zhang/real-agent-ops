# frozen_string_literal: true

require 'spec_helper'

RSpec.describe 'REAL Agent merge request panel', feature_category: :code_review_workflow do
  let_it_be(:project) { create(:project, :private, :repository) }
  let_it_be(:initiator) { create(:user) }
  let_it_be(:colleague) { create(:user) }
  let_it_be(:maintainer) { create(:user) }
  let_it_be(:merge_request) { create(:merge_request, source_project: project, target_project: project) }
  let_it_be(:trigger) do
    create(:discussion_note_on_merge_request, project: project, noteable: merge_request, author: initiator)
  end

  let(:bridge) { instance_double(RealAgent::ProgressBridge) }
  let(:path) { "#{project_merge_request_path(project, merge_request)}/real_agent" }
  let(:actor) { initiator }
  let(:task) { { 'note_id' => trigger.id, 'state' => 'running', 'events' => [] } }

  before_all do
    project.add_developer(initiator)
    project.add_developer(colleague)
    project.add_maintainer(maintainer)
  end

  before do
    login_as(actor)
    allow(RealAgent::ProgressBridge).to receive_messages(configured?: true, new: bridge)
    stub_progress([task])
  end

  def stub_progress(tasks, bot_username: 'real-agent')
    allow(bridge).to receive(:progress).with(project.id, merge_request.iid)
      .and_return({ 'tasks' => tasks, 'bot_username' => bot_username })
  end

  describe 'GET progress' do
    it 'projects only task data tied to notes readable in the current merge request' do
      other_merge_request = create(:merge_request,
        source_project: project, target_project: project, source_branch: 'one-commit')
      unrelated = create(:discussion_note_on_merge_request, project: project, noteable: other_merge_request)
      banned = create(:user, :banned)
      hidden = create(:discussion_note_on_merge_request,
        project: project, noteable: merge_request, author: banned)
      allowed_task = task.merge('reply_note_id' => hidden.id, 'failure' => 'rate_limit', 'workdir' => '/private',
        'events' => [{ 'stage' => 'agent_update', 'activity' => 'inspect_ci', 'message' => 'private', 'raw' => 'private' }])
      stub_progress([allowed_task, task.merge('note_id' => unrelated.id), task.merge('note_id' => hidden.id)])

      get path

      expect(response).to have_gitlab_http_status(:ok)
      expect(json_response.fetch('bot_username')).to eq('real-agent')
      expect(response.headers['Cache-Control']).to include('no-store')
      expect(json_response.fetch('tasks')).to contain_exactly(a_hash_including(
        'note_id' => trigger.id,
        'discussion_id' => trigger.discussion_id,
        'reply_note_id' => nil,
        'failure' => 'rate_limit',
        'events' => [{ 'stage' => 'agent_update', 'activity' => 'inspect_ci' }],
        'can_stop' => true
      ))
      expect(json_response.fetch('tasks').first).not_to have_key('workdir')
    end

    it 'exposes only recognized activities and the numeric test result' do
      event = { 'stage' => 'agent_update', 'at' => '2026-12-07T15:00:00Z' }
      stub_progress([task.merge('events' => [
        event.merge('message' => 'legacy-content'),
        event.merge('activity' => 'unrecognized-content'),
        event.merge('activity' => 'tests_result', 'passed' => 'untrusted-value', 'failed' => 0),
        event.merge('activity' => 'tests_result', 'passed' => 100_000, 'failed' => 0),
        event.merge('activity' => 'tests_result', 'passed' => 3, 'failed' => 1)
      ])])

      get path

      expect(json_response.fetch('tasks').first.fetch('events')).to eq([
        event.merge('activity' => 'tests_result', 'passed' => 3, 'failed' => 1)
      ])
    end

    it 'restores a stop request without offering another stop while the run drains' do
      event = { 'stage' => 'stop_requested', 'at' => '2026-12-07T15:00:00Z' }
      stub_progress([task.merge('events' => [event])])

      get path

      expect(json_response.fetch('tasks').first).to include('events' => [event], 'can_stop' => false)
    end

    it 'projects only the observed public route, usage and explicit text' do
      route = { 'stage' => 'execution_route', 'backend' => 'claude-code', 'model' => 'sonnet',
        'context' => 'resumed', 'selector' => 'jev', 'endpoint' => 'private gateway' }
      usage = { 'stage' => 'context_usage', 'input_tokens' => 1_000, 'context_window' => 200_000 }
      update = { 'stage' => 'agent_message', 'message' => 'Parallel tests started.', 'raw' => 'internal value' }
      stub_progress([task.merge('events' => [route, usage, update, { 'stage' => 'thinking', 'raw' => 'hidden' }])])

      get path

      expect(json_response.fetch('tasks').first.fetch('events')).to eq(
        [route.except('endpoint'), usage, update.except('raw')]
      )
    end

    it 'requests snapshots for one discussion and discards tasks from any other discussion' do
      unrelated = create(:discussion_note_on_merge_request, project: project, noteable: merge_request, author: initiator)
      expect(bridge).to receive(:progress).with(project.id, merge_request.iid, discussion_id: trigger.discussion_id)
        .and_return({ 'tasks' => [task, task.merge('note_id' => unrelated.id)], 'bot_username' => 'real-agent' })

      get path, params: { discussion_id: trigger.discussion_id }

      expect(response).to have_gitlab_http_status(:ok)
      expect(json_response.fetch('tasks').pluck('note_id')).to eq([trigger.id])
    end

    it 'continues past a hidden cursor without exposing the hidden note ID' do
      hidden = create(:discussion_note_on_merge_request, project: project, noteable: merge_request,
        author: create(:user, :banned), discussion_id: trigger.discussion_id)
      cursor = hidden.id + 1
      expect(bridge).to receive(:progress)
        .with(project.id, merge_request.iid, discussion_id: trigger.discussion_id, before_note_id: cursor)
        .and_return({
          'tasks' => [task.merge('note_id' => hidden.id)],
          'bot_username' => 'real-agent',
          'next_before_note_id' => hidden.id
        })
      expect(bridge).to receive(:progress)
        .with(project.id, merge_request.iid, discussion_id: trigger.discussion_id, before_note_id: hidden.id)
        .and_return({ 'tasks' => [task], 'bot_username' => 'real-agent' })

      get path, params: { discussion_id: trigger.discussion_id, before_note_id: cursor }

      expect(response).to have_gitlab_http_status(:ok)
      expect(json_response.fetch('tasks').pluck('note_id')).to eq([trigger.id])
      expect(json_response['next_before_note_id']).to be_nil
    end

    it 'rejects an unscoped or out-of-range cursor before calling Control' do
      expect(bridge).not_to receive(:progress)

      get path, params: { before_note_id: '42' }
      expect(response).to have_gitlab_http_status(:bad_request)

      get path, params: { discussion_id: trigger.discussion_id, before_note_id: 1 << 53 }
      expect(response).to have_gitlab_http_status(:bad_request)
    end

    context 'when the user is outside the private project' do
      let(:actor) { create(:user) }

      it 'does not contact Control' do
        expect(bridge).not_to receive(:progress)

        get path

        expect(response).to have_gitlab_http_status(:not_found)
      end
    end

    it 'is hidden when the bridge is not configured' do
      allow(RealAgent::ProgressBridge).to receive(:configured?).and_return(false)
      expect(bridge).not_to receive(:progress)

      get path

      expect(response).to have_gitlab_http_status(:not_found)
    end
  end

  describe 'POST stop' do
    context 'when another Developer starts the task' do
      let(:actor) { colleague }

      it 'does not forward the stop' do
        expect(bridge).not_to receive(:stop)

        post "#{path}/stop", params: { note_id: trigger.id }, as: :json

        expect(response).to have_gitlab_http_status(:forbidden)
      end
    end

    context 'when a Maintainer stops another user’s task' do
      let(:actor) { maintainer }

      it 'sends the scoped stop and current actor' do
        expect(bridge).to receive(:stop)
          .with(project.id, merge_request.iid, trigger.id, maintainer.id).and_return([:accepted, 'stopping'])

        post "#{path}/stop", params: { note_id: trigger.id, actor_id: initiator.id }, as: :json

        expect(response).to have_gitlab_http_status(:accepted)
        expect(json_response).to eq('status' => 'stopping')
      end
    end

    it 'rejects a missing CSRF token', :allow_forgery_protection do
      expect(bridge).not_to receive(:stop)

      expect do
        post "#{path}/stop", params: { note_id: trigger.id }, as: :json
      end.to raise_error(ActionController::InvalidAuthenticityToken)
    end
  end

  describe 'discussion history' do
    it 'lists discussions with no Agent task and returns native rendered messages in order' do
      expect(bridge).not_to receive(:progress)
      standalone_thread = create(:discussion_note_on_merge_request,
        project: project, noteable: merge_request, author: colleague)
      reply = create(:discussion_note_on_merge_request, project: project, noteable: merge_request,
        author: colleague, discussion_id: trigger.discussion_id,
        note: "Review results:\n\n| Mode | Result |\n| --- | --- |\n| MPI | Passed |")

      get "#{path}/discussions"

      expect(response).to have_gitlab_http_status(:ok)
      expect(json_response.fetch('discussions')).to include(
        a_hash_including(
          'id' => standalone_thread.discussion_id, 'note_count' => 1, 'root_note_id' => standalone_thread.id
        )
      )

      get "#{path}/thread", params: { note_id: reply.id }

      expect(response).to have_gitlab_http_status(:ok)
      expect(json_response.slice('id', 'root_note_id')).to eq(
        'id' => trigger.discussion_id, 'root_note_id' => trigger.id
      )
      notes = json_response.fetch('notes')
      expect(notes.pluck('id')).to eq([trigger.id, reply.id])
      expect(notes.last.fetch('html')).to include('<table', 'Passed')
    end

    it 'rejects lookup by an issue note or a discussion belonging to an issue' do
      unrelated = create(:note_on_issue, project: project, author: initiator)

      get "#{path}/thread", params: { note_id: unrelated.id }
      expect(response).to have_gitlab_http_status(:not_found)

      get "#{path}/thread", params: { discussion_id: unrelated.discussion_id }
      expect(response).to have_gitlab_http_status(:not_found)
    end

    it 'preserves the native diff anchor of an inline discussion' do
      original = create(:diff_note_on_merge_request, project: project, noteable: merge_request, author: colleague)
      context = original.to_discussion

      get "#{path}/thread", params: { note_id: original.id }

      expect(response).to have_gitlab_http_status(:ok)
      expect(json_response.fetch('discussion_url')).to eq(
        diffs_project_merge_request_path(project, merge_request,
          context.merge_request_version_params.merge(anchor: context.line_code))
      )
    end

    context 'when the user is outside the private project' do
      let(:actor) { create(:user) }

      it 'does not expose either the list or a known discussion ID' do
        get "#{path}/discussions"
        expect(response).to have_gitlab_http_status(:not_found)

        get "#{path}/thread", params: { discussion_id: trigger.discussion_id }
        expect(response).to have_gitlab_http_status(:not_found)

      end
    end
  end

  describe 'pause, resume and retry' do
    it 'projects pause capabilities and the pending pause state' do
      event = { 'stage' => 'pause_requested', 'at' => '2026-12-07T15:00:00Z' }
      stub_progress([task.merge('state' => 'paused', 'events' => [event], 'can_pause' => false, 'can_resume' => true)])

      get path

      expect(json_response.fetch('tasks').first).to include(
        'can_pause' => false, 'can_resume' => true, 'can_stop' => true, 'events' => [event]
      )
    end

    it 'forwards only the scoped task and the signed-in actor' do
      { pause: 'pausing', resume: 'queued' }.each do |action, outcome|
        expect(bridge).to receive(action).with(project.id, merge_request.iid, trigger.id, initiator.id)
          .and_return([:accepted, outcome])

        post "#{path}/#{action}", params: { note_id: trigger.id, actor_id: colleague.id }, as: :json

        expect(response).to have_gitlab_http_status(:accepted)
        expect(json_response).to eq('status' => outcome)
      end
    end

    it 'binds a manual retry to the failed attempt seen by the signed-in user' do
      expect(bridge).to receive(:retry).with(project.id, merge_request.iid, trigger.id, initiator.id,
        expected_attempt: 2).and_return([:accepted, 'queued'])

      post "#{path}/retry", params: { note_id: trigger.id, expected_attempt: 2, actor_id: colleague.id }, as: :json

      expect(response).to have_gitlab_http_status(:accepted)
    end

    it 'rejects a retry without the expected attempt' do
      expect(bridge).not_to receive(:retry)

      post "#{path}/retry", params: { note_id: trigger.id }, as: :json

      expect(response).to have_gitlab_http_status(:bad_request)
    end

    context 'when viewed by another Developer' do
      let(:actor) { colleague }

      it 'does not allow a colleague to control or retry the task' do
        stub_progress([task.merge('can_pause' => true, 'can_resume' => true, 'can_retry' => true)])

        get path
        expect(json_response.fetch('tasks').first).to include(
          'can_pause' => false, 'can_resume' => false, 'can_retry' => false
        )

        %i[pause resume retry].each do |action|
          expect(bridge).not_to receive(action)

          post "#{path}/#{action}", params: { note_id: trigger.id }, as: :json
          expect(response).to have_gitlab_http_status(:forbidden)
        end
      end
    end

    it 'exposes the safe retry capability and the allowlisted failure reason' do
      stub_progress([task.merge('state' => 'failed', 'attempts' => 2, 'can_retry' => true, 'failure' => 'baseline_unavailable',
        'error' => 'raw diagnostic', 'result_json' => 'raw result')])

      get path

      result = json_response.fetch('tasks').first
      expect(result).to include('state' => 'failed', 'can_retry' => true, 'failure' => 'baseline_unavailable', 'attempts' => 2)
      expect(result.keys).not_to include('error', 'result_json')
    end
  end
end
