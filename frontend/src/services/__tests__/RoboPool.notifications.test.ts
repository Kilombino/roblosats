import type { Settings } from '../../models';
import RoboPool, { NOTIFICATION_KEPT_OVERLAP_SECONDS, RECONNECT_MIN_MS } from '../RoboPool';
import { websocketClient, WebsocketState, type WebsocketConnection } from '../Websocket';

jest.mock('../System', () => ({ systemClient: { setItem: jest.fn() } }));

// 0.9.20: one notification REQ per relay for every robot of the garage (strfry's
// maxSubsPerConnection was 3 on the Kilobot relay and the 4th REQ got no live events).

const A = 'a'.repeat(64);
const B = 'b'.repeat(64);
const C = 'c'.repeat(64);
const NOW = 1_800_000_000;
const BACKFILL = 48 * 60 * 60;

interface Filter {
  kinds?: number[];
  '#p'?: string[];
  since?: number;
}

function relay() {
  let onMessage: (message: object) => void = () => {};
  let onClose: () => void = () => {};
  const connection: WebsocketConnection = {
    send: jest.fn(),
    close: jest.fn(),
    getReadyState: () => WebsocketState.OPEN,
    onMessage: (callback) => {
      onMessage = callback;
    },
    onError: () => {},
    onClose: (callback) => {
      onClose = callback as () => void;
    },
  };
  const sent = (): unknown[][] =>
    jest.mocked(connection.send).mock.calls.map(([m]) => JSON.parse(m as string));
  return {
    connection,
    drop: () => onClose(),
    receive: (...message: unknown[]) => onMessage({ data: JSON.stringify(message) }),
    sent,
    reqs: () => sent().filter(([t]) => t === 'REQ') as Array<[string, string, ...Filter[]]>,
    closes: () => sent().filter(([t]) => t === 'CLOSE') as Array<[string, string]>,
  };
}

describe('RoboPool notifications in one subscription', () => {
  let pool: RoboPool;
  let r1: ReturnType<typeof relay>;
  let r2: ReturnType<typeof relay>;

  beforeEach(async () => {
    jest.useFakeTimers();
    jest.spyOn(console, 'log').mockImplementation(() => {});
    r1 = relay();
    r2 = relay();
    jest
      .spyOn(websocketClient, 'open')
      .mockResolvedValueOnce(r1.connection)
      .mockResolvedValueOnce(r2.connection);
    pool = new RoboPool({ network: 'mainnet' } as Settings);
    pool.connect(['wss://one', 'wss://two']);
    await Promise.resolve();
    await Promise.resolve();
  });

  afterEach(() => {
    pool.close();
    jest.clearAllTimers();
    jest.useRealTimers();
    jest.restoreAllMocks();
  });

  const events = () => ({ onevent: jest.fn(), oneose: jest.fn() });

  it('five robots are one REQ on each relay, never one per robot', () => {
    const ev = events();
    pool.updateNotificationSubscriptions({
      pubkeys: [C, A, B, 'd'.repeat(64), 'e'.repeat(64)],
      events: ev,
      options: { now: NOW },
    });
    for (const r of [r1, r2]) {
      expect(r.reqs()).toHaveLength(1);
      const [, , filter, more] = r.reqs()[0];
      expect(more).toBeUndefined();
      expect(filter['#p']).toEqual([A, B, C, 'd'.repeat(64), 'e'.repeat(64)]);
      expect(filter.since).toBe(NOW - BACKFILL);
    }
    expect(pool.getNotificationSubscriptionIds()).toHaveLength(1);
  });

  it('waits for EOSE from every relay before saying the history is loaded', () => {
    const ev = events();
    pool.updateNotificationSubscriptions({ pubkeys: [A, B], events: ev, options: { now: NOW } });
    const id = r1.reqs()[0][1];
    r1.receive('EOSE', id);
    expect(ev.oneose).not.toHaveBeenCalled();
    r2.receive('EOSE', id);
    expect(ev.oneose).toHaveBeenCalledTimes(1);
  });

  it('a new robot replaces the REQ: full history for it, a short overlap for the others', () => {
    const ev = events();
    pool.updateNotificationSubscriptions({ pubkeys: [A], events: ev, options: { now: NOW } });
    const oldId = r1.reqs()[0][1];
    pool.updateNotificationSubscriptions({
      pubkeys: [A, B],
      events: ev,
      options: { now: NOW + 100 },
    });
    const reqs = r1.reqs();
    expect(reqs).toHaveLength(2);
    const [, newId, added, kept] = reqs[1];
    expect(newId).not.toBe(oldId);
    expect(added).toEqual({ kinds: [1059], '#p': [B], since: NOW + 100 - BACKFILL });
    expect(kept).toEqual({
      kinds: [1059],
      '#p': [A],
      since: NOW + 100 - NOTIFICATION_KEPT_OVERLAP_SECONDS,
    });
    // the new REQ goes out before the old one is closed
    const order = r1.sent().map(([t, id]) => `${t}:${id}`);
    expect(order.indexOf(`REQ:${newId}`)).toBeLessThan(order.indexOf(`CLOSE:${oldId}`));
    expect(pool.activeRequests.has(oldId)).toBe(false);
    expect(pool.activeRequests.has(newId)).toBe(true);
    // events for the old id are not delivered any more
    r1.receive('EVENT', oldId, { id: 'late' });
    r1.receive('EVENT', newId, { id: 'live' });
    expect(ev.onevent.mock.calls.map(([e]) => e.id)).toEqual(['live']);
  });

  it('a robot leaving replaces the REQ without asking history again', () => {
    const ev = events();
    pool.updateNotificationSubscriptions({ pubkeys: [A, B], events: ev, options: { now: NOW } });
    const first = ev.oneose.mock.calls.length;
    pool.updateNotificationSubscriptions({ pubkeys: [A], events: ev, options: { now: NOW + 5 } });
    const [, , only, more] = r1.reqs()[1];
    expect(more).toBeUndefined();
    expect(only['#p']).toEqual([A]);
    expect(only.since).toBe(NOW + 5 - NOTIFICATION_KEPT_OVERLAP_SECONDS);
    expect(ev.oneose.mock.calls.length).toBe(first + 1);
    expect(pool.activeRequests.size).toBe(1);
  });

  it('the same robots ask nothing again; no robots close it', () => {
    const ev = events();
    pool.updateNotificationSubscriptions({ pubkeys: [B, A], events: ev, options: { now: NOW } });
    pool.updateNotificationSubscriptions({ pubkeys: [A, B, A], events: ev, options: { now: NOW } });
    expect(r1.reqs()).toHaveLength(1);
    const id = r1.reqs()[0][1];
    pool.updateNotificationSubscriptions({ pubkeys: [], events: ev });
    expect(r1.closes().map(([, i]) => i)).toContain(id);
    expect(pool.activeRequests.size).toBe(0);
    expect(pool.getNotificationSubscriptionIds()).toEqual([]);
  });

  it('a relay that reconnects gets the one REQ again', async () => {
    const ev = events();
    pool.updateNotificationSubscriptions({ pubkeys: [A, B, C], events: ev, options: { now: NOW } });
    const req = r1.reqs()[0];
    const r3 = relay();
    jest.mocked(websocketClient.open).mockResolvedValueOnce(r3.connection);
    r1.drop();
    jest.advanceTimersByTime(RECONNECT_MIN_MS);
    await Promise.resolve();
    await Promise.resolve();
    expect(r3.reqs()).toEqual([req]);
  });
});
