import { nip59, type Event } from 'nostr-tools';
import { Garage, type Coordinator, type Settings } from '../../models';
import defaultFederation from '../../../static/federation.json';
import { websocketClient, type WebsocketConnection, WebsocketState } from '../Websocket';
import thirdParties from '../../../static/thirdparties.json';
import { parseAccountRecoveryEvent } from '../../utils/accountRecovery';

// Live coordinator pubkeys injected by Federation.model via setFederationPubkeys().
// Starts from the bundled seed; updated after every successful federation vote.
let liveFederationPubkeys: string[] = Object.values(defaultFederation)
  .map((c) => c.nostrHexPubkey)
  .filter(Boolean);

export function setFederationPubkeys(pubkeys: string[]): void {
  if (pubkeys.length > 0) liveFederationPubkeys = pubkeys;
}

interface RoboPoolEvents {
  onevent: (event: Event) => void;
  oneose: () => void;
  onresubscribe?: () => void;
}

interface NotificationSubscriptionOptions {
  backfillSeconds?: number;
  now?: number;
  eoseTimeoutMs?: number;
}

interface UpdateNotificationSubscriptionsParams {
  pubkeys: string[];
  events: RoboPoolEvents;
  options?: NotificationSubscriptionOptions;
}

interface NotificationSubscriptionState {
  subId: string;
  handler: (url: string, event: MessageEvent) => void;
  /** the robots (#p) this one REQ covers, sorted */
  pubkeys: string[];
}

const DEFAULT_NOTIFICATION_BACKFILL_SECONDS = 48 * 60 * 60;
// 0.9.10 (#29): a relay socket that closes is opened again, 2 s, 4 s … at most 60 s apart.
export const RECONNECT_MIN_MS = 2000;
export const RECONNECT_MAX_MS = 60000;
// 0.9.19: a watchdog (from RoboSats 28e7fe8f, adapted): a relay still not open after
// WATCHDOG_CONNECTING_TIMEOUT_MS is opened again, and an open socket that has said nothing for
// LIVENESS_PROBE_AFTER_MS is asked an empty REQ; no answer in LIVENESS_PROBE_TIMEOUT_MS and it
// is treated as dropped (a dead Tor circuit can look open for ever).
export const WATCHDOG_INTERVAL_MS = 60000;
export const WATCHDOG_CONNECTING_TIMEOUT_MS = 300000;
export const LIVENESS_PROBE_AFTER_MS = 600000;
export const LIVENESS_PROBE_TIMEOUT_MS = 20000;
// 0.9.19: the book REQ (RoboSats ff01f107 + db40baca, as ONE REQ with two filters because the
// Roblosats relays allow 3 subscriptions per connection): pending orders of the last 30 h, and
// orders that left the book (every NIP-69 status but pending) of the last 2 h, so each filter
// stays far below the relay's 500-event cap instead of status updates crowding out the book.
export const BOOK_SUBSCRIPTION_ID = 'subscribeBook';
const BOOK_BACKFILL_SECONDS = 108000;
const BOOK_CLOSED_BACKFILL_SECONDS = 2 * 60 * 60;
export const BOOK_CLOSED_STATUSES = ['success', 'canceled', 'in-progress', 'expired'];

interface RelayHealth {
  epoch: number;
  connectingSince?: number;
  lastActivityAt?: number;
  probeId?: string;
  probingSince?: number;
  drop?: (why: string) => void;
}
const DEFAULT_NOTIFICATION_EOSE_TIMEOUT_MS = 5000;
// 0.9.20: the robots' notifications (gift wraps, the chat) go in ONE REQ per relay with every
// #p, instead of one REQ per robot: a relay that allows few subscriptions per connection
// (strfry's maxSubsPerConnection, 3 on the Kilobot relay until 31 Dec 2026) answered the extra
// ones with a NOTICE and never sent them live events, so the chat of a robot went silent.
// When the robots change the REQ is replaced: new robots get the full backfill, the ones it
// already had only the last NOTIFICATION_KEPT_OVERLAP_SECONDS (duplicates are dropped by id).
export const NOTIFICATION_KEPT_OVERLAP_SECONDS = 60;

class RoboPool {
  constructor(settings: Settings) {
    this.network = settings.network ?? 'mainnet';

    this.relays = [];
  }

  public relays: string[];
  public network: string;

  public webSockets: Record<string, WebsocketConnection | null> = {};
  private readonly messageHandlers: Array<(url: string, event: MessageEvent) => void> = [];
  private notificationSubscription?: NotificationSubscriptionState;
  private notificationSubscriptionId = 0;
  private notificationSubscriptionParams?: UpdateNotificationSubscriptionsParams;
  // 0.9.10 (#29): the open subscriptions (REQ by id), sent again to a relay that reconnects.
  // Before, a socket that dropped (a Tor circuit, the relay restarting) was never opened again
  // and its subscriptions were lost: the phone's chat stayed empty for the rest of the session.
  public readonly activeRequests: Map<string, string> = new Map();
  private readonly reconnectTimers: Map<string, ReturnType<typeof setTimeout>> = new Map();
  private readonly reconnectDelays: Map<string, number> = new Map();
  private readonly relayHealth: Map<string, RelayHealth> = new Map();
  private watchdog?: ReturnType<typeof setInterval>;
  private livenessId = 0;
  private everConnected = false;
  private bookRequest?: () => string;
  private bookEvents?: RoboPoolEvents;
  private bookHandler?: (url: string, event: MessageEvent) => void;
  /** Called whenever a relay connects or drops (the book footer's relay chip). */
  public onConnectionStateChange?: () => void;
  private readonly notificationTimeouts = new Set<ReturnType<typeof setTimeout>>();
  private readonly accountRecoverySubscriptions = new Map<
    string,
    { resubscribe: () => void; complete: () => void }
  >();

  updateRelays = (hostUrl: string, coordinators: Coordinator[]) => {
    const notifications = this.notificationSubscriptionParams;
    this.clearNotificationSubscriptions();
    this.disconnect();
    this.relays = [];
    // Coordinators without an address for the current network/origin produce an
    // empty relay URL — they must never enter the pool.
    const federationRelays = coordinators.map((coord) => coord.getRelayUrl()).filter(Boolean);
    const hostRelay = federationRelays.find((relay) => relay.includes(hostUrl));
    if (hostRelay) this.relays.push(hostRelay);

    // Up to 3 distinct relays; with fewer coordinators than that (Roblosats starts with one),
    // waiting for a third distinct relay would loop forever and freeze the page.
    const wanted = Math.min(3, new Set(federationRelays).size);
    while (this.relays.length < wanted) {
      const randomRelay =
        federationRelays[Math.floor(Math.random() * Object.keys(federationRelays).length)];
      if (!this.relays.includes(randomRelay)) {
        this.relays.push(randomRelay);
      }
    }
    this.connect();
    if (notifications) this.updateNotificationSubscriptions(notifications);
    this.accountRecoverySubscriptions.forEach(({ resubscribe }) => resubscribe());
  };

  connect = (relays: string[] = this.relays): void => {
    const sockets = this.webSockets;
    relays.forEach((url: string) => {
      if (Object.keys(this.webSockets).find((wUrl) => wUrl === url)) return;

      this.webSockets[url] = null;

      const scheduleReconnect = (): void => {
        if (sockets !== this.webSockets || this.reconnectTimers.has(url)) return;
        const delay = this.reconnectDelays.get(url) ?? RECONNECT_MIN_MS;
        this.reconnectDelays.set(url, Math.min(delay * 2, RECONNECT_MAX_MS));
        const timer = setTimeout(() => {
          this.reconnectTimers.delete(url);
          if (sockets !== this.webSockets) return;
          connectRelay(true);
        }, delay);
        this.reconnectTimers.set(url, timer);
      };

      const connectRelay = (again = false): void => {
        const health = this.health(url);
        health.epoch += 1;
        const epoch = health.epoch;
        health.connectingSince = Date.now();
        health.drop = undefined;
        const current = (): boolean =>
          sockets === this.webSockets && this.relayHealth.get(url)?.epoch === epoch;
        websocketClient
          .open(url)
          .then((connection) => {
            if (!current() || this.webSockets[url] !== null) {
              connection.close();
              return;
            }
            console.log(`${again ? 'Reconnected' : 'Connected'} to ${url}`);
            let dropped = false;
            const drop = (why: string): void => {
              if (dropped) return;
              dropped = true;
              console.log(`Disconnected from ${url} (${why})`);
              if (sockets !== this.webSockets || this.webSockets[url] !== connection) return;
              this.webSockets[url] = null;
              const h = this.health(url);
              h.drop = undefined;
              h.probeId = undefined;
              h.probingSince = undefined;
              h.connectingSince = Date.now();
              // our own reconnect takes over: the old socket must not keep retrying on its own
              connection.close();
              this.notifyConnectionChange();
              scheduleReconnect();
            };

            connection.onMessage((event) => {
              if (!current()) return;
              const h = this.health(url);
              h.lastActivityAt = Date.now();
              if (h.probeId !== undefined) {
                // any answer proves the socket alive: the probe is closed again
                const probeId = h.probeId;
                h.probeId = undefined;
                h.probingSince = undefined;
                if (connection.getReadyState() === WebsocketState.OPEN) {
                  connection.send(JSON.stringify(['CLOSE', probeId]));
                }
              }
              this.messageHandlers.forEach((handler) => {
                handler(url, event as unknown as MessageEvent<unknown>);
              });
            });

            connection.onError((error) => {
              console.error(`WebSocket error on ${url}:`, error);
              drop('error');
            });

            connection.onClose(() => drop('closed'));

            this.webSockets[url] = connection;
            this.reconnectDelays.delete(url);
            const h = this.health(url);
            h.connectingSince = undefined;
            h.lastActivityAt = Date.now();
            h.drop = drop;
            this.everConnected = true;
            this.notifyConnectionChange();
            // a new socket after a drop knows nothing: subscribe again to what is open (the
            // book with a fresh time window, starting from an empty book)
            if (again) {
              this.activeRequests.forEach((req, subId) => {
                if (subId === BOOK_SUBSCRIPTION_ID && this.bookRequest) {
                  this.bookEvents?.onresubscribe?.();
                  connection.send(this.bookRequest());
                } else {
                  connection.send(req);
                }
              });
            }
          })
          .catch(() => {
            if (!current()) return;
            scheduleReconnect();
          });
      };
      this.reconnectNow[url] = () => {
        const timer = this.reconnectTimers.get(url);
        if (timer) clearTimeout(timer);
        this.reconnectTimers.delete(url);
        connectRelay(true);
      };
      connectRelay();
    });
    this.startWatchdog();
  };

  private readonly reconnectNow: Record<string, () => void> = {};

  private health = (url: string): RelayHealth => {
    let h = this.relayHealth.get(url);
    if (!h) {
      h = { epoch: 0 };
      this.relayHealth.set(url, h);
    }
    return h;
  };

  private notifyConnectionChange = (): void => {
    this.onConnectionStateChange?.();
  };

  /** Relay URL -> WebsocketState (CONNECTING while there is no socket yet). */
  getConnectionStates = (): Record<string, number> => {
    const states: Record<string, number> = {};
    Object.entries(this.webSockets).forEach(([url, ws]) => {
      states[url] = ws ? ws.getReadyState() : WebsocketState.CONNECTING;
    });
    return states;
  };

  /** Whether any relay of this pool has connected (0/N at start-up is not an outage). */
  hasEverConnected = (): boolean => this.everConnected;

  private startWatchdog = (): void => {
    if (this.watchdog) return;
    this.watchdog = setInterval(this.watchdogTick, WATCHDOG_INTERVAL_MS);
  };

  private stopWatchdog = (): void => {
    if (this.watchdog) clearInterval(this.watchdog);
    this.watchdog = undefined;
  };

  watchdogTick = (): void => {
    const now = Date.now();
    Object.entries(this.webSockets).forEach(([url, ws]) => {
      const h = this.health(url);
      if (!ws) {
        // still opening (a first connection that never answered, or a reconnect that hangs)
        if (this.reconnectTimers.has(url)) return;
        if (h.connectingSince === undefined) h.connectingSince = now;
        else if (now - h.connectingSince > WATCHDOG_CONNECTING_TIMEOUT_MS) {
          console.log(`Relay ${url} still not open: opening it again`);
          this.reconnectNow[url]?.();
        }
        return;
      }
      if (ws.getReadyState() !== WebsocketState.OPEN) return;
      if (h.probingSince !== undefined) {
        if (now - h.probingSince > LIVENESS_PROBE_TIMEOUT_MS) h.drop?.('no answer');
        return;
      }
      if (now - (h.lastActivityAt ?? now) > LIVENESS_PROBE_AFTER_MS) {
        h.probeId = `liveness_${++this.livenessId}`;
        h.probingSince = now;
        ws.send(JSON.stringify(['REQ', h.probeId, { limit: 0 }]));
      }
    });
  };

  close = (): void => {
    this.clearNotificationSubscriptions();
    this.accountRecoverySubscriptions.forEach(({ complete }) => complete());
    this.stopWatchdog();
    this.disconnect();
  };

  private disconnect = (): void => {
    const sockets = this.webSockets;
    this.webSockets = {};
    this.reconnectTimers.forEach((timer) => clearTimeout(timer));
    this.reconnectTimers.clear();
    this.reconnectDelays.clear();
    this.relayHealth.clear();
    this.everConnected = false;
    Object.values(sockets).forEach((ws) => {
      ws?.close();
    });
  };

  /** Remembers REQs (by subscription id) until their CLOSE, to send them again on reconnect. */
  private trackRequest = (message: string): void => {
    if (!message.startsWith('["REQ"') && !message.startsWith('["CLOSE"')) return;
    try {
      const parsed = JSON.parse(message) as unknown[];
      const subId = String(parsed[1]);
      if (parsed[0] === 'REQ') this.activeRequests.set(subId, message);
      else this.activeRequests.delete(subId);
    } catch {
      // not ours to track
    }
  };

  private removeMessageHandler = (handler: (url: string, event: MessageEvent) => void): void => {
    const handlerIndex = this.messageHandlers.indexOf(handler);
    if (handlerIndex >= 0) {
      this.messageHandlers.splice(handlerIndex, 1);
    }
  };

  sendMessage = (message: string, isActive?: () => boolean): void => {
    this.trackRequest(message);
    const sockets = this.webSockets;
    const send = (url: string, message: string): void => {
      if (sockets !== this.webSockets || (isActive && !isActive())) return;
      const ws = this.webSockets[url];

      if (!ws || ws.getReadyState() === WebsocketState.CONNECTING) {
        setTimeout(send, 500, url, message);
      } else if (ws.getReadyState() === WebsocketState.OPEN) {
        ws.send(message);
      }
    };

    Object.keys(this.webSockets).forEach((url) => {
      send(url, message);
    });
  };

  subscribeBook = (robosatsOnly: boolean, events: RoboPoolEvents): void => {
    // Use the live coordinator list (updated after each federation vote).
    // Fall back to the bundled seed via liveFederationPubkeys initializer.
    let authors: string[] = [...liveFederationPubkeys];
    if (!robosatsOnly) {
      const thirdPartyPubkeys = (Object.values(thirdParties) as Array<{ nostrHexPubkey?: string }>)
        .map((f) => f.nostrHexPubkey)
        .filter((item): item is string => item !== undefined);
      authors = [...authors, ...thirdPartyPubkeys];
    }

    const subscribeBook = BOOK_SUBSCRIPTION_ID;

    const buildRequest = (): string => {
      const now = Math.floor(new Date().getTime() / 1000);
      return JSON.stringify([
        'REQ',
        subscribeBook,
        { authors, kinds: [38383], '#s': ['pending'], since: now - BOOK_BACKFILL_SECONDS },
        {
          authors,
          kinds: [38383],
          '#s': BOOK_CLOSED_STATUSES,
          since: now - BOOK_CLOSED_BACKFILL_SECONDS,
        },
      ]);
    };
    this.bookRequest = buildRequest;
    this.bookEvents = events;
    // a new book subscription replaces the previous one's handler (they used to pile up)
    if (this.bookHandler) this.removeMessageHandler(this.bookHandler);

    this.bookHandler = (_url: string, messageEvent: MessageEvent) => {
      const jsonMessage = JSON.parse(messageEvent.data);

      if (subscribeBook !== jsonMessage[1]) return;

      if (jsonMessage[0] === 'EVENT') {
        const event: Event = jsonMessage[2];
        const network = event.tags.find((e) => e[0] === 'network');
        if (network?.[1] === this.network) events.onevent(jsonMessage[2]);
      } else if (jsonMessage[0] === 'EOSE') {
        events.oneose();
      }
    };
    this.messageHandlers.push(this.bookHandler);

    this.sendMessage(buildRequest());
  };

  subscribeRatings = (events: RoboPoolEvents, pubkeys?: string[], id?: string): string => {
    // Use the live coordinator list; caller can still pass explicit pubkeys to override.
    const pubkeysFilter = pubkeys ?? [...liveFederationPubkeys];

    const subscriptionId = `subscribeRatings${id ?? ''}`;
    const sixMonthsAgo = Math.floor(new Date().getTime() / 1000) - 6 * 30 * 24 * 60 * 60;
    const requestRatings = [
      'REQ',
      subscriptionId,
      { kinds: [31986], '#p': pubkeysFilter, since: sixMonthsAgo },
    ];

    this.messageHandlers.push((_url: string, messageEvent: MessageEvent) => {
      const jsonMessage = JSON.parse(messageEvent.data);

      if (subscriptionId !== jsonMessage[1]) return;

      if (jsonMessage[0] === 'EVENT') {
        events.onevent(jsonMessage[2]);
      } else if (jsonMessage[0] === 'EOSE') {
        events.oneose();
      }
    });
    this.sendMessage(JSON.stringify(requestRatings));

    return subscriptionId;
  };

  closeSubscription = (subscriptionId: string): void => {
    this.sendMessage(JSON.stringify(['CLOSE', subscriptionId]));
  };

  clearNotificationSubscriptions = (): void => {
    this.notificationSubscriptionParams = undefined;
    this.notificationTimeouts.forEach((timeout) => clearTimeout(timeout));
    this.notificationTimeouts.clear();
    this.closeNotificationSubscription();
  };

  private closeNotificationSubscription = (): void => {
    const current = this.notificationSubscription;
    if (!current) return;
    this.notificationSubscription = undefined;
    this.sendMessage(JSON.stringify(['CLOSE', current.subId]));
    this.removeMessageHandler(current.handler);
  };

  /** The subscription ids open for notifications (one at most since 0.9.20). */
  getNotificationSubscriptionIds = (): string[] =>
    this.notificationSubscription ? [this.notificationSubscription.subId] : [];

  updateNotificationSubscriptions = ({
    pubkeys,
    events,
    options,
  }: UpdateNotificationSubscriptionsParams): void => {
    this.notificationSubscriptionParams = { pubkeys, events, options };
    const targetPubkeys = Array.from(
      new Set(
        pubkeys.filter((pubkey): pubkey is string => typeof pubkey === 'string' && pubkey !== ''),
      ),
    ).sort();
    const previous = this.notificationSubscription;
    const kept = previous ? previous.pubkeys.filter((p) => targetPubkeys.includes(p)) : [];
    const toAdd = targetPubkeys.filter((pubkey) => !kept.includes(pubkey));

    if (previous && toAdd.length === 0 && kept.length === previous.pubkeys.length) {
      // the same robots: nothing to ask again
      events.oneose();
      return;
    }
    if (targetPubkeys.length === 0) {
      this.closeNotificationSubscription();
      events.oneose();
      return;
    }

    const now = options?.now ?? Math.floor(new Date().getTime() / 1000);
    const backfillSeconds = options?.backfillSeconds ?? DEFAULT_NOTIFICATION_BACKFILL_SECONDS;
    const eoseTimeoutMs = options?.eoseTimeoutMs ?? DEFAULT_NOTIFICATION_EOSE_TIMEOUT_MS;
    const since = Math.max(0, now - Math.max(0, backfillSeconds));
    const keptSince = Math.max(since, now - NOTIFICATION_KEPT_OVERLAP_SECONDS);

    const filters: Array<Record<string, unknown>> = [];
    if (toAdd.length > 0) filters.push({ kinds: [1059], '#p': toAdd, since });
    if (kept.length > 0) filters.push({ kinds: [1059], '#p': kept, since: keptSince });

    const subId = `notification_${++this.notificationSubscriptionId}`;
    const expectedRelayCount = Object.keys(this.webSockets).length;
    const eoseRelays = new Set<string>();
    let eoseTimeout: ReturnType<typeof setTimeout> | null = null;
    let completed = false;

    const complete = (): void => {
      if (completed) return;
      completed = true;

      if (eoseTimeout) {
        clearTimeout(eoseTimeout);
        this.notificationTimeouts.delete(eoseTimeout);
        eoseTimeout = null;
      }

      events.oneose();
    };

    // only robots that are new wait for their history; a replacement without them is done
    const waitForEose = toAdd.length > 0 && expectedRelayCount > 0;

    const handler = (url: string, messageEvent: MessageEvent): void => {
      try {
        const jsonMessage = JSON.parse(messageEvent.data);

        if (subId !== jsonMessage[1]) return;

        if (jsonMessage[0] === 'EVENT') {
          const event: Event = jsonMessage[2];
          events.onevent(event);
        } else if (jsonMessage[0] === 'EOSE' && waitForEose) {
          eoseRelays.add(url);
          if (eoseRelays.size >= expectedRelayCount) complete();
        }
      } catch {
        // Ignore parse errors
      }
    };

    this.messageHandlers.push(handler);
    this.notificationSubscription = { subId, handler, pubkeys: targetPubkeys };
    // the new REQ first, then the old one is closed: no gap on the same socket
    this.sendMessage(
      JSON.stringify(['REQ', subId, ...filters]),
      () => this.notificationSubscription?.subId === subId,
    );
    if (previous) {
      this.sendMessage(JSON.stringify(['CLOSE', previous.subId]));
      this.removeMessageHandler(previous.handler);
    }

    if (!waitForEose) {
      complete();
    } else {
      eoseTimeout = setTimeout(() => {
        complete();
      }, eoseTimeoutMs);
      this.notificationTimeouts.add(eoseTimeout);
    }
  };

  subscribeNotifications = (garage: Garage, events: RoboPoolEvents): void => {
    const hexPubKeys = Object.values(garage.slots)
      .map((s) => s.nostrPubKey)
      .filter((pubkey): pubkey is string => Boolean(pubkey));

    this.updateNotificationSubscriptions({ pubkeys: hexPubKeys, events });
  };

  sendEvent = (event: Event): void => {
    const message = ['EVENT', event];

    this.sendMessage(JSON.stringify(message));
  };

  subscribeAccountRecovery = (
    nostrPubKey: string,
    nostrSecKey: Uint8Array,
    onAccountFound: (accountIndex: number, createdAt: number) => void,
    onComplete: () => void,
  ): void => {
    const subscriptionId = `accountRecovery_${Math.random().toString(36).substring(7)}`;
    const eoseRelays = new Set<string>();
    let expectedRelayCount = Object.keys(this.webSockets).length;
    const completeTimeoutMs = 5000;
    let completeTimeout: ReturnType<typeof setTimeout> | null = null;
    let isComplete = false;

    const completeRecovery = (): void => {
      if (isComplete) return;

      isComplete = true;

      if (completeTimeout) {
        clearTimeout(completeTimeout);
        completeTimeout = null;
      }

      this.sendMessage(JSON.stringify(['CLOSE', subscriptionId]));
      this.removeMessageHandler(handler);
      this.accountRecoverySubscriptions.delete(subscriptionId);
      onComplete();
    };

    if (expectedRelayCount === 0) {
      onComplete();
      return;
    }

    const request = [
      'REQ',
      subscriptionId,
      {
        kinds: [1059],
        '#p': [nostrPubKey],
      },
    ];

    const handler = (_url: string, messageEvent: MessageEvent) => {
      if (isComplete) return;

      try {
        const jsonMessage = JSON.parse(messageEvent.data);

        if (jsonMessage[1] !== subscriptionId) return;

        if (jsonMessage[0] === 'EVENT') {
          const wrappedEvent: Event = jsonMessage[2];

          try {
            const unwrappedEvent = nip59.unwrapEvent(wrappedEvent, nostrSecKey);
            // Anyone can encrypt to our pubkey; only this key may author its recovery state.
            if (unwrappedEvent.pubkey !== nostrPubKey) return;
            const recoveryData = parseAccountRecoveryEvent(unwrappedEvent as Event);

            if (recoveryData) {
              onAccountFound(recoveryData.accountIndex, unwrappedEvent.created_at);
            }
          } catch {
            // Ignore events we can't unwrap (might be for other purposes)
          }
        } else if (jsonMessage[0] === 'EOSE') {
          eoseRelays.add(_url);

          if (eoseRelays.size >= expectedRelayCount) {
            completeRecovery();
            return;
          }
        }
      } catch {
        // Ignore parse errors
      }
    };

    const resubscribe = (): void => {
      eoseRelays.clear();
      expectedRelayCount = Object.keys(this.webSockets).length;
      if (expectedRelayCount === 0) {
        completeRecovery();
      } else {
        this.sendMessage(JSON.stringify(request), () => !isComplete);
      }
    };

    this.messageHandlers.push(handler);
    this.accountRecoverySubscriptions.set(subscriptionId, {
      resubscribe,
      complete: completeRecovery,
    });
    // Bound the whole recovery, including silent relays and pool replacements.
    completeTimeout = setTimeout(completeRecovery, completeTimeoutMs);
    resubscribe();
  };
}

export default RoboPool;
