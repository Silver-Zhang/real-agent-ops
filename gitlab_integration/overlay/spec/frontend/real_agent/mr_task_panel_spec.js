import { nextTick } from 'vue';
import axios from '~/lib/utils/axios_utils';
import { confirmAction } from '~/lib/utils/confirm_via_gl_modal/confirm_action';
import MrTaskPanel from '~/real_agent/mr_task_panel.vue';
import ThreadEntryButton from '~/real_agent/thread_entry_button.vue';
import { resetHTMLFixture, setHTMLFixture } from 'helpers/fixtures';
import { mountExtended } from 'helpers/vue_test_utils_helper';
import waitForPromises from 'helpers/wait_for_promises';

jest.mock('~/lib/utils/confirm_via_gl_modal/confirm_action');

const mrUrl = '/group/project/-/merge_requests/7';
const progressUrl = `${mrUrl}/real_agent`;
const urls = {
  progressUrl,
  ...Object.fromEntries(
    ['discussions', 'thread', 'pause', 'resume', 'stop', 'retry'].map((action) => [
      `${action}Url`,
      `${progressUrl}/${action}`,
    ]),
  ),
};
const first = { name: 'Alice', username: 'alice', avatar_url: '' };
const second = { name: 'Bob', username: 'bob', avatar_url: '' };
const agent = { name: 'REAL Agent', username: 'real-agent', avatar_url: '' };
const discussions = [
  {
    id: 'discussion',
    root_note_id: 19,
    title: 'Tests',
    author: first,
    note_count: 3,
  },
  {
    id: 'other',
    root_note_id: 99,
    title: 'Build flag',
    author: second,
    note_count: 1,
    location: { path: 'CMakeLists.txt', line: 5 },
  },
];
const notes = [
  { id: 19, html: '<p>Check the tests.</p>', author: first },
  { id: 20, html: '<p>The Serial baseline is ready.</p>', author: second },
  { id: 22, html: '<p>All done.</p>', author: agent },
];
const changesNote = { id: 99, html: '<p>Wrong file.</p>', author: second };
const task = {
  note_id: 19,
  discussion_id: 'discussion',
  state: 'running',
  reply_note_id: null,
  can_stop: true,
  can_pause: true,
  events: [
    { stage: 'checking_mr', at: '2026-12-07T00:00:00Z' },
    { stage: 'agent_update', activity: 'inspect_diff', raw: 'private token' },
  ],
};
const find = (id) => document.querySelector(`[data-testid="${id}"]`);
const history = () => find('real-agent-thread-history');
const origin = (noteId) =>
  document.dispatchEvent(new CustomEvent('real-agent-open-thread', { detail: noteId }));

describe('REAL Agent discussion entry', () => {
  afterEach(() => resetHTMLFixture());

  it.each([19, 'gid://gitlab/DiffNote/19'])(
    'opens the same thread from note ID %s',
    async (noteId) => {
      setHTMLFixture('<div class="real-agent-rail"></div>');
      const wrapper = mountExtended(ThreadEntryButton, { propsData: { noteId } });
      const listener = jest.fn();
      document.addEventListener('real-agent-open-thread', listener, { once: true });
      await wrapper.findByTestId('real-agent-origin-thread').trigger('click');
      expect(listener).toHaveBeenCalledWith(expect.objectContaining({ detail: 19 }));
      wrapper.destroy();
    },
  );

  it('stays unavailable on pages without the discussion panel', () => {
    const wrapper = mountExtended(ThreadEntryButton, { propsData: { noteId: 19 } });
    expect(wrapper.findByTestId('real-agent-origin-thread').exists()).toBe(false);
    wrapper.destroy();
  });
});

describe('REAL Agent MR discussions', () => {
  let wrapper;
  let progress;
  let threadNotes;

  const makePanel = (currentUsername = '') => {
    wrapper = mountExtended(MrTaskPanel, {
      attachTo: '#mount',
      propsData: { mrUrl, urls, currentUsername },
      stubs: { ThreadNoteBody: false },
    });
    return waitForPromises();
  };
  const openPanel = async () => {
    find('real-agent-toggle').click();
    await waitForPromises();
  };
  const openFirstThread = async () => {
    await openPanel();
    find('real-agent-thread-open').click();
    await waitForPromises();
  };
  beforeEach(() => {
    setHTMLFixture(
      '<div class="js-page-layout"><div id="mount"></div></div><div id="contextual-panel-portal"></div>',
    );
    jest.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    progress = { tasks: [task], bot_username: 'real-agent' };
    threadNotes = notes.slice(0, 2);
    jest.spyOn(axios, 'get').mockImplementation((url, config) => {
      if (url.endsWith('/discussions')) return Promise.resolve({ data: { discussions } });
      if (url.endsWith('/thread')) {
        const other = config.params.discussion_id === 'other' || config.params.note_id === 99;
        const { id, root_note_id } = discussions[other ? 1 : 0];
        return Promise.resolve({
          data: {
            id,
            root_note_id,
            notes: other ? [changesNote] : threadNotes,
          },
        });
      }
      return Promise.resolve({ data: progress });
    });
    jest.spyOn(axios, 'post').mockResolvedValue({ data: { note_id: 28 } });
  });

  afterEach(() => {
    wrapper?.destroy();
    resetHTMLFixture();
    jest.restoreAllMocks();
  });

  it.each([
    ['alice', ['19']],
    ['bob', ['20']],
    ['real-agent', []],
  ])('aligns only the current participant %s on the right', async (currentUsername, ownNoteIds) => {
    threadNotes = notes;
    await makePanel(currentUsername);
    await openFirstThread();

    const own = history().querySelectorAll('[data-own-message]');
    expect(Array.from(own, (row) => row.dataset.noteId)).toEqual(ownNoteIds);
  });

  it('gives short chat messages bubbles and keeps rich messages at reading width', async () => {
    threadNotes = [
      ...notes,
      { id: 23, html: `<p>${'并'.repeat(121)}</p>`, author: second },
      { id: 24, html: '<p>First.</p><p>Second.</p>', author: second },
      { id: 25, html: '<table><tbody><tr><td>MPI</td></tr></tbody></table>', author: second },
      { id: 26, html: '<p>Log image <img src="/uploads/log.png"></p>', author: second },
    ];
    progress = {
      ...progress,
      tasks: [
        {
          ...task,
          events: [
            { stage: 'agent_message', at: '2026-12-07T00:01:00Z', message: 'Checking MPI.' },
            {
              stage: 'agent_message',
              at: '2026-12-07T00:02:00Z',
              message: 'One line\nAnother line',
            },
          ],
        },
      ],
    };
    const note = (id) => history().querySelector(`[data-note-id="${id}"]`);
    const hasBubble = (element) => Boolean(element.querySelector('.real-agent-message-bubble'));

    await makePanel();
    await openFirstThread();

    expect(hasBubble(note(19))).toBe(true);
    expect(note(19).dataset.agentMessage).toBeUndefined();
    expect(hasBubble(note(22))).toBe(true);
    expect(note(22).dataset.agentMessage).toBe('');
    expect([23, 24, 25, 26].filter((id) => hasBubble(note(id)))).toEqual([]);
    const updates = history().querySelectorAll('[data-testid="real-agent-intermediate-message"]');
    expect(updates[0].classList.contains('real-agent-message-bubble')).toBe(true);
    expect(updates[1].classList.contains('real-agent-message-bubble')).toBe(false);
    expect(history().querySelector('textarea, [contenteditable]')).toBeNull();
  });

  it('opens a native thread list before displaying one complete discussion', async () => {
    await makePanel();
    expect(find('real-agent-toggle').closest('.real-agent-rail')).not.toBeNull();
    await openPanel();
    expect(find('real-agent-thread-list').textContent).toContain('Build flag');
    expect(history()).toBeNull();
    find('real-agent-thread-open').click();
    await waitForPromises();
    expect(history().textContent).toContain('Check the tests.');
    expect(history().textContent).toContain('The Serial baseline is ready.');
    expect(history().textContent).toContain('Inspecting the merge request diff');
    expect(history().textContent).not.toContain('private token');
    expect(history().textContent).not.toContain('Build flag');
  });

  it('shows the running task in the list even after another reply queues', async () => {
    progress = { tasks: [task, { ...task, note_id: 40, state: 'queued' }] };
    await makePanel();
    await openPanel();
    expect(find('real-agent-thread-open').textContent).toContain('Running');
    expect(find('real-agent-thread-open').textContent).not.toContain('Queued');
  });

  it('keeps imported comments visible when the original account is missing', async () => {
    threadNotes = [...threadNotes, { id: 23, html: '<p>Imported comment.</p>', author: null }];
    await makePanel();
    await openFirstThread();
    expect(history().textContent).toContain('Unknown author');
    expect(history().textContent).toContain('Imported comment.');
  });

  it('shows observed execution settings and intermediate messages before the final note', async () => {
    progress = {
      tasks: [
        {
          ...task,
          events: [
            ...task.events,
            {
              stage: 'execution_route',
              backend: 'claude-code',
              model: 'claude-opus-5-5',
              provider: 'anthropic',
              vendor: 'real',
              effort: 'xhigh',
              selector: 'jev-latest',
              selector_protocol: 'jev',
              context: 'resumed',
            },
            {
              stage: 'context_usage',
              input_tokens: 1024,
              reported_model: 'claude-opus-5-5-20261201',
              context_window: 200000,
            },
            { stage: 'agent_message', message: '<b>Parallel checks are running</b>' },
          ],
        },
      ],
    };
    await makePanel();
    await openFirstThread();
    const settings = find('real-agent-execution-settings');
    expect(settings.open).toBe(false);
    expect(settings.textContent).toContain('Claude Code · real · claude-opus-5-5 · xhigh');
    expect(settings.textContent).toMatch(/Selected by Jev(?: \(jev-latest\))? · Resumed session/);
    expect(settings.textContent).toContain('1,024 of 200,000 tokens');
    expect(settings.textContent).toContain('Model reported by CLI: claude-opus-5-5-20261201');
    const update = find('real-agent-intermediate-message');
    expect(update.textContent).toContain('<b>Parallel checks are running</b>');
    expect(update.querySelector('b')).toBeNull();
  });

  it('reveals only new Agent messages, without replaying history or overriding reduced motion', async () => {
    const original = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'animate');
    const animate = jest.fn();
    Object.defineProperty(HTMLElement.prototype, 'animate', { value: animate, configurable: true });
    const firstUpdate = {
      stage: 'agent_message',
      at: '2026-12-07T00:01:00Z',
      message: 'Checking.',
    };
    const liveTask = { ...task, events: [...task.events, firstUpdate] };
    progress.tasks = [liveTask];
    try {
      await makePanel();
      await openFirstThread();
      const oldMessage = find('real-agent-intermediate-message');
      expect(oldMessage.textContent).toBe('Checking.');
      expect(animate).not.toHaveBeenCalled();

      threadNotes = [...notes, { id: 23, html: '<p>Human reply.</p>', author: second }];
      progress.tasks = [
        {
          ...liveTask,
          events: [
            firstUpdate,
            { stage: 'agent_message', at: '2026-12-07T00:02:00Z', message: 'Found it.' },
          ],
        },
      ];
      await wrapper.vm.refresh();
      await nextTick();
      expect(find('real-agent-intermediate-message')).toBe(oldMessage);
      expect(
        animate.mock.contexts.map(
          (element) => element.dataset.noteId || element.textContent.trim(),
        ),
      ).toEqual(['22', expect.stringContaining('Found it.')]);
      await wrapper.vm.refresh();
      expect(animate).toHaveBeenCalledTimes(2);

      jest.spyOn(window, 'matchMedia').mockReturnValue({ matches: true });
      threadNotes.push({ id: 24, html: '<p>Another Agent reply.</p>', author: agent });
      await wrapper.vm.refresh();
      expect(history().textContent).toContain('Another Agent reply.');
      expect(animate).toHaveBeenCalledTimes(2);
    } finally {
      if (original) Object.defineProperty(HTMLElement.prototype, 'animate', original);
      else delete HTMLElement.prototype.animate;
    }
  });

  it('keeps a pending pause visible after a newer intermediate message', async () => {
    progress = {
      tasks: [
        {
          ...task,
          events: [
            ...task.events,
            { stage: 'pause_requested' },
            { stage: 'agent_update', activity: 'tests_result', passed: 4, failed: 0 },
            { stage: 'agent_message', message: 'The current check is finishing.' },
          ],
        },
      ],
    };
    await makePanel();
    await openFirstThread();
    expect(find('real-agent-task-status').textContent).toContain('Pausing');
    expect(
      history().querySelector('[data-marker="waiting"]').nextElementSibling.textContent,
    ).toContain('Waiting for a safe checkpoint');
    expect(find('real-agent-intermediate-message').textContent).toContain(
      'The current check is finishing',
    );
  });

  it('shows a failed test result separately from the current running stage', async () => {
    progress = {
      tasks: [
        {
          ...task,
          events: [
            ...task.events,
            { stage: 'agent_update', activity: 'tests_result', passed: 4, failed: 1 },
            { stage: 'running_compute' },
          ],
        },
      ],
    };
    await makePanel();
    await openFirstThread();
    const markers = [...history().querySelectorAll('[data-marker]')].map(
      (marker) => marker.dataset.marker,
    );
    expect(markers).toEqual(['recorded', 'recorded', 'failed', 'running']);
    expect(history().textContent).toContain('4 passed, 1 failed');
  });

  it('attaches a completed turn to the confirmed reply without leaving a second Agent row', async () => {
    progress = { tasks: [{ ...task, state: 'replied', reply_note_id: 22 }] };
    threadNotes = notes;
    await makePanel();
    await openFirstThread();
    const articles = [...history().querySelectorAll('article')];
    expect(articles.map((article) => article.dataset.noteId)).toEqual(['19', '20', '22']);
    expect(articles[2].textContent).toContain('Execution progress');
    expect(find('real-agent-process-toggle').getAttribute('aria-expanded')).toBe('false');
    find('real-agent-process-toggle').click();
    await nextTick();
    expect(find('real-agent-process-toggle').getAttribute('aria-expanded')).toBe('true');
  });

  it('keeps every native reply and each public update in conversation order', async () => {
    const at = (minute) => `2026-12-07T00:${minute}:00Z`;
    threadNotes = [
      ...notes,
      { id: 23, html: '<p>Thanks, I can reproduce this.</p>', author: second },
      { id: 24, html: '<p>Please rerun MPI.</p>', author: first },
      { id: 26, html: '<p>MPI passed.</p>', author: agent },
    ].map((note, index) => ({
      ...note,
      created_at: at(['00', '02', '04', '05', '06', '08'][index]),
    }));
    progress = {
      tasks: [
        {
          ...task,
          state: 'replied',
          reply_note_id: 22,
          events: [
            { stage: 'agent_message', at: at('01'), message: 'Serial is running.' },
            { stage: 'agent_message', at: at('03'), message: 'Serial passed.' },
            { stage: 'agent_update', at: at('03'), activity: 'inspect_diff' },
            { stage: 'agent_message', at: at('03'), message: 'Diff checked.' },
          ],
        },
        {
          ...task,
          note_id: 24,
          state: 'replied',
          reply_note_id: 26,
          events: [{ stage: 'agent_message', at: at('07'), message: 'MPI is running.' }],
        },
      ],
    };
    await makePanel();
    await openFirstThread();

    expect(
      [...history().querySelectorAll('article')].map(
        (row) => row.dataset.noteId || row.querySelector('p').textContent.trim(),
      ),
    ).toEqual([
      '19',
      'Serial is running.',
      '20',
      'Serial passed.',
      'Diff checked.',
      '22',
      '23',
      '24',
      'MPI is running.',
      '26',
    ]);
    expect(history().querySelector('[data-note-id="23"]').textContent).toContain('Thanks');
    expect(history().querySelector('[data-task-id="19"]').dataset.noteId).toBe('22');
    expect(history().querySelector('[data-task-id="24"]').dataset.noteId).toBe('26');
  });

  it('shows the older turn when its progress is on a second scoped page', async () => {
    const baseGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) => {
      if (url === progressUrl && config.params.discussion_id === 'discussion') {
        const older = config.params.before_note_id === 35;
        return Promise.resolve({
          data: {
            ...progress,
            tasks: older ? [task] : [{ ...task, note_id: 35 }],
            next_before_note_id: older ? null : 35,
          },
        });
      }
      return baseGet(url, config);
    });
    await makePanel();
    await openFirstThread();
    expect(axios.get).toHaveBeenCalledWith(progressUrl, {
      timeout: expect.any(Number),
      params: { discussion_id: 'discussion', before_note_id: 35 },
    });
    expect(history().textContent).toContain('Inspecting the merge request diff');
  });

  it('keeps authorized notes if the scoped progress origin is unavailable', async () => {
    const baseGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) => {
      if (url === progressUrl && config.params.discussion_id) {
        return Promise.reject(
          Object.assign(new Error('no task access'), { response: { status: 404 } }),
        );
      }
      return baseGet(url, config);
    });
    await makePanel();
    await openFirstThread();
    expect(history().textContent).toContain('The Serial baseline is ready.');
    expect(find('real-agent-panel').textContent).toContain(
      'Execution progress is temporarily unavailable.',
    );
  });

  it('retains the last known progress but disables controls during a bridge outage', async () => {
    await makePanel();
    await openFirstThread();
    const baseGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) => {
      if (url === progressUrl) {
        return Promise.reject(
          Object.assign(new Error('bridge down'), { response: { status: 503 } }),
        );
      }
      return baseGet(url, config);
    });
    await wrapper.vm.refresh();
    await nextTick();
    expect(history().textContent).toContain('Inspecting the merge request diff');
    const pauseButton = find('real-agent-pause');
    expect(pauseButton.disabled || pauseButton.getAttribute('aria-disabled') === 'true').toBe(true);
  });

  it('resolves a native origin note and returns focus when closed', async () => {
    await makePanel();
    const toggle = find('real-agent-toggle');
    toggle.focus();
    origin('99');
    await waitForPromises();
    expect(history().textContent).toContain('Wrong file.');
    expect(axios.get).toHaveBeenCalledWith(
      `${progressUrl}/thread`,
      expect.objectContaining({ params: { note_id: 99 } }),
    );
    history().dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await nextTick();
    expect(find('real-agent-panel')).toBeNull();
    expect(document.activeElement).toBe(toggle);
  });

  it('reads the full thread without exposing a second GitLab composer', async () => {
    await makePanel();
    await openFirstThread();
    expect(history().textContent).toContain('The Serial baseline is ready.');
    expect(find('real-agent-panel').querySelector('textarea, input[type=file]')).toBeNull();
    find('real-agent-jump-to-task').click();
    expect(document.activeElement).toBe(find('real-agent-process-toggle'));
  });

  it('shows the failure record and retries only the eligible original task', async () => {
    const failed = {
      ...task,
      state: 'failed',
      failure: 'baseline_unavailable',
      attempts: 1,
      can_stop: false,
      can_pause: false,
      can_retry: true,
    };
    progress = { tasks: [failed] };
    confirmAction.mockResolvedValue(true);
    await makePanel();
    await openFirstThread();
    expect(find('real-agent-failure').textContent).toContain('baseline could not be verified');
    expect(history().textContent).toContain('Attempts: 1');
    expect(find('real-agent-retry').classList.contains('btn-danger-secondary')).toBe(true);
    expect(find('real-agent-retry').querySelector('svg')).toBeNull();
    find('real-agent-retry').click();
    await waitForPromises();
    expect(axios.post).toHaveBeenCalledWith(
      `${progressUrl}/retry`,
      { note_id: 19, expected_attempt: 1 },
      expect.any(Object),
    );
    progress = { tasks: [{ ...failed, state: 'needs_review', can_retry: false }] };
    await wrapper.vm.refresh();
    await nextTick();
    expect(find('real-agent-retry')).toBeNull();
  });

  it('targets the correct turn when pausing, resuming or stopping', async () => {
    confirmAction.mockResolvedValue(true);
    await makePanel();
    await openFirstThread();
    expect(find('real-agent-stop').classList.contains('btn-danger-tertiary')).toBe(true);
    expect(find('real-agent-pause').classList.contains('btn-danger-tertiary')).toBe(false);
    progress = {
      tasks: [{ ...task, state: 'paused', can_pause: false, can_resume: true }],
    };
    find('real-agent-pause').click();
    await waitForPromises();
    find('real-agent-resume').click();
    await waitForPromises();
    find('real-agent-stop').click();
    await waitForPromises();
    expect(axios.post.mock.calls.map(([url, request]) => [url, request])).toEqual(
      ['pause', 'resume', 'stop'].map((action) => [`${progressUrl}/${action}`, { note_id: 19 }]),
    );
  });

  it('keeps controls disabled after an action until a fresh progress response arrives', async () => {
    await makePanel();
    await openFirstThread();
    const get = axios.get.getMockImplementation();
    let finishStartedPoll;
    let finishFreshPoll;
    const startedPoll = new Promise((resolve) => {
      finishStartedPoll = resolve;
    });
    const freshPoll = new Promise((resolve) => {
      finishFreshPoll = resolve;
    });
    let polls = 0;
    axios.get.mockImplementation((url, config) => {
      if (url !== progressUrl) return get(url, config);
      polls += 1;
      return polls === 1 ? startedPoll : freshPoll;
    });

    wrapper.vm.refresh();
    await waitForPromises();
    find('real-agent-pause').focus();
    find('real-agent-pause').click();
    await waitForPromises();
    finishStartedPoll({ data: progress });
    await waitForPromises();

    expect(polls).toBe(2);
    const pause = find('real-agent-pause');
    expect(pause.disabled || pause.getAttribute('aria-disabled') === 'true').toBe(true);
    pause.click();
    expect(axios.post).toHaveBeenCalledTimes(1);

    finishFreshPoll({
      data: { tasks: [{ ...task, state: 'paused', can_pause: false, can_resume: true }] },
    });
    await waitForPromises();
    expect(find('real-agent-pause')).toBeNull();
    expect(find('real-agent-resume').disabled).toBe(false);
    expect(document.activeElement).toBe(find('real-agent-process-toggle'));
  });

  it('leaves controls available when the Stop confirmation is cancelled', async () => {
    await makePanel();
    await openFirstThread();
    confirmAction.mockResolvedValue(false);
    axios.get.mockClear();

    find('real-agent-stop').click();
    await waitForPromises();

    expect(confirmAction).toHaveBeenCalled();
    expect(axios.post).not.toHaveBeenCalled();
    expect(axios.get).not.toHaveBeenCalled();
    expect(wrapper.vm.controlsDisabled).toBe(false);
  });
});
