import type { Settings } from '../../models';
import RoboPool, {
  BOOK_CLOSED_STATUSES,
  LIVENESS_PROBE_AFTER_MS,
  LIVENESS_PROBE_TIMEOUT_MS,
  RECONNECT_MIN_MS,
  WATCHDOG_CONNECTING_TIMEOUT_MS,
  WATCHDOG_INTERVAL_MS,
} from '../RoboPool';
import { websocketClient, WebsocketState, type WebsocketConnection } from '../Websocket';

jest.mock('../System', () => ({ systemClient: { setItem: jest.fn() } }));

// 0.9.19: the book in one REQ with a pending and a closed filter, a fresh book after a
// reconnect, the relay chip's states, and the watchdog (silent sockets, opens that hang).
function relay() {
  let onMessage: (message: object) => void = () => {};
  let onClose: () => void = () => {};
  let state: number = WebsocketState.OPEN;
  const connection: WebsocketConnection = {
    send: jest.fn(),
    close: jest.fn(),
    getReadyState: () => state,
    onMessage: (callback) => {
      onMessage = callback;
    },
    onError: () => {},
    onClose: (callback) => {
      onClose = callback;
    },
  };
  return {
    connection,
    receive: (...message: unknown[]) => onMessage({ data: JSON.stringify(message) }),
    drop: () => {
      state = WebsocketState.CLOSED;
      onClose();
    },
    sent: () => jest.mocked(connection.send).mock.calls.map(([m]) => JSON.parse(m)),
  };
}

const flush = async (): Promise<void> => {
  for (let i = 0; i < 5; i++) await Promise.resolve();
};
const URL = 'ws://relay.onion/relay/';

describe('RoboPool 0.9.19', () => {
  let pool: RoboPool;
  let first: ReturnType<typeof relay>;
  let second: ReturnType<typeof relay>;

  beforeEach(async () => {
    jest.useFakeTimers();
    jest.spyOn(console, 'log').mockImplementation(() => {});
    jest.spyOn(console, 'error').mockImplementation(() => {});
    first = relay();
    second = relay();
    jest
      .spyOn(websocketClient, 'open')
      .mockResolvedValueOnce(first.connection)
      .mockResolvedValue(second.connection);
    pool = new RoboPool({ network: 'mainnet' } as Settings);
    pool.connect([URL]);
    await flush();
  });

  afterEach(() => {
    pool.close();
    jest.clearAllTimers();
    jest.useRealTimers();
    jest.restoreAllMocks();
  });

  it('asks the book as one REQ: pending orders (30 h) and orders that left it (2 h)', () => {
    pool.subscribeBook(true, { onevent: () => {}, oneose: () => {} });
    const req = first.sent().find(([t, id]) => t === 'REQ' && id === 'subscribeBook');
    expect(req).toHaveLength(4);
    const [, , pending, closed] = req!;
    expect(pending['#s']).toEqual(['pending']);
    expect(closed['#s']).toEqual(BOOK_CLOSED_STATUSES);
    expect(closed['#s']).toEqual(['success', 'canceled', 'in-progress', 'expired']);
    expect(pending.since).toBeLessThan(closed.since);
    expect(closed.since - pending.since).toBe(108000 - 7200);
  });

  it('a reconnected relay gets a fresh book REQ and the book starts empty', async () => {
    const resubscribe = jest.fn();
    pool.subscribeBook(true, { onevent: () => {}, oneose: () => {}, onresubscribe: resubscribe });
    const before = first.sent().find(([, id]) => id === 'subscribeBook')!;
    jest.advanceTimersByTime(60_000);
    first.drop();
    expect(first.connection.close).toHaveBeenCalled(); // the old socket stops for good
    jest.advanceTimersByTime(RECONNECT_MIN_MS);
    await flush();
    expect(resubscribe).toHaveBeenCalledTimes(1);
    const after = second.sent().find(([, id]) => id === 'subscribeBook')!;
    expect(after[2].since).toBeGreaterThan(before[2].since); // a new time window
  });

  it('subscribing the book again replaces the previous handler', () => {
    const one = jest.fn();
    const two = jest.fn();
    pool.subscribeBook(true, { onevent: one, oneose: () => {} });
    pool.subscribeBook(true, { onevent: two, oneose: () => {} });
    first.receive('EVENT', 'subscribeBook', { id: 'x', tags: [['network', 'mainnet']] });
    expect(one).not.toHaveBeenCalled();
    expect(two).toHaveBeenCalledTimes(1);
  });

  it('reports the relay states for the book chip', async () => {
    const changed = jest.fn();
    pool.onConnectionStateChange = changed;
    expect(pool.getConnectionStates()).toEqual({ [URL]: WebsocketState.OPEN });
    expect(pool.hasEverConnected()).toBe(true);
    first.drop();
    expect(changed).toHaveBeenCalled();
    expect(pool.getConnectionStates()).toEqual({ [URL]: WebsocketState.CONNECTING });
  });

  it('probes a socket that has been silent for long and drops it if it does not answer', async () => {
    jest.advanceTimersByTime(LIVENESS_PROBE_AFTER_MS + WATCHDOG_INTERVAL_MS);
    const probe = first.sent().find(([t, id]) => t === 'REQ' && String(id).startsWith('liveness_'));
    expect(probe).toBeTruthy();
    expect(probe![2]).toEqual({ limit: 0 });
    jest.advanceTimersByTime(LIVENESS_PROBE_TIMEOUT_MS + WATCHDOG_INTERVAL_MS);
    expect(pool.webSockets[URL]).toBeNull();
    jest.advanceTimersByTime(RECONNECT_MIN_MS);
    await flush();
    expect(pool.webSockets[URL]).toBe(second.connection);
  });

  it('a probe that is answered closes and the socket stays', () => {
    jest.advanceTimersByTime(LIVENESS_PROBE_AFTER_MS + WATCHDOG_INTERVAL_MS);
    const probe = first
      .sent()
      .find(([t, id]) => t === 'REQ' && String(id).startsWith('liveness_'))!;
    first.receive('EOSE', probe[1]);
    expect(first.sent()).toContainEqual(['CLOSE', probe[1]]);
    jest.advanceTimersByTime(LIVENESS_PROBE_TIMEOUT_MS + WATCHDOG_INTERVAL_MS);
    expect(pool.webSockets[URL]).toBe(first.connection);
  });

  it('a probe is not remembered as a subscription to repeat', () => {
    jest.advanceTimersByTime(LIVENESS_PROBE_AFTER_MS + WATCHDOG_INTERVAL_MS);
    expect([...pool.activeRequests.keys()].some((id) => id.startsWith('liveness_'))).toBe(false);
  });

  it('opens again a relay whose first connection never answered', async () => {
    jest.mocked(websocketClient.open).mockReset();
    jest
      .mocked(websocketClient.open)
      .mockReturnValueOnce(new Promise(() => {})) // hangs for ever
      .mockResolvedValue(second.connection);
    const other = new RoboPool({ network: 'mainnet' } as Settings);
    other.connect(['ws://other.onion/relay/']);
    await flush();
    expect(other.webSockets['ws://other.onion/relay/']).toBeNull();
    jest.advanceTimersByTime(WATCHDOG_CONNECTING_TIMEOUT_MS + 2 * WATCHDOG_INTERVAL_MS);
    await flush();
    expect(websocketClient.open).toHaveBeenCalledTimes(2);
    expect(other.webSockets['ws://other.onion/relay/']).toBe(second.connection);
    other.close();
  });
});
