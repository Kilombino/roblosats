import Order from '../Order.model';

// 0.9.23 (Kilobot order 75): after the take, a Spamcoin "丰 sat" order pays what was fixed then
// (spamcoin_sats), not exchange_amount at the market price of each read.
describe('a Spamcoin sat order after the take', () => {
  const page = {
    id: 75,
    currency: 1000,
    type: 0,
    sats_denominated: true,
    has_range: true,
    amount: '45000000',
    min_amount: '5000000',
    max_amount: '50000000',
    exchange_min_amount: '0.0001767',
    exchange_max_amount: '0.001767',
  };

  it('uses the agreed Spamsats once the contract is formed', () => {
    const o = new Order({ id: 75 });
    o.update({ ...page, status: 10, exchange_amount: '0.00161682', spamcoin_sats: 172085 });
    expect(o.amount).toBeCloseTo(0.00172085, 10);
    expect(o.sats_amount).toBe(45000000);
  });

  it('follows the market before it, and without spamcoin_sats', () => {
    const before = new Order({ id: 75 });
    before.update({ ...page, status: 3, exchange_amount: '0.00161682', spamcoin_sats: 172085 });
    expect(before.amount).toBeCloseTo(0.00161682, 10);
    const old = new Order({ id: 75 });
    old.update({ ...page, status: 10, exchange_amount: '0.00161682' });
    expect(old.amount).toBeCloseTo(0.00161682, 10);
  });

  it('leaves an order in another currency paid in Spamcoin alone', () => {
    const o = new Order({ id: 9 });
    o.update({ ...page, currency: 2, status: 10, exchange_amount: '40', spamcoin_sats: 172085 });
    expect(o.amount).toBe(40);
  });
});
