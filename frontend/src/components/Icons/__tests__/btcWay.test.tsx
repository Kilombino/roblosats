import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import BtcWay from '../BtcWay';
import { btcOnchain } from '../../../utils/satOrders';

jest.mock('react-i18next', () => ({ useTranslation: () => ({ t: (s: string) => s }) }));

// 0.9.23 (Kilombino TG 20311): Lightning or on-chain, everywhere the order shows
describe('the BTC way of an order', () => {
  it('reads escrow_type as the coordinator sends it (book: 1, order page: "onchain")', () => {
    expect(btcOnchain({ escrow_type: 1 })).toBe(true);
    expect(btcOnchain({ escrow_type: 'onchain' })).toBe(true);
    expect(btcOnchain({ escrow_type: 0 })).toBe(false);
    expect(btcOnchain({ escrow_type: 'lightning' })).toBe(false);
    expect(btcOnchain({})).toBe(false);
  });

  it('says it with the coin and in words', () => {
    const ln = renderToStaticMarkup(<BtcWay onchain={false} />);
    expect(ln).toContain('BTC over Lightning');
    expect(ln).toContain('data-testid="coin-btc-lightning"');
    const oc = renderToStaticMarkup(<BtcWay onchain />);
    expect(oc).toContain('BTC on-chain');
    expect(oc).toContain('data-testid="coin-btc-onchain"');
  });
});
