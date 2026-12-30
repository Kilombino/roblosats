import { WebsocketState, type WebsocketClient, type WebsocketConnection } from '..';
import { v4 as uuidv4 } from 'uuid';

// 0.9.19 (RoboSats 98766cdb): each connection has its own id (the one openWS was called with), so
// the native side routes messages, closes and failures to exactly this socket, a send answers
// synchronously (false = native has no socket for it any more), and close() closes the native
// socket too (before, it only forgot the handler and the native socket stayed open).
class WebsocketConnectionAndroid implements WebsocketConnection {
  constructor(connectionId: string, path: string) {
    this.connectionId = connectionId;
    this.path = path;
    // 0.9.10 (#29): the native side says when THIS socket closed or failed (a Tor circuit
    // dropping used to be silent: the connection looked OPEN for ever and nothing arrived).
    window.AndroidRobosats?.registerWSConnection(
      connectionId,
      (message) => {
        this.wsMessageListeners.forEach((f) => f({ data: message }));
      },
      () => {
        this.markClosed();
      },
      () => {
        this.wsErrorListeners.forEach((f) => f({ path }));
        this.markClosed();
      },
    );
  }

  private readonly connectionId: string;
  private readonly path: string;
  private state: number = WebsocketState.OPEN;

  private readonly wsMessageListeners: Array<(message: object) => void> = [];
  private readonly wsCloseListeners: Array<() => void> = [];
  private readonly wsErrorListeners: Array<(error: object) => void> = [];

  private markClosed(): void {
    if (this.state === WebsocketState.CLOSED) return;
    this.state = WebsocketState.CLOSED;
    window.AndroidRobosats?.removeWSConnection(this.connectionId);
    this.wsCloseListeners.forEach((f) => f());
  }

  public send: (message: string) => void = (message: string) => {
    if (this.state !== WebsocketState.OPEN) return;
    const sent = window.AndroidAppRobosats?.sendWsMessage(this.connectionId, message);
    // native has no socket for this id any more: closed, so the pool opens it again
    if (sent === false) this.markClosed();
  };

  public close: () => void = () => {
    if (this.state === WebsocketState.CLOSED) return;
    this.state = WebsocketState.CLOSED;
    window.AndroidRobosats?.removeWSConnection(this.connectionId);
    window.AndroidAppRobosats?.closeWS(this.connectionId);
  };

  public onMessage: (event: (message: object) => void) => void = (event) => {
    this.wsMessageListeners.push(event);
  };

  public onClose: (event: () => void) => void = (event) => {
    this.wsCloseListeners.push(event);
  };

  public onError: (event: (error: object) => void) => void = (event) => {
    this.wsErrorListeners.push(event);
  };

  public getReadyState: () => number = () => this.state;

  public getPath: () => string = () => this.path;
}

class WebsocketAndroidClient implements WebsocketClient {
  public open: (path: string) => Promise<WebsocketConnection> = async (path) => {
    return new Promise<WebsocketConnectionAndroid>((resolve, reject) => {
      const connectionId: string = uuidv4();
      window.AndroidRobosats?.storePromise(
        connectionId,
        () => {
          resolve(new WebsocketConnectionAndroid(connectionId, path));
        },
        () => {
          reject(new Error('Failed to establish a websocket connection.'));
        },
      );
      window.AndroidAppRobosats?.openWS(connectionId, path);
    });
  };
}

export default WebsocketAndroidClient;
