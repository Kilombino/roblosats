import { ApiChatTracker, nextOffset } from '../apiChat';

const msg = (index: number) => ({ index, message: `m${index}`, nick: 'x', time: '' });

describe('API chat: each message decrypted once (0.9.20)', () => {
  it('a poll answer gives each new index once, in order', () => {
    const t = new ApiChatTracker();
    expect(t.pending([msg(3), msg(1), msg(2), msg(1)]).map((m) => m.index)).toEqual([1, 2, 3]);
    expect(t.pending(undefined)).toEqual([]);
    expect(t.pending(null)).toEqual([]);
  });

  it('messages being decrypted or done are not decrypted again on the next poll', () => {
    const t = new ApiChatTracker();
    const first = t.pending([msg(1), msg(2)]);
    first.forEach((m) => t.start(m.index));
    // the 5 s poll comes back before the decryption ends
    expect(t.pending([msg(1), msg(2), msg(3)]).map((m) => m.index)).toEqual([3]);
    t.finish(1);
    t.finish(2);
    expect(t.pending([msg(1), msg(2)])).toEqual([]);
    expect(t.isDone(1)).toBe(true);
  });

  it('a message that cannot be decrypted is not retried for ever', () => {
    const t = new ApiChatTracker();
    t.start(4);
    t.finish(4); // decryption failed: shown as such
    expect(t.pending([msg(4)])).toEqual([]);
  });

  it('a message skipped for missing keys can be tried again', () => {
    const t = new ApiChatTracker();
    t.start(5);
    t.release(5);
    expect(t.pending([msg(5)]).map((m) => m.index)).toEqual([5]);
  });

  it('messages already in the list count as done', () => {
    const t = new ApiChatTracker();
    t.markDone(7);
    expect(t.pending([msg(7), msg(8)]).map((m) => m.index)).toEqual([8]);
  });

  it('the poll offset never goes back', () => {
    expect(nextOffset(0, 3)).toBe(3);
    expect(nextOffset(5, 3)).toBe(5);
    expect(nextOffset(5, 5)).toBe(5);
  });
});
