import React, { useState, useMemo, useContext, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import {
  List,
  ListItem,
  Alert,
  Chip,
  ListItemText,
  ListItemIcon,
  Divider,
  Grid,
  Box,
  Collapse,
  useTheme,
  Typography,
  IconButton,
  Tooltip,
  ListItemButton,
  TextField,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  DialogContentText,
} from '@mui/material';

import Countdown, { type CountdownRenderProps, zeroPad } from 'react-countdown';
import RobotAvatar from '../../components/RobotAvatar';
import currencies from '../../utils/currencies';
import {
  AccessTime,
  PriceChange,
  Payments,
  HourglassTop,
  Map,
  Warning,
  Tag,
  Description,
  Lock,
} from '@mui/icons-material';
import {
  fiatMethods,
  PaymentStringAsIcons,
  paymentMethodNames,
  spamcoinWays,
  swapMethods,
} from '../../components/PaymentMethods';
import { CoinIcon, FlagWithProps, SendReceiveIcon } from '../Icons';
import LinearDeterminate from './LinearDeterminate';

import { pn, amountToString, computeSats, statusBadgeColor } from '../../utils';
import {
  formatSatRange,
  formatSats,
  formatTotal,
  orderBondSats,
  satOrderTradeSats,
} from '../../utils/satOrders';
import TakeButton from './TakeButton';
import { F2fMapDialog, OrderDescriptionDialog } from '../Dialogs';
import { type UseFederationStoreType, FederationContext } from '../../contexts/FederationContext';
import { GarageContext, type UseGarageStoreType } from '../../contexts/GarageContext';
import { Coordinator, type Order } from '../../models';
import CoordinatorFeeRow from '../CoordinatorFeeRow';
import { exactReceive } from './exactReceive';
import { isOnchainEscrow } from '../TradeBox/onchainEscrowSteps';
import { onchainFees } from '../../utils/escrow/fees';
import { fixedPriceOf, formatOrderPrice, isFixedPrice } from '../../utils/fixedPrice';

interface OrderDetailsProps {
  shortAlias: string;
  currentOrder: Order;
  setCurrentOrder: (currentOrder: Order) => void;
  onClickCoordinator?: () => void;
  onClickGenerateRobot?: () => Promise<void>;
}

const OrderDetails = ({
  shortAlias,
  currentOrder,
  setCurrentOrder,
  onClickCoordinator = () => null,
  onClickGenerateRobot = async () => {},
}: OrderDetailsProps): React.JSX.Element => {
  const { t } = useTranslation();
  const theme = useTheme();
  const { federation } = useContext<UseFederationStoreType>(FederationContext);
  const { garage } = useContext<UseGarageStoreType>(GarageContext);
  const [coordinator, setCoordinator] = useState<Coordinator | null>(
    federation.getCoordinator(shortAlias) ?? null,
  );
  const [currencyCode, setCurrencyCode] = useState<string | null>();
  const [openWorldmap, setOpenWorldmap] = useState<boolean>(false);
  const [openWarningDialog, setOpenWarningDialog] = useState<boolean>(false);
  const [password, setPassword] = useState<string>();
  const [openDescription, setOpenDescription] = useState<boolean>(false);

  useEffect(() => {
    setCoordinator(federation.getCoordinator(shortAlias) ?? null);
    setCurrencyCode(currencies[(currentOrder?.currency ?? 1).toString()]);
  }, [currentOrder]);

  useEffect(() => {
    if (!coordinator?.info) coordinator?.loadInfo();
  }, [coordinator?.shortAlias, coordinator?.info]);

  // 0.9.22: the coins as icons (gold ₿ for Bitcoin, black for Spamcoin; a winged bolt over
  // Lightning) on the amount, what is paid for it, and what this robot sends and receives.
  const coins = useMemo(() => {
    const order = currentOrder;
    if (order === null) return null;
    const isBuyer = (order.type === 0 && order.is_maker) || (order.type === 1 && !order.is_maker);
    const takingOnchainAsSeller =
      !isBuyer &&
      !order.is_maker &&
      order.status === 3 &&
      Boolean((order as unknown as { take_onchain?: boolean }).take_onchain);
    const btcOnchain = isOnchainEscrow(order) || takingOnchainAsSeller;
    const ways = spamcoinWays(order.payment_method);
    const spamcoin = order.currency === 1000 || ways.onchain || ways.lightning;
    const btc = (size: string): React.JSX.Element => (
      <CoinIcon coin='btc' lightning={!btcOnchain} size={size} title='Bitcoin (BTC)' />
    );
    const spam = (size: string): React.JSX.Element | null =>
      spamcoin ? (
        <span style={{ display: 'inline-flex', gap: '0.15em', verticalAlign: 'middle' }}>
          {ways.onchain || !ways.lightning ? (
            <CoinIcon coin='spamcoin' size={size} title='Spamcoin' />
          ) : null}
          {ways.lightning ? (
            <CoinIcon coin='spamcoin' lightning size={size} title='Spamcoin Lightning' />
          ) : null}
        </span>
      ) : null;
    return { isBuyer, btc, spam, btcOnchain };
  }, [currentOrder, currentOrder?.status, currentOrder?.payment_method]);

  const amountString = useMemo(() => {
    if (currentOrder === null) return;

    if (currentOrder.sats_denominated) {
      // "丰 sat" order: the amount is its sats; what is paid in exchange goes by the payment
      // method ("Paid with", 0.9.2)
      return (currentOrder.sats_amount ?? 0) > 0
        ? formatSats(currentOrder.sats_amount ?? 0)
        : formatSatRange(currentOrder.sats_min_amount ?? 0, currentOrder.sats_max_amount ?? 0);
    }

    if (currentOrder.currency === 1000) {
      // Roblosats: Spamcoin amounts read in Spamsats
      return (currentOrder.amount ?? 0) > 0 || !currentOrder.has_range
        ? formatTotal(Number(currentOrder.amount ?? 0), 1000)
        : `${formatTotal(Number(currentOrder.min_amount ?? 0), 1000).split(' ')[0]}-${formatTotal(Number(currentOrder.max_amount ?? 0), 1000)}`;
    } else {
      return (
        amountToString(
          currentOrder.amount?.toString() ?? '0',
          (currentOrder.amount ?? 0) > 0 ? false : currentOrder.has_range,
          currentOrder.min_amount ?? 0,
          currentOrder.max_amount ?? 0,
        ) + ` ${String(currencyCode ?? '')}`
      );
    }
  }, [currentOrder, currencyCode]);

  // rl31-beta19: in a "丰 sat" order what goes by the payment method is the total in exchange
  const paidString = useMemo(() => {
    if (!currentOrder?.sats_denominated) return amountString;
    if ((currentOrder.sats_amount ?? 0) > 0)
      return (currentOrder.amount ?? 0) > 0
        ? formatTotal(Number(currentOrder.amount), currentOrder.currency)
        : amountString;
    return currentOrder.max_amount > 0
      ? `${formatTotal(Number(currentOrder.min_amount), currentOrder.currency).split(' ')[0]}-${formatTotal(Number(currentOrder.max_amount), currentOrder.currency)}`
      : amountString;
  }, [currentOrder, amountString]);

  // 0.9.2: "Paid with: 2,100 Spamsats via Spamcoin Lightning" for a "丰 sat" order; "≈" while
  // the total follows the market (market price + premium, until the taker bond fixes it)
  const methodsText = (text: string | undefined): string =>
    paymentMethodNames(text)
      .map((m) => t(m))
      .join(', ') ||
    (text ?? '');
  const paidShown = useMemo(() => {
    const estimate =
      currentOrder?.sats_denominated === true &&
      !isFixedPrice(currentOrder) &&
      (currentOrder.status ?? 0) <= 3;
    return `${estimate ? '≈ ' : ''}${paidString ?? ''}`;
  }, [currentOrder, currentOrder?.status, paidString]);

  // 0.9.6: "Amount" is always the BTC (BLAKE2b) amount, in 丰 sat; what is paid for it, in the
  // order's currency (EUR, Spamsats…), goes in its own row "Fiat traded" with its method.
  const btcAmountString = useMemo(() => {
    if (currentOrder === null) return;
    if (currentOrder.sats_denominated) return amountString;
    const satsNow = Number(currentOrder.satoshis_now ?? 0);
    if (!(satsNow > 0)) return amountString;
    const estimate = !currentOrder.is_explicit && (currentOrder.status ?? 0) <= 3 ? '≈ ' : '';
    if ((currentOrder.amount ?? 0) > 0) return `${estimate}${formatSats(satsNow)}`;
    const max = Number(currentOrder.max_amount ?? 0);
    const min = Number(currentOrder.min_amount ?? 0);
    if (!(max > 0)) return amountString;
    return `${estimate}${formatSatRange((satsNow * min) / max, satsNow)}`;
  }, [currentOrder, currentOrder?.satoshis_now, currentOrder?.status, amountString]);
  const fiatTradedText = useMemo(() => {
    if (currentOrder === null) return;
    const fiat = currentOrder.sats_denominated ? paidShown : amountString;
    const methods = methodsText(currentOrder.payment_method);
    return methods ? `${fiat ?? ''} · ${methods}` : (fiat ?? '');
  }, [currentOrder, paidShown, amountString]);

  // Countdown Renderer callback with condition
  const countdownRenderer = function ({
    total,
    hours,
    minutes,
    seconds,
    completed,
  }: CountdownRenderProps): React.JSX.Element {
    if (completed) {
      // Render a completed state
      return <span> {t('The order has expired')}</span>;
    } else {
      let color = 'inherit';
      const fraction_left = total / 1000 / (currentOrder?.total_secs_exp ?? 1);
      // Make orange at 25% of time left
      if (fraction_left < 0.25) {
        color = theme.palette.warning.main;
      }
      // Make red at 10% of time left
      if (fraction_left < 0.1) {
        color = theme.palette.error.main;
      }
      // Render a countdown, bold when less than 25%
      return fraction_left < 0.25 ? (
        <a style={{ color }}>
          <b>{`${hours}h ${zeroPad(minutes)}m ${zeroPad(seconds)}s `}</b>
        </a>
      ) : (
        <a style={{ color }}>{`${hours}h ${zeroPad(minutes)}m ${zeroPad(seconds)}s `}</a>
      );
    }
  };

  const timerRenderer = function (seconds: number): React.JSX.Element {
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds - hours * 3600) / 60);
    return (
      <span>
        {hours > 0 ? `${hours}h` : ''} {minutes > 0 ? `${zeroPad(minutes)}m` : ''}{' '}
      </span>
    );
  };

  const onPasswordChange = (password: string) => {
    setPassword(password);
  };

  // Countdown Renderer callback with condition
  const countdownPenaltyRenderer = ({
    minutes,
    seconds,
    completed,
  }: {
    minutes: number;
    seconds: number;
    completed: boolean;
  }): React.JSX.Element => {
    if (completed) {
      // Render a completed state
      return <span> {t('Penalty lifted, good to go!')}</span>;
    } else {
      return (
        <span>
          {' '}
          {t('You cannot take an order yet! Wait {{timeMin}}m {{timeSec}}s', {
            timeMin: zeroPad(minutes),
            timeSec: zeroPad(seconds),
          })}{' '}
        </span>
      );
    }
  };

  const satsSummary = useMemo(() => {
    let send: string = '';
    let receive: string = '';
    let sats: string | undefined = '';
    const order = currentOrder;

    if (order === null) return {};

    const isBuyer = (order.type === 0 && order.is_maker) || (order.type === 1 && !order.is_maker);
    // Mixta D (26 nov 2026): a seller taking a Lightning order with an onchain bond will fund an
    // onchain escrow, so it already sends onchain while its take waits for confirmation.
    const takingOnchainAsSeller =
      !isBuyer &&
      !order.is_maker &&
      order.status === 3 &&
      Boolean((order as unknown as { take_onchain?: boolean }).take_onchain);
    const onchain = isOnchainEscrow(order) || takingOnchainAsSeller;
    // Onchain escrow: the coordinator fee is not taken out of the amount, it is paid apart
    // (and has a minimum): shown on its own line (onchainFeeText).
    const tradeFee = onchain
      ? 0
      : order.is_maker
        ? (coordinator?.info?.maker_fee ?? 0)
        : (coordinator?.info?.taker_fee ?? 0);
    const defaultRoutingBudget = 0.001;
    const btc_now = order.satoshis_now / 100000000;
    const rate =
      (order.amount && order.amount > 0 ? Number(order.amount) : Number(order.max_amount)) /
      btc_now;

    if (isBuyer) {
      if (order.invoice_amount) {
        sats = pn(order.invoice_amount);
      } else if (order.trade_satoshis) {
        sats = pn(order.trade_satoshis);
      } else if (satOrderTradeSats(order, 'buyer', tradeFee, defaultRoutingBudget) !== null) {
        sats = satOrderTradeSats(order, 'buyer', tradeFee, defaultRoutingBudget) ?? '';
      } else if (order.amount && order.amount > 0) {
        sats = computeSats({
          amount: order.amount,
          fee: -tradeFee,
          routingBudget: defaultRoutingBudget,
          rate,
        });
      } else {
        const min = computeSats({
          amount: Number(order.min_amount),
          fee: -tradeFee,
          routingBudget: defaultRoutingBudget,
          rate,
        });
        const max = computeSats({
          amount: Number(order.max_amount),
          fee: -tradeFee,
          routingBudget: defaultRoutingBudget,
          rate,
        });
        sats = `${String(min)}-${String(max)}`;
      }
      send = t('You send via {{method}} {{amount}}', {
        amount: paidShown,
        method: methodsText(order.payment_method),
      });
      // Roblosats: in an onchain escrow order the sats move on chain, not over Lightning.
      const exact = exactReceive(order);
      receive = exact
        ? // 0.9.14 (#34): the buyer's payout is known: its exact amount
          `${
            exact.onchain
              ? t('You receive onchain {{amount}} Sats', { amount: pn(exact.sats) })
              : t('You receive {{amount}} Sats', { amount: pn(exact.sats) })
          }${
            exact.routingBudget > 0
              ? ` ${t('(routing budget {{sats}} Sats)', { sats: pn(exact.routingBudget) })}`
              : ''
          }`
        : onchain
          ? t('You receive onchain {{amount}} Sats (Approx)', { amount: sats })
          : t('You receive {{amount}} Sats (Approx)', { amount: sats });
    } else {
      if (order.trade_satoshis) {
        sats = pn(order.trade_satoshis);
      } else if (order.escrow_satoshis) {
        sats = pn(order.escrow_satoshis);
      } else if (satOrderTradeSats(order, 'seller', tradeFee) !== null) {
        sats = satOrderTradeSats(order, 'seller', tradeFee) ?? '';
      } else if (order.amount && order.amount > 0) {
        sats = computeSats({
          amount: order.amount,
          fee: tradeFee,
          rate,
        });
      } else {
        const min = computeSats({
          amount: order.min_amount,
          fee: tradeFee,
          rate,
        });
        const max = computeSats({
          amount: order.max_amount,
          fee: tradeFee,
          rate,
        });
        sats = `${String(min)}-${String(max)}`;
      }
      send = onchain
        ? t('You send onchain {{amount}} Sats (Approx)', { amount: sats })
        : t('You send via Lightning {{amount}} Sats (Approx)', { amount: sats });
      receive = t('You receive via {{method}} {{amount}}', {
        amount: paidShown,
        method: methodsText(order.payment_method),
      });
    }

    // Roblosats: paid in Spamcoin (the SHA-256 chain's coin), show how many of its sats the fiat
    // amount is worth, so nobody has to negotiate the amount in the chat. Once the taker bond
    // locks, the coordinator fixes it (spamcoin_sats) and both sides see the same number with
    // "="; before that, or with a coordinator that does not send it, it is an estimate ("≈")
    // from the coordinator's BTCB2→BTC price (the "BTC" currency, id 1000).
    const btcRatio = Number(coordinator?.limits?.[1000]?.price ?? 0);
    // An order priced in Spamcoin itself (currency 1000) already says its Spamsats: no note
    // (26 nov 2026: "350,000 Spamsats ≈ 346,535 Spamcoin sats" said the same thing twice).
    const paidInSpamcoin =
      order.currency !== 1000 && order.payment_method.toLowerCase().includes('spamcoin');
    let note = '';
    if (paidInSpamcoin && order.spamcoin_sats != null && order.spamcoin_sats > 0) {
      note = ` = ${pn(order.spamcoin_sats)} ${t('Spamcoin sats')}`;
    } else if (paidInSpamcoin && btcRatio > 0 && rate > 0) {
      // The same rounding everywhere (17 nov 2026: the phone showed 157-315, the PC 158-315):
      // the low end down, the high end up, a single amount to the nearest sat.
      const spamSats = (fiat: number, round: (x: number) => number = Math.round): string =>
        pn(round((fiat / rate) * btcRatio * 1e8));
      const fiatAmounts =
        order.amount && order.amount > 0
          ? spamSats(Number(order.amount))
          : `${spamSats(Number(order.min_amount), Math.floor)}-${spamSats(Number(order.max_amount), Math.ceil)}`;
      note = ` ≈ ${fiatAmounts} ${t('Spamcoin sats')}`;
    }
    if (isBuyer) send += note;
    else receive += note;

    return { send, receive };
    // The order object is updated in place on each refresh, so list the fields that change
    // the text (16 nov 2026: the desktop kept "≈ 371" after the coordinator fixed "= 311").
  }, [
    currentOrder,
    currentOrder?.status,
    currentOrder?.amount,
    currentOrder?.spamcoin_sats,
    currentOrder?.trade_satoshis,
    currentOrder?.escrow_satoshis,
    amountString,
    paidString,
    paidShown,
    coordinator?.limits,
  ]);

  // rl31-beta14: the onchain coordinator fee this robot pays, as charged since beta13 (the
  // coordinator's minimum ESCROW_MIN_COORDINATOR_FEE_SATS raises small fees), before taking.
  const onchainFeeText = useMemo(() => {
    const order = currentOrder;
    const info = coordinator?.info;
    // before taking, TakeButton shows the fee for the way the robot takes it (onchain/Lightning)
    if (!order || !info || !isOnchainEscrow(order) || !order.is_participant) return '';
    const minFee =
      info.onchain_min_fee_sats ??
      garage.getSlot()?.getRobot(order.shortAlias)?.onchainEscrow?.minFeeSats ??
      0;
    const asMaker = order.is_maker;
    const feeFor = (tradeSats: number): number => {
      const f = onchainFees({
        tradeSats,
        makerFeeRate: info.maker_fee ?? 0,
        takerFeeRate: info.taker_fee ?? 0,
        makerIsSeller: order.type === 1,
        minFeeSats: minFee,
        takerLightning: Boolean(
          (order as unknown as { taker_lightning?: boolean }).taker_lightning,
        ),
      });
      return asMaker ? f.makerSats : f.takerSats;
    };
    let fee = '';
    if (order.trade_satoshis) {
      fee = pn(feeFor(order.trade_satoshis));
    } else if (order.amount && Number(order.amount) > 0) {
      fee = pn(feeFor(order.satoshis_now));
    } else if (order.max_amount && Number(order.max_amount) > 0) {
      const max = order.satoshis_now;
      const min = Math.round((max * Number(order.min_amount)) / Number(order.max_amount));
      const a = feeFor(min);
      const b = feeFor(max);
      fee = a === b ? pn(a) : `${pn(a)}-${pn(b)}`;
    } else {
      return '';
    }
    return minFee > 0
      ? t(
          'Your onchain coordinator fee: {{fee}} Sats (the order pays at least {{min}} Sats in total, shared by both traders)',
          {
            fee,
            min: pn(minFee),
          },
        )
      : t('Your onchain coordinator fee: {{fee}} Sats', { fee });
  }, [currentOrder, currentOrder?.status, currentOrder?.trade_satoshis, coordinator?.info]);

  const revesiblePaymentMethods = useMemo(() => {
    return swapMethods
      .concat(fiatMethods)
      .filter((pm) => pm.reversible)
      .map((pm) => pm.name);
  }, []);

  const orderReversiblePaymentMethods = useMemo(() => {
    return revesiblePaymentMethods.filter((pm) =>
      currentOrder.payment_method.toLowerCase().includes(pm.toLowerCase()),
    );
  }, [currentOrder]);

  return (
    <Grid container spacing={0}>
      <F2fMapDialog
        latitude={currentOrder?.latitude}
        longitude={currentOrder?.longitude}
        open={openWorldmap}
        orderType={currentOrder?.type ?? 0}
        zoom={6}
        message={t(
          'The pinned location is approximate. The exact location for the meeting place must be exchanged in the encrypted chat.',
        )}
        onClose={() => {
          setOpenWorldmap(false);
        }}
      />
      <List dense={true} style={{ width: '100%' }}>
        <ListItemButton
          onClick={() => {
            onClickCoordinator();
          }}
        >
          <Grid container direction='row' sx={{ alignItems: 'center', justifyContent: 'center' }}>
            <Grid sx={{ width: '20%' }}>
              <RobotAvatar
                shortAlias={coordinator?.federated ? coordinator.shortAlias : undefined}
                hashId={coordinator?.federated ? undefined : coordinator?.mainnet.onion}
                small={true}
                smooth={true}
                style={{
                  height: '45px',
                  width: '45px',
                }}
              />
            </Grid>
            <Grid sx={{ width: '50%' }}>
              <ListItemText primary={coordinator?.longAlias} secondary={t('Order host')} />
            </Grid>
            <ListItem style={{ width: '30%' }}>
              <ListItemIcon sx={{ minWidth: 56 }}>
                <Tag />
              </ListItemIcon>
              <ListItemText primary={currentOrder?.id} secondary={t('ID')} />
            </ListItem>
          </Grid>
        </ListItemButton>
        {coordinator != null && (
          <ListItem sx={{ justifyContent: 'center', py: 0.5 }}>
            <CoordinatorFeeRow coordinator={coordinator} t={t} fullWidth />
          </ListItem>
        )}

        {!currentOrder.bad_request && currentOrder.maker_hash_id && (
          <>
            <Divider>
              <Chip label={t('Order Details')} />
            </Divider>

            <ListItem>
              <ListItemIcon sx={{ minWidth: 56 }}>
                <div
                  style={{
                    zoom: 1.25,
                    opacity: 1,
                    MozTransform: 'scale(1.25,1.25)',
                    MozTransformOrigin: 'left center',
                  }}
                >
                  {coins?.btc('1.5em')}
                </div>
              </ListItemIcon>
              <ListItemText
                primary={btcAmountString}
                secondary={
                  // 0.9.23 (Kilombino TG 20311): how the BTC moves, in words next to the coin
                  `${
                    (currentOrder?.amount ?? 0) > 0 || currentOrder?.sats_amount
                      ? t('Amount')
                      : t('Amount Range')
                  } · ${coins?.btcOnchain ? t('BTC on-chain') : t('BTC over Lightning')}`
                }
              />
              <ListItemIcon sx={{ minWidth: 56 }}>
                <RobotAvatar
                  flipHorizontally
                  hashId={currentOrder.maker_hash_id}
                  statusColor={statusBadgeColor(currentOrder.maker_status)}
                  tooltip={t(currentOrder.maker_status ?? '')}
                />
              </ListItemIcon>
            </ListItem>

            <ListItem sx={{ paddingTop: 0 }}>
              <ListItemIcon sx={{ minWidth: 56 }}>
                <div
                  style={{
                    zoom: 1.25,
                    opacity: coins?.spam('1em') ? 1 : 0.7,
                    MozTransform: 'scale(1.25,1.25)',
                    MozTransformOrigin: 'left center',
                  }}
                >
                  {coins?.spam('1.5em') ?? (
                    <FlagWithProps code={currencyCode ?? ''} width='1.2em' height='1.2em' />
                  )}
                </div>
              </ListItemIcon>
              <ListItemText primary={fiatTradedText} secondary={t('Fiat traded')} />
            </ListItem>

            <List dense={true} sx={{ position: 'relative', bottom: '0.5em' }}>
              <ListItem>
                <ListItemIcon sx={{ position: 'relative', left: '0.3em' }}>
                  <SendReceiveIcon
                    sx={{ transform: 'scaleX(-1)', width: '0.9em', opacity: 0.9 }}
                    color='secondary'
                  />
                </ListItemIcon>
                <Typography variant='body2'>
                  {coins ? (
                    <span style={{ marginRight: '0.35em' }}>
                      {coins.isBuyer ? coins.spam('1.35em') : coins.btc('1.35em')}
                    </span>
                  ) : null}
                  {satsSummary.send}
                </Typography>
              </ListItem>

              <ListItem>
                <ListItemIcon sx={{ position: 'relative', left: '0.3em' }}>
                  <SendReceiveIcon
                    sx={{ left: '0.1em', width: '0.9em', opacity: 0.9 }}
                    color='primary'
                  />
                </ListItemIcon>
                <Typography variant='body2'>
                  {coins ? (
                    <span style={{ marginRight: '0.35em' }}>
                      {coins.isBuyer ? coins.btc('1.35em') : coins.spam('1.35em')}
                    </span>
                  ) : null}
                  {satsSummary.receive}
                </Typography>
              </ListItem>
              {onchainFeeText ? (
                <ListItem>
                  <Typography variant='caption' color='text.secondary' sx={{ pl: 1 }}>
                    {onchainFeeText}
                  </Typography>
                </ListItem>
              ) : null}
            </List>

            <Divider />

            <ListItem sx={{ paddingBottom: 0 }}>
              <ListItemIcon sx={{ minWidth: 56 }}>
                <Payments />
              </ListItemIcon>
              <ListItemText
                onClick={() =>
                  orderReversiblePaymentMethods.length > 0 && setOpenWarningDialog(true)
                }
                primary={
                  <PaymentStringAsIcons
                    size={1.86 * theme.typography.fontSize}
                    othersText={t('Others')}
                    verbose={true}
                    text={currentOrder?.payment_method}
                  />
                }
              />
              {currentOrder?.payment_method.includes('Cash F2F') && (
                <ListItemIcon sx={{ minWidth: 56 }}>
                  <Tooltip enterTouchDelay={0} title={t('F2F location')}>
                    <div>
                      <IconButton
                        onClick={() => {
                          setOpenWorldmap(true);
                        }}
                      >
                        <Map />
                      </IconButton>
                    </div>
                  </Tooltip>
                </ListItemIcon>
              )}
              {currentOrder.description && currentOrder.description !== '' && (
                <ListItemIcon sx={{ minWidth: 56 }}>
                  <IconButton
                    onClick={() => {
                      setOpenDescription(true);
                    }}
                  >
                    <Description />
                  </IconButton>
                </ListItemIcon>
              )}
              {orderReversiblePaymentMethods.length > 0 && (
                <ListItemIcon sx={{ minWidth: 56 }}>
                  <IconButton
                    onClick={() => {
                      setOpenWarningDialog(true);
                    }}
                  >
                    <Warning color='warning' />
                  </IconButton>
                </ListItemIcon>
              )}
            </ListItem>
            <ListItem sx={{ paddingTop: 0 }}>
              <ListItemIcon />
              <ListItemText sx={{ marginTop: 0 }} secondary={t('Accepted payment methods')} />
            </ListItem>

            <Divider />

            {/* If there is live Price and Premium data, show it. Otherwise show the order maker settings */}
            <ListItem>
              <ListItemIcon sx={{ minWidth: 56 }}>
                <PriceChange />
              </ListItemIcon>

              {isFixedPrice(currentOrder) ? (
                // Roblosats rl31-beta17: the maker's own price; vs market only as information
                <ListItemText
                  primary={
                    <span
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: '0.5em',
                        flexWrap: 'wrap',
                      }}
                    >
                      {formatOrderPrice(fixedPriceOf(currentOrder) ?? 0, currentOrder?.currency)}
                      <Chip
                        size='small'
                        color='secondary'
                        variant='outlined'
                        label={t('Fixed price')}
                      />
                    </span>
                  }
                  secondary={
                    currentOrder?.premium_now !== undefined && currentOrder?.premium_now !== null
                      ? t('Fixed price - {{premium}}% vs market price', {
                          premium: `${Number(currentOrder.premium_now) > 0 ? '+' : ''}${currentOrder.premium_now}`,
                        })
                      : t('Fixed price - no market price to compare')
                  }
                />
              ) : null}

              {!isFixedPrice(currentOrder) && currentOrder?.price_now !== undefined ? (
                <ListItemText
                  primary={
                    currentOrder?.currency === 1000
                      ? `${formatOrderPrice(Number(currentOrder?.price_now), currentOrder?.currency)} - ${t('Premium')}: ${currentOrder?.premium_now}%`
                      : t('{{price}} {{currencyCode}}/BTC - Premium: {{premium}}%', {
                          price: pn(currentOrder?.price_now),
                          currencyCode,
                          premium: currentOrder?.premium_now,
                        })
                  }
                  secondary={t('Price and Premium')}
                />
              ) : null}

              {!isFixedPrice(currentOrder) &&
              currentOrder?.price_now === undefined &&
              currentOrder?.is_explicit ? (
                <ListItemText
                  primary={pn(currentOrder?.satoshis)}
                  secondary={t('Amount of Satoshis')}
                />
              ) : null}

              {!isFixedPrice(currentOrder) &&
              currentOrder?.price_now === undefined &&
              !currentOrder?.is_explicit ? (
                <ListItemText
                  primary={`${parseFloat(Number(currentOrder?.premium).toFixed(2))}%`}
                  secondary={t('Premium over market price')}
                />
              ) : null}
            </ListItem>

            {/* Roblosats 26 nov 2026: the maker's bond, worked out at creation (percent of the sats then) */}
            {Number(currentOrder?.bond_size) > 0 ? (
              <>
                <Divider />
                <ListItem>
                  <ListItemIcon sx={{ minWidth: 56 }}>
                    <Lock />
                  </ListItemIcon>
                  <ListItemText
                    primary={`${parseFloat(Number(currentOrder?.bond_size).toFixed(2))}%${
                      orderBondSats(currentOrder ?? {}) !== null
                        ? ` · ≈ ${pn(orderBondSats(currentOrder ?? {}) ?? 0)} 丰 sat`
                        : ''
                    }`}
                    secondary={t('Bond (maker and taker each lock it)')}
                  />
                </ListItem>
              </>
            ) : null}

            {/* if order is in a status that does not expire, do not show countdown */}
            <Collapse in={![4, 5, 12, 13, 14, 15, 16, 17, 18].includes(currentOrder?.status ?? 0)}>
              <Divider />
              <Grid
                container
                direction='row'
                sx={{ alignItems: 'center', justifyContent: 'center' }}
              >
                <ListItem style={{ width: '60%' }}>
                  <ListItemIcon sx={{ minWidth: 56 }}>
                    <AccessTime />
                  </ListItemIcon>
                  <ListItemText secondary={t('Expires in')}>
                    <Countdown
                      date={new Date(currentOrder?.expires_at ?? '')}
                      renderer={countdownRenderer}
                    />
                  </ListItemText>
                </ListItem>

                <ListItem style={{ width: '40%' }}>
                  <ListItemIcon sx={{ minWidth: 56 }}>
                    <HourglassTop />
                  </ListItemIcon>
                  <ListItemText
                    primary={timerRenderer(currentOrder?.escrow_duration)}
                    secondary={t('Deposit')}
                  />
                </ListItem>
              </Grid>
              <LinearDeterminate
                totalSecsExp={currentOrder?.total_secs_exp ?? 0}
                expiresAt={String(currentOrder?.expires_at ?? '')}
              />
            </Collapse>
          </>
        )}
      </List>

      {/* If the user has a penalty/limit */}
      {currentOrder?.penalty !== undefined ? (
        <Grid sx={{ marginBottom: 1, width: '100%', padding: '0 16px' }}>
          <Alert severity='warning' sx={{ borderRadius: '0' }}>
            <Countdown
              date={new Date(currentOrder?.penalty ?? '')}
              renderer={countdownPenaltyRenderer}
            />
          </Alert>
        </Grid>
      ) : (
        <></>
      )}

      {!currentOrder?.is_participant && currentOrder?.has_password && (
        <Grid style={{ width: '100%', padding: '0 16px' }}>
          <TextField
            fullWidth
            label={`${t('Password')}`}
            type='password'
            value={password}
            style={{ marginBottom: 8 }}
            slotProps={{
              htmlInput: {
                style: {
                  textAlign: 'center',
                  backgroundColor: theme.palette.background.paper,
                  borderRadius: 4,
                },
              },
            }}
            onChange={(e) => onPasswordChange(e.target.value)}
          />
        </Grid>
      )}

      {!currentOrder?.is_participant ? (
        <Grid style={{ width: '100%', padding: '8px' }}>
          <TakeButton
            password={password}
            currentOrder={currentOrder}
            setCurrentOrder={setCurrentOrder}
            info={coordinator?.info}
            onClickGenerateRobot={onClickGenerateRobot}
          />
        </Grid>
      ) : (
        <></>
      )}

      <OrderDescriptionDialog
        open={openDescription}
        onClose={() => setOpenDescription(false)}
        onClickBack={() => setOpenDescription(false)}
        order={currentOrder}
      />

      <Dialog
        open={openWarningDialog}
        onClose={() => {
          setOpenWarningDialog(false);
        }}
      >
        <DialogTitle>{t('Reversible payments')}</DialogTitle>
        <DialogContent>
          <DialogContentText component='div'>
            <Typography variant='body1' gutterBottom>
              {t(
                'This order offers one or multiple payment methods that the community has consistently reported as reverting their transactions.',
              )}
            </Typography>
          </DialogContentText>
          <DialogContentText
            component='div'
            sx={{ mt: 2 }}
            style={{ display: 'flex', justifyContent: 'space-around' }}
          >
            <PaymentStringAsIcons
              size={2.5 * theme.typography.fontSize}
              othersText={t('Others')}
              verbose={true}
              text={orderReversiblePaymentMethods.join(' ')}
              style={{ width: '30%' }}
            />
          </DialogContentText>
          <DialogContentText component='div'>
            <Box component='ul' sx={{ mt: 1, pl: 2 }}>
              <Typography component='li' variant='body2' sx={{ fontWeight: 'bold' }}>
                {t(
                  'If you receive a fiat transaction, it can be unilatery reverted up to 80 days after the trade has been completed.',
                )}
              </Typography>
              <Typography component='li' variant='body2'>
                {t('Robosats and their coordinators have no control over the fiat system.')}
              </Typography>
              <Typography component='li' variant='body2'>
                {t(
                  'Scammers can exploit this vulnerability in the fiat system to take away both your bitcoin and your fiat.',
                )}
              </Typography>
            </Box>
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button
            onClick={() => {
              setOpenWarningDialog(false);
            }}
          >
            {t('Acknowledged')}
          </Button>
        </DialogActions>
      </Dialog>
    </Grid>
  );
};

export default OrderDetails;
