import { orderBondSats } from '../satOrders';

describe('orderBondSats', () => {
  it('a taker of a range order sees the bond it is asked to lock', () => {
    expect(
      orderBondSats({
        bond_size: 4,
        bond_satoshis: 12_000,
        sats_denominated: true,
        sats_amount: 300_000,
        satoshis_now: 1_000_000,
      }),
    ).toBe(12_000);
  });
  it('a 丰 sat order: percent of the sats being taken, not of satoshis_now (the range maximum)', () => {
    expect(
      orderBondSats({
        bond_size: 4,
        sats_denominated: true,
        sats_amount: 300_000,
        satoshis_now: 1_000_000,
      }),
    ).toBe(12_000);
  });
  it('otherwise percent of satoshis_now; nothing without a bond or sats', () => {
    expect(orderBondSats({ bond_size: 3, satoshis_now: 500_000 })).toBe(15_000);
    expect(orderBondSats({ bond_size: 0, satoshis_now: 500_000 })).toBeNull();
    expect(orderBondSats({ bond_size: 3 })).toBeNull();
  });
});
