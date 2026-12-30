let mockN = 0;
jest.mock('uuid', () => ({
  v4: () => `00000000-0000-4000-8000-${String(++mockN).padStart(12, '0')}`,
}));

// 0.9.10 (#29): on Android a socket that failed after opening still said OPEN for ever.
// 0.9.19 (RoboSats 98766cdb): sockets are keyed by their own connection id; close() closes the
// native socket; a send answers true/false synchronously.
describe('Android websocket bridge', () => {
  const g = globalThis as unknown as { window: Record<string, unknown> };
  /* eslint-disable @typescript-eslint/no-require-imports */
  const load = () => {
    g.window = { navigator: { userAgent: 'AndroidRobosats' } };
    const AndroidRobosats = require('../../Android').default;
    const { WebsocketState, websocketClient } = require('..');
    const bridge = new AndroidRobosats();
    g.window.AndroidRobosats = bridge;
    const native = {
      ids: [] as string[],
      openWS: jest.fn((id: string) => {
        native.ids.push(id);
        setTimeout(() => bridge.onResolvePromise(id, 'ok'), 0);
      }),
      sendWsMessage: jest.fn((_id: string, _m: string) => true),
      closeWS: jest.fn(),
    };
    g.window.AndroidAppRobosats = native;
    return { bridge, native, WebsocketState, websocketClient };
  };
  /* eslint-enable @typescript-eslint/no-require-imports */

  it('a native failure closes the connection and stops sending into it', async () => {
    const { bridge, native, WebsocketState, websocketClient } = load();
    const conn = await websocketClient.open('ws://relay.onion/relay/');
    const closed = jest.fn();
    conn.onClose(closed);
    expect(conn.getReadyState()).toBe(WebsocketState.OPEN);
    conn.send('["REQ","a",{}]');
    expect(native.sendWsMessage).toHaveBeenCalledWith(native.ids[0], '["REQ","a",{}]');
    bridge.onWsError(native.ids[0]);
    expect(conn.getReadyState()).toBe(WebsocketState.CLOSED);
    expect(closed).toHaveBeenCalledTimes(1);
    conn.send('["REQ","b",{}]');
    expect(native.sendWsMessage).toHaveBeenCalledTimes(1);
    bridge.onWsClose(native.ids[0]);
    expect(closed).toHaveBeenCalledTimes(1); // told once
  });

  it('a refused send closes the connection', async () => {
    const { native, WebsocketState, websocketClient } = load();
    const conn = await websocketClient.open('ws://relay2.onion/relay/');
    const closed = jest.fn();
    conn.onClose(closed);
    native.sendWsMessage.mockReturnValueOnce(false);
    conn.send('["EVENT",{}]');
    expect(conn.getReadyState()).toBe(WebsocketState.CLOSED);
    expect(closed).toHaveBeenCalledTimes(1);
  });

  it('two sockets to the same relay are independent, and close() closes the native one', async () => {
    const { bridge, native, websocketClient } = load();
    const a = await websocketClient.open('ws://relay.onion/relay/');
    const b = await websocketClient.open('ws://relay.onion/relay/');
    const gotA = jest.fn();
    const gotB = jest.fn();
    a.onMessage(gotA);
    b.onMessage(gotB);
    a.close();
    expect(native.closeWS).toHaveBeenCalledWith(native.ids[0]);
    bridge.onWSMessage(native.ids[0], 'late');
    bridge.onWSMessage(native.ids[1], 'hello');
    expect(gotA).not.toHaveBeenCalled();
    expect(gotB).toHaveBeenCalledWith({ data: 'hello' });
  });
});
