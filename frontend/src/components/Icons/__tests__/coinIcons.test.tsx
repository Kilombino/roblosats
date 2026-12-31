import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import CoinIcon, { COIN_ICONS, coinIconUri } from '../CoinIcon';
import { fiatMethods, swapMethods, spamcoinWays } from '../../PaymentMethods/MethodList';

// 0.9.22: gold ₿ for Bitcoin, black for Spamcoin, a winged bolt badge over Lightning.
describe('coin icons', () => {
  it('four SVG icons, each its own', () => {
    expect(Object.keys(COIN_ICONS).sort()).toEqual([
      'btc-lightning',
      'btc-onchain',
      'spamcoin-lightning',
      'spamcoin-onchain',
    ]);
    const uris = Object.values(COIN_ICONS);
    uris.forEach((u) => expect(u.startsWith('data:image/webp;base64,')).toBe(true));
    expect(new Set(uris).size).toBe(4);
    // small: a few KB each
    uris.forEach((u) => expect(u.length).toBeLessThan(10_000));
  });

  it('picks the coin and the way', () => {
    expect(coinIconUri('btc', true)).toBe(COIN_ICONS['btc-lightning']);
    expect(coinIconUri('spamcoin', false)).toBe(COIN_ICONS['spamcoin-onchain']);
    const html = renderToStaticMarkup(<CoinIcon coin='spamcoin' lightning size={16} />);
    expect(html).toContain('data-testid="coin-spamcoin-lightning"');
    expect(html).toContain('width:16px');
    expect(html).toContain('type="image/webp"');
    expect(html).toContain('data:image/png;base64,');
  });

  it('the payment methods use them', () => {
    const icon = (name: string): string | undefined =>
      [...fiatMethods, ...swapMethods].find((m) => m.name === name)?.icon;
    expect(icon('Spamcoin On-Chain')).toBe('spamcoin');
    expect(icon('Spamcoin Lightning')).toBe('spamcoinln');
    expect(icon('On-Chain BTC')).toBe('onchain');
  });

  it("an order's Spamcoin ways", () => {
    expect(spamcoinWays('Spamcoin Lightning')).toEqual({ onchain: false, lightning: true });
    expect(spamcoinWays('Spamcoin Lightning Spamcoin On-Chain')).toEqual({
      onchain: true,
      lightning: true,
    });
    expect(spamcoinWays('SEPA Bizum')).toEqual({ onchain: false, lightning: false });
    expect(spamcoinWays(null)).toEqual({ onchain: false, lightning: false });
  });
});
