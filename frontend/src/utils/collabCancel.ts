/**
 * Roblosats 0.9.20: what the order page says and offers about a collaborative cancellation.
 *
 * The coordinator (api/logics.py cancel_order) cancels by agreement only while the trade escrow
 * is locked and the fiat is not marked as sent yet: status 8 (waiting for the buyer's invoice)
 * and 9 (chat). In 10 (fiat sent) a cancel request is refused (error 1021), so a request made
 * earlier can no longer be accepted there. There is no call to withdraw a request: asking twice
 * only sets the same flag again.
 */

export interface CollabCancelOrder {
  id?: number;
  shortAlias?: string;
  status: number;
  pending_cancel?: boolean;
  asked_for_cancel?: boolean;
  /** the buyer pressed "Confirm sent" (also true right after it, before the status catches up) */
  is_fiat_sent?: boolean;
}

export type CollabCancelKind =
  /** the counterpart asked: accept it or keep trading */
  | 'peer_asked'
  /** this robot asked and waits for the counterpart */
  | 'you_asked'
  /** a request is still flagged but the fiat is marked as sent: nothing to accept any more */
  | 'too_late'
  | null;

export const COLLAB_CANCEL_STATUSES = [8, 9];

export const collabCancelKind = (o: CollabCancelOrder | null | undefined): CollabCancelKind => {
  if (!o) return null;
  // 0.9.21: once the buyer confirmed the payment as sent, never offer to accept a cancellation
  if (o.is_fiat_sent === true)
    return o.pending_cancel === true || o.asked_for_cancel === true ? 'too_late' : null;
  if (COLLAB_CANCEL_STATUSES.includes(o.status)) {
    if (o.pending_cancel === true) return 'peer_asked';
    if (o.asked_for_cancel === true) return 'you_asked';
    return null;
  }
  if (o.status === 10 && (o.pending_cancel === true || o.asked_for_cancel === true))
    return 'too_late';
  return null;
};

/**
 * 0.9.21: what the chat's button row offers about it. 'ask' = the "Collaborative cancel" button
 * (status 9 only: in 10 the coordinator refuses), 'asked' = this robot's request is pending,
 * null = nothing (the counterpart asked: the alert above has the buttons).
 */
export const collabCancelAction = (
  o: CollabCancelOrder | null | undefined,
): 'ask' | 'asked' | null => {
  if (!o || o.status !== 9 || o.is_fiat_sent === true) return null;
  if (o.pending_cancel === true) return null;
  if (o.asked_for_cancel === true) return 'asked';
  return 'ask';
};

/** "Keep trading" hides the counterpart's request on this device, for the whole session. */
const keptTrading = new Set<string>();

const keyOf = (o: CollabCancelOrder): string => `${o.shortAlias ?? ''}/${o.id ?? ''}`;

export const keepTrading = (o: CollabCancelOrder): void => {
  keptTrading.add(keyOf(o));
};

export const isKeptTrading = (o: CollabCancelOrder | null | undefined): boolean =>
  Boolean(o) && keptTrading.has(keyOf(o as CollabCancelOrder));

/** for tests */
export const resetKeptTrading = (): void => {
  keptTrading.clear();
};
