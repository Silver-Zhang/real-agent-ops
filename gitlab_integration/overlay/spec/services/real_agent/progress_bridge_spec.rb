# frozen_string_literal: true

require 'spec_helper'

RSpec.describe RealAgent::ProgressBridge, feature_category: :code_review_workflow do
  let(:url) { 'https://agent-progress.example.test' }
  let(:key) { 'a' * 64 }
  let(:progress) { { 'project_id' => 14, 'iid' => 9, 'bot_username' => 'real-agent', 'tasks' => [] } }

  before do
    stub_env('REAL_AGENT_PROGRESS_URL', url)
    stub_env('REAL_AGENT_PROGRESS_KEY_FILE', '/test/progress-key')
    allow(File).to receive(:read).and_call_original
    allow(File).to receive(:read).with('/test/progress-key', 130).and_return("#{key}\n")
  end

  it 'calls only the fixed scoped path with the server credential' do
    request = stub_request(:get, "#{url}/progress/mr?project_id=14&iid=9")
      .with(headers: { 'Authorization' => "Bearer #{key}" })
      .to_return(status: 200, body: Gitlab::Json.dump(progress))

    expect(described_class.new.progress(14, 9)).to eq(progress)
    expect(request).to have_been_requested
  end

  it 'rejects a response for a different merge request' do
    stub_request(:get, "#{url}/progress/mr?project_id=14&iid=9")
      .to_return(status: 200, body: Gitlab::Json.dump(progress.merge('iid' => 10)))

    expect { described_class.new.progress(14, 9) }.to raise_error(described_class::Unavailable)
  end

  it 'forwards the scoped cursor and accepts a strictly earlier cursor matching the last returned task' do
    discussion_id = 'a' * 40
    page = progress.merge('tasks' => [{ 'note_id' => 38, 'events' => [] }], 'next_before_note_id' => 38)
    request = stub_request(:get, "#{url}/progress/mr")
      .with(query: { project_id: '14', iid: '9', discussion_id: discussion_id, before_note_id: '57' })
      .to_return(status: 200, body: Gitlab::Json.dump(page))

    expect(described_class.new.progress(14, 9, discussion_id: discussion_id, before_note_id: 57)).to eq(page)
    expect(request).to have_been_requested
  end

  it 'rejects a cursor that cannot move to older tasks' do
    discussion_id = 'a' * 40
    page = progress.merge('tasks' => [{ 'note_id' => 57, 'events' => [] }], 'next_before_note_id' => 57)
    stub_request(:get, "#{url}/progress/mr")
      .with(query: { project_id: '14', iid: '9', discussion_id: discussion_id, before_note_id: '57' })
      .to_return(status: 200, body: Gitlab::Json.dump(page))

    expect do
      described_class.new.progress(14, 9, discussion_id: discussion_id, before_note_id: 57)
    end.to raise_error(described_class::Unavailable)
  end

  it 'rejects an unsafe bot username' do
    stub_request(:get, "#{url}/progress/mr?project_id=14&iid=9")
      .to_return(status: 200, body: Gitlab::Json.dump(progress.merge('bot_username' => "fake\n/close")))

    expect { described_class.new.progress(14, 9) }.to raise_error(described_class::Unavailable)
  end

  it 'does not follow a redirect' do
    stub_request(:get, "#{url}/progress/mr?project_id=14&iid=9")
      .to_return(status: 302, headers: { 'Location' => 'https://different-host.example.test' })

    expect { described_class.new.progress(14, 9) }.to raise_error(described_class::Unavailable)
  end

  it 'forwards the authorized retry and preserves a conflict from Control' do
    request = stub_request(:post, "#{url}/progress/mr/retry")
      .with(body: { 'project_id' => 14, 'iid' => 9, 'note_id' => 33, 'actor_id' => 2, 'expected_attempt' => 1 })
      .to_return(status: 409)

    expect(described_class.new.retry(14, 9, 33, 2, expected_attempt: 1)).to eq([:conflict, 'cannot_retry'])
    expect(request).to have_been_requested
  end

  context 'with a non-loopback HTTP endpoint' do
    let(:url) { 'http://agent-progress.example.test' }

    it 'rejects plaintext before reading the credential' do
      expect(File).not_to receive(:read).with('/test/progress-key', 130)

      expect { described_class.new }.to raise_error(described_class::Unavailable)
    end
  end
end
