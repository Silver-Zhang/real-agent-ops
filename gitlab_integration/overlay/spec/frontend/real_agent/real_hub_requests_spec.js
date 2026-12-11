import { TextEncoder } from 'util';
import { webcrypto } from 'crypto';
import { discussionAdmission, pendingRequest } from '~/real_agent/real_hub_requests';
import RealHubDiscussion from '~/real_agent/real_hub_discussion.vue';
import axios from '~/lib/utils/axios_utils';

describe('Real Hub pending receipts', () => {
  let previousEncoder;

  beforeEach(() => {
    previousEncoder = global.TextEncoder;
    global.TextEncoder = TextEncoder;
    jest.spyOn(window, 'crypto', 'get').mockReturnValue(webcrypto);
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  afterEach(() => {
    global.TextEncoder = previousEncoder;
    jest.restoreAllMocks();
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  it('keeps a newer unresolved receipt when another tab receives an older acknowledgement', async () => {
    const payload = { body: 'Repeat the check' };
    const first = await pendingRequest('conversation', payload);
    const delayed = await pendingRequest('conversation', payload);
    expect(delayed.id).toBe(first.id);
    await first.clear();
    const later = await pendingRequest('conversation', payload);
    expect(later.id).not.toBe(first.id);
    await delayed.clear();
    expect((await pendingRequest('conversation', payload)).id).toBe(later.id);
  });

  it('keeps each pending discussion note until that note is acknowledged', async () => {
    const origin = '/project/-/merge_requests/1#note_2';
    const first = await discussionAdmission(origin);
    const second = await discussionAdmission(origin);
    const later = { id: 4, sent: 1000 };
    first.save({ id: 3, sent: 500 });
    second.save(later);
    first.clear(3);
    expect((await discussionAdmission(origin)).read()).toEqual([later]);
  });

  it('reuses an unanswered request in one tab after another tab got the shared receipt', async () => {
    const createStorage = () => {
      const entries = new Map();
      return {
        getItem: (key) => entries.get(key),
        setItem: (key, value) => entries.set(key, value),
        removeItem: (key) => entries.delete(key),
      };
    };
    const firstTab = createStorage();
    const otherTab = createStorage();
    const active = jest.spyOn(window, 'sessionStorage', 'get').mockReturnValue(firstTab);
    const payload = { body: 'Compile this file' };
    const first = await pendingRequest('conversation', payload);
    active.mockReturnValue(otherTab);
    expect((await pendingRequest('conversation', payload)).id).toBe(first.id);
    active.mockReturnValue(firstTab);
    await first.clear();
    active.mockReturnValue(otherTab);
    expect((await pendingRequest('conversation', payload)).id).toBe(first.id);
  });

  it('continues to request an older admitted note while its task is active', async () => {
    const origin = '/project/-/merge_requests/1#note_2';
    const admission = await discussionAdmission(origin);
    const old = { id: 3, sent: Date.now() };
    admission.save(old);
    const view = { ...RealHubDiscussion.data(), origin, admission, pendingNotes: [old], closed: true };
    const post = jest.spyOn(axios, 'post').mockResolvedValue({
      data: { thread: {}, tasks: [{ note_id: 3, state: 'running' }], can_reply: true },
    });
    await RealHubDiscussion.methods.refresh.call(view);
    await RealHubDiscussion.methods.refresh.call(view);
    expect(post).toHaveBeenLastCalledWith(undefined, { operation: 'thread', origin, tracked: [3] });
    expect(view.tasks[3]).toBe('running');
    expect(view.waitingForAdmission).toBe(false);
    expect(admission.read()).toEqual([old]);
    post.mockResolvedValue({ data: { thread: {}, tasks: [{ note_id: 3, state: 'replied' }], can_reply: true } });
    await RealHubDiscussion.methods.refresh.call(view);
    post.mockResolvedValue({ data: { thread: {}, tasks: [], can_reply: true } });
    await RealHubDiscussion.methods.refresh.call(view);
    expect(view.tasks[3]).toBe('replied');
    const reopened = { ...RealHubDiscussion.data(), origin, closed: true };
    await RealHubDiscussion.mounted.call(reopened);
    expect(reopened.tasks[3]).toBe('replied');
    expect(reopened.pendingNotes).toEqual([]);
  });
});
