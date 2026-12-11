import { TextEncoder } from 'util';
import { webcrypto } from 'crypto';
import { discussionAdmission, pendingRequest } from '~/real_agent/real_hub_requests';

describe('Real Hub pending receipts', () => {
  let previousEncoder;

  beforeEach(() => {
    previousEncoder = global.TextEncoder;
    global.TextEncoder = TextEncoder;
    jest.spyOn(window, 'crypto', 'get').mockReturnValue(webcrypto);
    window.localStorage.clear();
  });

  afterEach(() => {
    global.TextEncoder = previousEncoder;
    jest.restoreAllMocks();
    window.localStorage.clear();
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
});
