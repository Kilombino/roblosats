import { satOrderTradeSats } from '../satOrders';

// 0.9.22 (Kilobot order 75): a range "丰 sat" order 5M–50M taken for 30M showed
// "You send via Lightning 49,914,975 Sats" (the maximum, from satoshis_now) instead of 30M + fee.
describe('what a sat order sends or receives', () => {
  const fee = 0.0017;
  const taking = {
    sats_denominated: true,
    sats_amount: 30_000_000,
    sats_min_amount: 5_000_000,
    sats_max_amount: 50_000_000,
  };

  it('while taking a range: the amount taken, not the maximum', () => {
    // the seller's escrow: the sats plus its fee (as the coordinator charges it)
    expect(satOrderTradeSats(taking, 'seller', fee)).toBe('30,051,000');
    // the buyer's invoice: the sats less its fee and the routing budget
    expect(satOrderTradeSats(taking, 'buyer', fee, 0.001)).toBe('29,919,051');
  });

  it('an order with one amount, and a range before anyone takes it', () => {
    expect(
      satOrderTradeSats({ sats_denominated: true, sats_amount: 1_000_000 }, 'buyer', 0.001),
    ).toBe('999,000');
    expect(
      satOrderTradeSats(
        {
          sats_denominated: true,
          sats_amount: null,
          sats_min_amount: 100_000,
          sats_max_amount: 200_000,
        },
        'seller',
        0,
      ),
    ).toBe('100,000-200,000');
  });

  it('not a sat order, or no sats: nothing (the old way applies)', () => {
    expect(
      satOrderTradeSats({ sats_denominated: false, sats_amount: 5 }, 'seller', fee),
    ).toBeNull();
    expect(satOrderTradeSats({ sats_denominated: true }, 'buyer', fee)).toBeNull();
  });
});
