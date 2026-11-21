declare global {
  interface Window {
    AndroidDataRobosats?: AndroidDataRobosats;
    AndroidAppRobosats?: AndroidAppRobosats;
    AndroidRobosats?: AndroidRobosats;
    RobosatsSettings: 'web-basic' | 'web-pro' | 'selfhosted-basic' | 'selfhosted-pro';
  }
}

interface AndroidDataRobosats {
  navigateToPage: string;
}

interface AndroidAppRobosats {
  getEncryptedStorage: (uuid: string, key: string) => void;
  setEncryptedStorage: (uuid: string, key: string, value: string) => void;
  deleteEncryptedStorage: (uuid: string, key: string) => void;
  generateRoboname: (uuid: string, initialString: string) => void;
  generateRobohash: (uuid: string, initialString: string) => void;
  copyToClipboard: (value: string) => void;
  getTorStatus: (uuid: string) => void;
  // 0.9.3: FLAG_KEEP_SCREEN_ON while an onchain signature of this app is pending
  keepScreenOn?: (on: boolean) => void;
  openWS: (uuid: string, path: string) => void;
  sendWsMessage: (connectionId: string, message: string) => boolean;
  closeWS: (connectionId: string) => void;
  sendRequest: (
    uuid: string,
    action: 'GET' | 'POST' | 'DELETE' | 'PUT',
    url: string,
    headers: string,
    body: string,
  ) => void;
  sendBinary: (uuid: string, url: string, headers: string, base64Data: string) => void;
  getBinary: (uuid: string, url: string) => void;
  // rl31-beta12: plain-text request (rescue explorer); resolves {status, body (base64)}
  sendText?: (uuid: string, method: string, url: string, contentType: string, body: string) => void;
  restart: () => void;
  // 0.9.11: Tor (built-in / Orbot) and Clearnet mode, changed in place
  setNetworkMode?: (useProxy: boolean, clearnet: boolean, hosts: string) => void;
  isClearnet?: () => boolean;
  // 0.9.6: in-app update (resolves {status, version, current, url, notes, canInstall})
  checkUpdate?: (uuid: string) => void;
  startUpdate?: () => void;
  allowInstalls?: () => void;
  resumeUpdate?: () => void;
  openReleasePage?: (url: string) => void;
  appVersion?: () => string;
  // 0.9.6: recent logs (resolves the redacted text) and background reliability
  getRecentLogs?: (uuid: string) => void;
  shareText?: (text: string) => void;
  backgroundStatus?: (uuid: string) => void;
  requestNotificationPermission?: () => void;
  requestBatteryExemption?: () => void;
  // 0.9.7: the order a tapped notification asked to open ({path, robot} JSON, or "")
  takePendingNavigation?: () => string;
  // Kilowallet (ROBLO tab): {host, version, clearnet, platform?, features?} as JSON, answered at once
  hostInfo?: () => string;
  // Kilowallet's wallet (see utils/host.ts hostCan): each one opens a native sheet in Kilowallet
  // and resolves the uuid with a txid, a lock, an address or an invoice. kw4: every button checks
  // its own method (a Kilowallet may have on-chain payments and no Lightning).
  walletPay?: (
    uuid: string,
    address: string,
    sats: number,
    orderRef: string,
    feeHint: number,
  ) => void;
  walletPayInvoice?: (uuid: string, bolt11: string, orderRef: string) => void;
  walletAddress?: (uuid: string, purpose: string, orderRef: string) => void;
  walletInvoice?: (uuid: string, sats: number, memo: string) => void;
  hostExplorer?: () => string;
}

class AndroidRobosats {
  private WSConnections: Record<string, (message?: string) => void> = {};
  private WSError: Record<string, () => void> = {};
  private WSClose: Record<string, () => void> = {};

  private promises: Record<
    string,
    {
      resolve: (value: string | PromiseLike<string>) => void;
      reject: (reason?: string) => void;
    }
  > = {};

  public navigateToPage: (orderPath: string) => void = (orderPath) => {
    console.log('orderPath', orderPath);
  };

  public storePromise: (
    uuid: string,
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    resolve: (value: any | PromiseLike<any>) => void,
    reject?: (reason?: string) => void,
  ) => void = (uuid, resolve, reject) => {
    this.promises[uuid] = {
      resolve,
      reject: reject || ((error) => console.error('Promise rejected:', error)),
    };
  };

  public onResolvePromise: (uuid: string, response: string) => void = (uuid, response) => {
    if (this.promises[uuid]) {
      this.promises[uuid].resolve(response);
      delete this.promises[uuid]; // Clean up after resolving
    } else {
      console.warn(`No promise found for UUID: ${uuid}`);
    }
  };

  public onRejectPromise: (uuid: string, error: string) => void = (uuid, error) => {
    if (this.promises[uuid]) {
      this.promises[uuid].reject(error);
      delete this.promises[uuid]; // Clean up after rejecting
    } else {
      console.warn(`No promise found for UUID: ${uuid}`);
    }
  };

  // 0.9.19 (RoboSats 98766cdb): sockets are keyed by their own connection id, not by URL, so a
  // late close of an old socket to the same relay can never remove the current one's handlers
  // (the Roblosats 17 nov 2026 fix is no longer needed).
  public registerWSConnection: (
    connectionId: string,
    onMessage: (message?: string) => void,
    onClose: () => void,
    onError: () => void,
  ) => void = (connectionId, onMessage, onClose, onError) => {
    this.WSConnections[connectionId] = onMessage;
    this.WSError[connectionId] = onError;
    this.WSClose[connectionId] = onClose;
  };

  public removeWSConnection: (connectionId: string) => void = (connectionId) => {
    delete this.WSConnections[connectionId];
    delete this.WSError[connectionId];
    delete this.WSClose[connectionId];
  };

  public onWSMessage: (connectionId: string, message: string) => void = (connectionId, message) => {
    this.WSConnections[connectionId]?.(message);
  };

  public onWsError: (connectionId: string) => void = (connectionId) => {
    this.WSError[connectionId]?.();
  };

  public onWsClose: (connectionId: string) => void = (connectionId) => {
    this.WSClose[connectionId]?.();
  };

  // 0.9.7: set by the router; the app calls it when a notification is tapped while open
  public onNavigationIntent: (() => void) | undefined = undefined;

  // 0.9.6: progress of the in-app update ({state, percent?, message?})
  private updateListener: ((state: string) => void) | null = null;

  public setUpdateListener: (listener: ((state: string) => void) | null) => void = (listener) => {
    this.updateListener = listener;
  };

  public onUpdateState: (state: string) => void = (state) => {
    this.updateListener?.(state);
  };
}

export default AndroidRobosats;
