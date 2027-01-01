/**
 * Roblosats rl31-beta19: "丰 sat" orders.
 *
 * The amount (or range) is in sats of BTC (BLAKE2b); the order's currency is what is paid in
 * exchange. The maker writes the total it wants in exchange in its own unit (Spamsats for
 * Spamcoin, else the currency), so the price per BTC is total / sats and stays the same along
 * a range; optionally the price is the market price + premium.
 *
 * Shapes: the book (Nostr and /api/book) carries amounts in the payment currency (as every
 * NIP-69 client reads them) and the sats in sats_amount / sats_min_amount / sats_max_amount;
 * the order page carries amounts in sats and exchange_amount / exchange_min_amount /
 * exchange_max_amount in the currency.
 */
import { pn } from './prettyNumbers';
import { fixedPriceOf, orderPrice } from './fixedPrice';
import currencies, { SPAMCOIN, currencyOptions, currencyLabel } from './currencies';

export const SAT_LABEL = '丰 sat';
export const SAT_SYMBOL = '丰';
/** The value the maker-form currency selector uses for "丰 sat". */
export const SAT_OPTION = -1;
const SATS_PER_COIN = 100_000_000;

/** Maker form: EUR, USD, then the others in their usual order (Spamcoin first). */
export const makerCurrencyOptions = (dict: Record<string, string>): Array<[string, string]> => {
  const all = currencyOptions(dict);
  const first = ['2', '1'].map((k) => all.find(([key]) => key === k)).filter(Boolean) as Array<
    [string, string]
  >;
  return [...first, ...all.filter(([key]) => key !== '1' && key !== '2')];
};

/** 0.9.14-beta5 (Kilombino TG 15627): the amount-unit selector, right after "丰 sat":
 * Spamsats (Spamcoin, currency 1000) first so an exact number of Spamsats is easy to find,
 * then EUR, USD and the rest. */
export const amountUnitOptions = (dict: Record<string, string>): Array<[string, string]> => {
  const all = makerCurrencyOptions(dict);
  const spam = all.filter(([key]) => Number(key) === SPAMCOIN);
  return [...spam, ...all.filter(([key]) => Number(key) !== SPAMCOIN)];
};

/** The label of an amount unit in the maker form: Spamsats for Spamcoin. */
export const amountUnitLabel = (key: string | number, code: string): string =>
  Number(key) === SPAMCOIN ? 'Spamsats' : currencyLabel(code);

/** The price per BTC an order will use: its fixed price, or the market price plus premium. */
export const orderPricePerBtc = (
  fixedPrice: number | null | undefined,
  marketPrice: number | null | undefined,
  premium: number | null | undefined,
): number | null => {
  if (fixedPrice !== null && fixedPrice !== undefined) return fixedPrice > 0 ? fixedPrice : null;
  if (!marketPrice || !(marketPrice > 0)) return null;
  const price = marketPrice * (1 + (premium ?? 0) / 100);
  return price > 0 ? price : null;
};

/** (≈ N 丰 sat) of an amount in the order's currency units (Spamcoin, not Spamsats), or null. */
export const satsEquivalent = (
  units: number | null | undefined,
  pricePerBtc: number | null,
): number | null => {
  if (!units || !(units > 0) || pricePerBtc === null || !(pricePerBtc > 0)) return null;
  return Math.round((units / pricePerBtc) * SATS_PER_COIN);
};

/** The unit people use for what is paid in exchange: Spamsats for Spamcoin, else the currency. */
export const exchangeUnit = (currency: number | null | undefined): string =>
  currency === SPAMCOIN ? 'Spamsats' : currencyLabel(currencies[String(currency ?? 1)] ?? '');

/** A total in the order's currency → as people read it (Spamsats for Spamcoin). */
export const toDisplayTotal = (units: number, currency: number | null | undefined): number =>
  currency === SPAMCOIN ? units * SATS_PER_COIN : units;

export const fromDisplayTotal = (shown: number, currency: number | null | undefined): number =>
  currency === SPAMCOIN ? shown / SATS_PER_COIN : shown;

/** Price per BTC (order's currency) from a total paid in exchange for some sats. */
export const priceFromTotal = (totalUnits: number, sats: number): number | null =>
  totalUnits > 0 && sats > 0 ? (totalUnits * SATS_PER_COIN) / sats : null;

/** What is paid in exchange for some sats at a price per BTC (order's currency). */
export const totalForSats = (sats: number, pricePerBtc: number): number =>
  (sats / SATS_PER_COIN) * pricePerBtc;

export const formatSats = (sats: number | string): string =>
  `${pn(Math.round(Number(sats)))} ${SAT_LABEL}`;

export const formatSatRange = (min: number | string, max: number | string): string =>
  `${pn(Math.round(Number(min)))}-${pn(Math.round(Number(max)))} ${SAT_LABEL}`;

/** A total in the order's currency as people read it, e.g. "50.000 Spamsats" or "12,5 EUR". */
export const formatTotal = (units: number, currency: number | null | undefined): string => {
  const shown = toDisplayTotal(units, currency);
  const rounded = currency === SPAMCOIN ? Math.round(shown) : Math.round(shown * 100) / 100;
  return `${pn(rounded)} ${exchangeUnit(currency)}`;
};

export interface SatFields {
  sats_denominated?: boolean;
  sats_amount?: number | string | null;
  sats_min_amount?: number | string | null;
  sats_max_amount?: number | string | null;
}

export const isSatOrder = (o: SatFields | null | undefined): boolean =>
  Boolean(o?.sats_denominated);

/** The sats of a book order: [one amount] or [min, max]; null if it is not a sat order. */
export const bookSats = (o: SatFields & { has_range?: boolean }): number[] | null => {
  if (!isSatOrder(o)) return null;
  const vals = o.has_range ? [o.sats_min_amount, o.sats_max_amount] : [o.sats_amount];
  const nums = vals.map((v) => Number(v ?? NaN));
  return nums.every((n) => Number.isFinite(n) && n > 0) ? nums : null;
};

/** Nostr: ["sats", <sats>] or ["sats", <min>, <max>] marks a sat order (fa = what is paid). */
export const applySatsTag = <T extends SatFields>(order: T, tag: string[]): T => {
  if (tag[0] !== 'sats' || !tag[1]) return order;
  order.sats_denominated = true;
  if (tag[2]) {
    order.sats_min_amount = tag[1];
    order.sats_max_amount = tag[2];
  } else {
    order.sats_amount = tag[1];
  }
  return order;
};

export interface BookSatOrder extends SatFields {
  has_range?: boolean;
  amount?: number | string | null;
  min_amount?: number | string | null;
  max_amount?: number | string | null;
  currency?: number | null;
  fixed_price?: number | string | null;
  premium?: number | string | null;
}

/**
 * Roblosats 0.9.2: what is paid in exchange for a "丰 sat" book order, as people read it:
 * "2,100 Spamsats" / "15 EUR" with a fixed price (the total is fixed), "≈ 2,100 Spamsats"
 * at market price + premium (the total follows the market: today's estimate, from the
 * coordinator's market price when known, else the book's own figure). Null if it is not a
 * sat order or nothing can be said.
 */
export const bookExchangeText = (o: BookSatOrder, marketPrice?: number | null): string | null => {
  const sats = bookSats(o);
  if (sats === null) return null;
  const fixed = fixedPriceOf(o) !== null;
  const price = fixed ? null : orderPrice(o, marketPrice);
  const fromBook = o.has_range ? [o.min_amount, o.max_amount] : [o.amount];
  const totals =
    price !== null && price > 0
      ? sats.map((s) => totalForSats(s, price))
      : fromBook.map((v) => Number(v ?? NaN));
  if (!totals.every((n) => Number.isFinite(n) && n > 0)) return null;
  const text =
    totals.length > 1
      ? `${formatTotal(totals[0], o.currency).split(' ')[0]}-${formatTotal(totals[1], o.currency)}`
      : formatTotal(totals[0], o.currency);
  return fixed ? text : `≈ ${text}`;
};

/**
 * 0.9.22: what a "丰 sat" order sends or receives over Lightning or on chain, from its own sats
 * (the taker's amount while taking, else the order's amount or range), never from
 * satoshis_now: a coordinator before 0.9.22 overwrote the taker's satoshis_now with the order's
 * maximum (order 75: "You send via Lightning 49,914,975 Sats" while taking 30,000,000 of
 * 5M–50M). As the coordinator charges it: the seller's escrow is the sats plus its fee, the
 * buyer's invoice the sats less its fee (and the routing budget). Null when the order has no sats.
 */
export const satOrderTradeSats = (
  order: {
    sats_denominated?: boolean;
    sats_amount?: number | null;
    sats_min_amount?: number | null;
    sats_max_amount?: number | null;
  },
  role: 'seller' | 'buyer',
  feeRate: number,
  routingBudget = 0,
): string | null => {
  if (order.sats_denominated !== true) return null;
  const net = (sats: number): number =>
    Math.round(
      role === 'seller' ? sats * (1 + feeRate) : sats * (1 - feeRate) * (1 - routingBudget),
    );
  const single = Number(order.sats_amount ?? 0);
  if (single > 0) return pn(net(single));
  const min = Number(order.sats_min_amount ?? 0);
  const max = Number(order.sats_max_amount ?? 0);
  if (max > 0) return `${pn(net(min))}-${pn(net(max))}`;
  return null;
};

/**
 * Roblosats 0.9.22: the bond shown on an order. While a robot is taking it, the bond it is asked to
 * lock (bond_satoshis); on a 丰 sat order, the bond percent of the sats it is for (sats_amount, the
 * amount being taken in a range order); otherwise of satoshis_now. Not from satoshis_now first: an
 * older coordinator sends the range maximum there to a taker.
 */
export const orderBondSats = (order: {
  bond_size?: number | string | null;
  bond_satoshis?: number | null;
  sats_denominated?: boolean;
  sats_amount?: number | null;
  satoshis_now?: number | null;
}): number | null => {
  const taking = Number(order.bond_satoshis ?? 0);
  if (taking > 0) return taking;
  const pct = Number(order.bond_size ?? 0);
  if (!(pct > 0)) return null;
  const sats =
    order.sats_denominated === true && Number(order.sats_amount ?? 0) > 0
      ? Number(order.sats_amount)
      : Number(order.satoshis_now ?? 0);
  return sats > 0 ? Math.round((sats * pct) / 100) : null;
};

/**
 * Roblosats 0.9.23 (Kilombino TG 20311): how the BTC side of an order moves: on chain (an onchain
 * escrow, escrow_type 1 / "onchain", something upstream RoboSats does not have) or over Lightning.
 */
export const btcOnchain = (order: { escrow_type?: number | string | null }): boolean =>
  order.escrow_type === 1 || order.escrow_type === 'onchain';
