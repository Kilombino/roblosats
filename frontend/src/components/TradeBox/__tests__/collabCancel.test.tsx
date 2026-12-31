import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import CollabCancelAlert from '../CollabCancelAlert';
import { ConfirmCollabCancelDialog } from '../Dialogs/ConfirmCollabCancel';
import {
  collabCancelAction,
  collabCancelKind,
  isKeptTrading,
  keepTrading,
  resetKeptTrading,
} from '../../../utils/collabCancel';
import { type Order } from '../../../models';

jest.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, vars?: Record<string, string>) =>
      vars ? Object.entries(vars).reduce((s, [k, v]) => s.replace(`{{${k}}}`, v), key) : key,
  }),
}));

// 0.9.20 (Kilobot order 72): the counterpart's request to cancel by agreement had no button
// next to it; the only one was hidden in the "…" order options.

const order = (o: Partial<Order>): Order =>
  ({
    id: 72,
    shortAlias: 'kilobot',
    is_maker: true,
    maker_nick: 'Maker',
    taker_nick: 'Taker',
    pending_cancel: false,
    asked_for_cancel: false,
    status: 9,
    ...o,
  }) as unknown as Order;

describe('collaborative cancel: what the order page offers', () => {
  beforeEach(resetKeptTrading);

  it('only while the coordinator can cancel by agreement (8, 9)', () => {
    expect(collabCancelKind({ status: 9, pending_cancel: true })).toBe('peer_asked');
    expect(collabCancelKind({ status: 8, pending_cancel: true })).toBe('peer_asked');
    expect(collabCancelKind({ status: 9, asked_for_cancel: true })).toBe('you_asked');
    expect(collabCancelKind({ status: 9 })).toBeNull();
    expect(collabCancelKind({ status: 10, pending_cancel: true })).toBe('too_late');
    expect(collabCancelKind({ status: 10, asked_for_cancel: true })).toBe('too_late');
    expect(collabCancelKind({ status: 10 })).toBeNull();
    expect(collabCancelKind({ status: 11, pending_cancel: true })).toBeNull();
    expect(collabCancelKind(null)).toBeNull();
  });

  it('the counterpart asked: the alert has the accept and keep-trading buttons', () => {
    const html = renderToStaticMarkup(
      <CollabCancelAlert order={order({ pending_cancel: true })} onAcceptCancel={() => {}} />,
    );
    expect(html).toContain('Taker is asking for a collaborative cancel');
    expect(html).toContain('data-testid="collab-cancel-accept"');
    expect(html).toContain('Accept cancellation');
    expect(html).toContain('data-testid="collab-cancel-keep"');
    expect(html).toContain('Keep trading');
  });

  it('the accept button opens the existing dialog; keep trading hides it for that order', () => {
    const onAccept = jest.fn();
    const onKeep = jest.fn();
    const o = order({ pending_cancel: true });
    const el = CollabCancelAlert({ order: o, onAcceptCancel: onAccept, onKeepTrading: onKeep });
    const buttons: React.ReactElement[] = [];
    const walk = (n: unknown): void => {
      if (!React.isValidElement(n)) {
        if (Array.isArray(n)) n.forEach(walk);
        return;
      }
      const props = n.props as { children?: unknown; 'data-testid'?: string };
      if (props['data-testid']?.startsWith('collab-cancel-')) buttons.push(n);
      walk(props.children);
    };
    walk(el);
    type ButtonProps = { 'data-testid'?: string; onClick: () => void };
    const byId = (id: string): ButtonProps =>
      buttons.map((b) => b.props as ButtonProps).find((p) => p['data-testid'] === id)!;
    byId('collab-cancel-accept').onClick();
    expect(onAccept).toHaveBeenCalledTimes(1);
    expect(isKeptTrading(o)).toBe(false);
    byId('collab-cancel-keep').onClick();
    expect(onKeep).toHaveBeenCalledTimes(1);
    expect(isKeptTrading(o)).toBe(true);
    expect(isKeptTrading(order({ id: 73 }))).toBe(false);
    expect(renderToStaticMarkup(<CollabCancelAlert order={o} />)).toBe('');
  });

  it('this robot asked: says so, no button to withdraw (the coordinator has none)', () => {
    const html = renderToStaticMarkup(
      <CollabCancelAlert order={order({ asked_for_cancel: true })} />,
    );
    expect(html).toContain('You asked for a collaborative cancellation');
    expect(html).not.toContain('<button');
  });

  it('fiat sent: explains it can no longer be cancelled by agreement, no accept button', () => {
    keepTrading(order({ id: 1 }));
    const html = renderToStaticMarkup(
      <CollabCancelAlert order={order({ status: 10, pending_cancel: true })} />,
    );
    expect(html).toContain('can no longer be cancelled by agreement');
    expect(html).not.toContain('Accept cancellation');
  });

  it('nothing pending: nothing shown', () => {
    expect(renderToStaticMarkup(<CollabCancelAlert order={order({})} />)).toBe('');
    expect(renderToStaticMarkup(<CollabCancelAlert order={null} />)).toBe('');
  });

  it('0.9.21: the chat offers asking for it in status 9 only, or says it was asked', () => {
    expect(collabCancelAction({ status: 9 })).toBe('ask');
    expect(collabCancelAction({ status: 9, asked_for_cancel: true })).toBe('asked');
    expect(collabCancelAction({ status: 9, pending_cancel: true })).toBeNull();
    expect(collabCancelAction({ status: 10 })).toBeNull();
    expect(collabCancelAction({ status: 10, asked_for_cancel: true })).toBeNull();
    expect(collabCancelAction({ status: 8 })).toBeNull();
    expect(collabCancelAction(null)).toBeNull();
  });

  it('0.9.21: after "Confirm sent" accepting is never offered, even before the status updates', () => {
    expect(collabCancelKind({ status: 9, pending_cancel: true, is_fiat_sent: true })).toBe(
      'too_late',
    );
    expect(collabCancelAction({ status: 9, is_fiat_sent: true })).toBeNull();
    const html = renderToStaticMarkup(
      <CollabCancelAlert order={order({ pending_cancel: true, is_fiat_sent: true })} />,
    );
    expect(html).not.toContain('Accept cancellation');
  });

  it('0.9.21: keep trading comes first and accepting is not the primary action', () => {
    const el = CollabCancelAlert({ order: order({ pending_cancel: true }) });
    const props: Array<{ 'data-testid'?: string; variant?: string; color?: string }> = [];
    const walk = (n: unknown): void => {
      if (Array.isArray(n)) n.forEach(walk);
      else if (React.isValidElement(n)) {
        const p = n.props as { 'data-testid'?: string; children?: unknown };
        if (
          p['data-testid']?.startsWith('collab-cancel-') &&
          p['data-testid'] !== 'collab-cancel-alert'
        )
          props.push(p as never);
        walk(p.children);
      }
    };
    walk(el);
    expect(props.map((p) => p['data-testid'])).toEqual([
      'collab-cancel-keep',
      'collab-cancel-accept',
    ]);
    expect(props[1].variant).toBe('outlined');
    expect(props[1].color).toBe('warning');
    expect(props[0].variant).toBe('contained');
  });

  it.each([
    [true, true, 'Do NOT accept if you have already sent the payment: you would lose it.'],
    [true, false, 'Accept only if you have checked that no payment arrived.'],
    [false, true, 'If you have already sent the payment, do not cancel'],
    [false, false, 'Ask only if no payment has arrived to your account.'],
  ])('0.9.21: the dialog warns by role (peer asked %s, buyer %s)', (peer, buyer, text) => {
    const el = ConfirmCollabCancelDialog({
      open: true,
      loading: false,
      onClose: () => {},
      onCollabCancelClick: () => {},
      peerAskedCancel: peer,
      isBuyer: buyer,
    });
    const found: string[] = [];
    const walk = (n: unknown): void => {
      if (typeof n === 'string') found.push(n);
      else if (Array.isArray(n)) n.forEach(walk);
      else if (React.isValidElement(n)) walk((n.props as { children?: unknown }).children);
    };
    walk(el);
    expect(found.join(' ')).toContain(text);
  });
});
