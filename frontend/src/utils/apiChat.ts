/**
 * Roblosats 0.9.20: the API chat (EncryptedApiChat) polls every 5 s from its last index. Each
 * server message is decrypted once: the ones already shown, being decrypted, or that failed are
 * skipped, so a poll (or a send's echo, or the peer key arriving) no longer decrypts the whole
 * chat again. Before, a message that could not be decrypted kept the offset where it was and
 * every poll fetched and decrypted everything after it again.
 */

export interface IndexedMessage {
  index: number;
}

export class ApiChatTracker {
  /** decrypted (shown) or given up: never decrypted again */
  private readonly done = new Set<number>();
  /** being decrypted right now */
  private readonly inFlight = new Set<number>();

  /** The messages of a server answer still to decrypt, each index once, in order. */
  pending = <M extends IndexedMessage>(messages: M[] | undefined | null): M[] => {
    const out: M[] = [];
    const seen = new Set<number>();
    (messages ?? []).forEach((m) => {
      if (m == null || typeof m.index !== 'number') return;
      if (this.done.has(m.index) || this.inFlight.has(m.index) || seen.has(m.index)) return;
      seen.add(m.index);
      out.push(m);
    });
    return out.sort((a, b) => a.index - b.index);
  };

  start = (index: number): void => {
    this.inFlight.add(index);
  };

  /** decrypted, or could not be (it is not retried) */
  finish = (index: number): void => {
    this.inFlight.delete(index);
    this.done.add(index);
  };

  /** not attempted after all (keys missing): it may be tried again */
  release = (index: number): void => {
    this.inFlight.delete(index);
  };

  /** an index already shown elsewhere (a message list restored from the order) */
  markDone = (index: number): void => {
    this.done.add(index);
  };

  isDone = (index: number): boolean => this.done.has(index);
}

/** The offset to poll from: the highest index decrypted or given up, never going back. */
export const nextOffset = (current: number, index: number): number =>
  current < index ? index : current;
