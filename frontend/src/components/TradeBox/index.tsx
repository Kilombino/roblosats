import React, { useState, useEffect, useContext } from 'react';
import { Box, Divider, Grid } from '@mui/material';
import { getWebln, pn } from '../../utils';
import {
  ConfirmCancelDialog,
  ConfirmCollabCancelDialog,
  ConfirmDisputeDialog,
  ConfirmFiatSentDialog,
  ConfirmUndoFiatSentDialog,
  ConfirmFiatReceivedDialog,
} from './Dialogs';

import Title from './Title';
import {
  LockInvoicePrompt,
  TakerFoundPrompt,
  PublicWaitPrompt,
  PausedPrompt,
  ExpiredPrompt,
  PayoutPrompt,
  PayoutWaitPrompt,
  EscrowWaitPrompt,
  ChatPrompt,
  DisputePrompt,
  DisputeWaitPeerPrompt,
  DisputeWaitResolutionPrompt,
  SendingSatsPrompt,
  SuccessfulPrompt,
  RoutingFailedPrompt,
  DisputeWinnerPrompt,
  DisputeLoserPrompt,
} from './Prompts';
import BondStatus from './BondStatus';
import CancelButton from './CancelButton';
import { defaultLightning, type LightningForm, defaultOnchain, type OnchainForm } from './Forms';

import { rememberMyAddress } from '../../utils/myAddresses';
import { type Order } from '../../models';
import { type EncryptedChatMessage } from './EncryptedChat';
import CollabCancelAlert from './CollabCancelAlert';
import { isKeptTrading } from '../../utils/collabCancel';
import ActionNeededBanner from './ActionNeededBanner';
import { type ActionOrder } from '../../utils/actionNeeded';
import FinalSummary, { type FinalSummaryData } from '../FinalSummary';
import { Bolt } from '@mui/icons-material';
import { BtcWay } from '../Icons';
import { signCleartextMessage } from '../../pgp';
import OnchainEscrowPrompt, { LostTakePrompt, type EscrowAction } from './Prompts/OnchainEscrow';
import BondLeftoverBox, { hasBondLeftover } from './Prompts/BondLeftover';
import {
  hybridBondStep,
  isOnchainEscrow,
  lnOnchainTakeStep,
  onchainEscrowStep,
  onchainEscrowTitle,
} from './onchainEscrowSteps';
import { type UseGarageStoreType, GarageContext } from '../../contexts/GarageContext';
import { type UseAppStoreType, AppContext } from '../../contexts/AppContext';
import { FederationContext, type UseFederationStoreType } from '../../contexts/FederationContext';
import { useNavigate } from 'react-router-dom';
import { DisputeForm, defaultDispute } from './Prompts/Dispute';
import { AttachChatPrompt } from './Prompts/AttachChat';

interface loadingButtonsProps {
  cancel: boolean;
  fiatSent: boolean;
  fiatReceived: boolean;
  undoFiatSent: boolean;
  submitInvoice: boolean;
  submitAddress: boolean;
  openDispute: boolean;
  pauseOrder: boolean;
  renewOrder: boolean;
}

const noLoadingButtons: loadingButtonsProps = {
  cancel: false,
  fiatSent: false,
  fiatReceived: false,
  undoFiatSent: false,
  submitInvoice: false,
  submitAddress: false,
  openDispute: false,
  pauseOrder: false,
  renewOrder: false,
};

interface OpenDialogProps {
  confirmCancel: boolean;
  confirmCollabCancel: boolean;
  confirmFiatSent: boolean;
  confirmUndoFiatSent: boolean;
  confirmFiatReceived: boolean;
  confirmDispute: boolean;
  webln: boolean;
}

const closeAll: OpenDialogProps = {
  confirmCancel: false,
  confirmCollabCancel: false,
  confirmFiatSent: false,
  confirmUndoFiatSent: false,
  confirmFiatReceived: false,
  confirmDispute: false,
  webln: false,
};

interface TradeBoxProps {
  currentOrder: Order;
}

interface Contract {
  title: string;
  titleVariables: object;
  titleColor: string;
  prompt: () => React.JSX.Element;
  bondStatus: 'hide' | 'locked' | 'unlocked' | 'settled';
  titleIcon: () => React.JSX.Element;
}

export interface SubmitActionProps {
  action:
    | 'cancel'
    | 'dispute'
    | 'pause'
    | 'confirm'
    | 'undo_confirm'
    | 'update_invoice'
    | 'update_address'
    | 'submit_statement'
    | 'attach_chat'
    | 'rate_platform'
    | EscrowAction;
  escrow?: object;
  invoice?: string;
  routing_budget_ppm?: number;
  address?: string;
  mining_fee_rate?: number;
  statement?: string;
  chat_log?: string;
  rating?: number;
  cancel_status?: number;
}

/** 0.9.23: the order's BTC moves on chain (an onchain escrow, or a seller taking with an onchain bond). */
const btcWayOnchain = (order: Order): boolean =>
  isOnchainEscrow(order) ||
  (order.status === 3 &&
    !order.is_maker &&
    Boolean((order as unknown as { take_onchain?: boolean }).take_onchain));

const TradeBox = ({ currentOrder }: TradeBoxProps): React.JSX.Element => {
  const { garage } = useContext<UseGarageStoreType>(GarageContext);
  const { settings, navigateToPage, slotUpdatedAt } = useContext<UseAppStoreType>(AppContext);
  const { federation } = useContext<UseFederationStoreType>(FederationContext);
  const navigate = useNavigate();

  const [badRequest, setBadRequest] = useState<string | null>(null);

  // Buttons and Dialogs
  const [loadingButtons, setLoadingButtons] = useState<loadingButtonsProps>(noLoadingButtons);
  const [open, setOpen] = useState<OpenDialogProps>(closeAll);
  // 0.9.20: "Keep trading" in the collaborative cancel alert re-renders the banner below
  const [, setKeptTradingAt] = useState<number>(0);
  const [lastOrderStatus, setLastOrderStatus] = useState<number>(-1);

  // Forms
  const [onchain, setOnchain] = useState<OnchainForm>(defaultOnchain);
  const [lightning, setLightning] = useState<LightningForm>(defaultLightning);
  const [dispute, setDispute] = useState<DisputeForm>(defaultDispute);

  // Chat
  const [messages, setMessages] = useState<EncryptedChatMessage[]>([]);

  const renewOrder = function (password?: string): void {
    const slot = garage.getSlot();
    const newOrder = currentOrder;
    if (newOrder && slot) {
      if (garage.garageKey && !slot.isReusable()) {
        setBadRequest(
          slot.activeOrder
            ? 'This robot already has an active order. Navigate to a new account to create another order.'
            : 'This robot was involved in a trade. Please navigate to a new account to create orders.',
        );
        setLoadingButtons(noLoadingButtons);
        return;
      }

      setBadRequest(null);

      const orderAttributes = {
        type: newOrder.type,
        currency: newOrder.currency,
        // rl31-beta19: a "丰 sat" order renews with its sats
        amount: newOrder.has_range
          ? null
          : newOrder.sats_denominated
            ? newOrder.sats_amount
            : newOrder.amount,
        has_range: newOrder.has_range,
        min_amount: newOrder.sats_denominated ? newOrder.sats_min_amount : newOrder.min_amount,
        max_amount: newOrder.sats_denominated ? newOrder.sats_max_amount : newOrder.max_amount,
        sats_denominated: newOrder.sats_denominated,
        payment_method: newOrder.payment_method,
        is_explicit: newOrder.is_explicit,
        premium: newOrder.is_explicit ? null : newOrder.premium,
        satoshis: newOrder.is_explicit ? newOrder.satoshis : null,
        fixed_price: newOrder.fixed_price ?? null,
        public_duration: newOrder.public_duration,
        escrow_duration: newOrder.escrow_duration,
        bond_size: newOrder.bond_size,
        latitude: newOrder.latitude,
        longitude: newOrder.longitude,
        shortAlias: newOrder.shortAlias,
        description: newOrder.description,
        password: password && password !== '' ? password : undefined,
      };

      void garage
        .makeOrderWithRecovery(federation, orderAttributes)
        .then((order: Order) => {
          if (order?.id) {
            setBadRequest(null);
            navigateToPage(`order/${String(order?.shortAlias)}/${String(order.id)}`, navigate);
          } else if (order?.bad_request) {
            setBadRequest(order?.bad_request);
            currentOrder.bad_request = order.bad_request;
            slot.updateSlotFromOrder(currentOrder);
          }
          setLoadingButtons(noLoadingButtons);
        })
        .catch(() => {
          setLoadingButtons(noLoadingButtons);
        });
    }
  };

  const submitAction = function ({
    action,
    invoice,
    routing_budget_ppm,
    address,
    mining_fee_rate,
    statement,
    chat_log,
    rating,
    cancel_status,
    escrow,
  }: SubmitActionProps): void {
    const slot = garage.getSlot();

    if (slot && currentOrder) {
      // submitAction updates currentOrder in place, and currentOrder is usually
      // the slot's activeOrder, so updateSlotFromOrder sees no status change and
      // the trade box would keep showing the step the action just left.
      const previousStatus = currentOrder.status;
      currentOrder
        .submitAction(federation, slot, {
          action,
          invoice,
          routing_budget_ppm,
          address,
          mining_fee_rate,
          statement,
          chat_log,
          rating,
          cancel_status,
          escrow,
        })
        .then((data: Order) => {
          setOpen(closeAll);
          setLoadingButtons({ ...noLoadingButtons });
          if (data.bad_address && data.bad_address !== '') {
            setOnchain({ ...onchain, badAddress: data.bad_address });
          } else if (data.bad_invoice && data.bad_invoice !== '') {
            setLightning({ ...lightning, badInvoice: data.bad_invoice });
          } else if (data.bad_statement && data.bad_statement !== '') {
            setDispute({ ...dispute, badStatement: data.bad_statement });
          }
          slot.updateSlotFromOrder(data);
          if (slot.activeOrder && data.status !== previousStatus) slot.onSlotUpdate();
        })
        .catch(() => {
          setOpen(closeAll);
          setLoadingButtons({ ...noLoadingButtons });
        });
    }
  };

  const cancel = function (): void {
    const order = garage.getSlot()?.activeOrder;
    const noConfirmation = Boolean(order?.is_maker && [0, 1, 2, 3].includes(order?.status));

    setLoadingButtons({ ...noLoadingButtons, cancel: true });
    submitAction({
      action: 'cancel',
      cancel_status: noConfirmation ? order?.status : undefined,
    });
  };

  const openDispute = function (): void {
    setLoadingButtons({ ...noLoadingButtons, openDispute: true });
    submitAction({ action: 'dispute' });
  };

  const confirmFiatReceived = function (): void {
    setLoadingButtons({ ...noLoadingButtons, fiatReceived: true });
    submitAction({ action: 'confirm' });
  };

  const confirmFiatSent = function (): void {
    setLoadingButtons({ ...noLoadingButtons, fiatSent: true });
    submitAction({ action: 'confirm' });
  };

  const confirmUndoFiatSent = function (): void {
    setLoadingButtons({ ...noLoadingButtons, undoFiatSent: true });
    submitAction({ action: 'undo_confirm' });
  };

  const updateInvoice = function (invoice: string): void {
    const slot = garage.getSlot();
    const robot = slot?.getRobot();

    if (robot?.encPrivKey != null && slot?.token != null) {
      setLoadingButtons({ ...noLoadingButtons, submitInvoice: true });
      void signCleartextMessage(invoice, robot.encPrivKey, slot.token).then((signedInvoice) => {
        submitAction({
          action: 'update_invoice',
          invoice: signedInvoice,
          routing_budget_ppm: lightning.routingBudgetPPM,
        });
      });
    }
  };

  // 0.9.10: the form passes the address it checked and the user confirmed (the state may not
  // have it yet: setOnchain and this call happen in the same click)
  const updateAddress = function (checked?: string): void {
    const slot = garage.getSlot();
    const robot = slot?.getRobot();
    const address = checked ?? onchain.address;

    if (robot?.encPrivKey != null && slot?.token != null) {
      setLoadingButtons({ ...noLoadingButtons, submitAddress: true });
      void rememberMyAddress(address); // 0.9.7: also where a free bond may go back
      void signCleartextMessage(address, robot.encPrivKey, slot.token).then((signedAddress) => {
        submitAction({
          action: 'update_address',
          address: signedAddress,
          mining_fee_rate: onchain.miningFee ?? undefined,
        });
      });
    }
  };

  const pauseOrder = function (): void {
    setLoadingButtons({ ...noLoadingButtons, pauseOrder: true });
    submitAction({ action: 'pause' });
  };

  const rateUserPlatform = function (rating: number): void {
    submitAction({ action: 'rate_platform', rating });
  };

  const handleWebln = async (order: Order): Promise<void> => {
    const webln = await getWebln().catch(() => {
      console.log('WebLN not available');
    });
    // If Webln implements locked payments compatibility, this logic might be simplier
    if (webln === undefined) {
      console.log('WebLN dialog will not be shown');
    } else if (order.is_maker && order.status === 0) {
      webln.sendPaymentAsync(order.bond_invoice ?? '');
      setOpen({ ...open, webln: true });
    } else if (order.is_taker && order.status === 3) {
      webln.sendPaymentAsync(order.bond_invoice ?? '');
      setOpen({ ...open, webln: true });
    } else if (order.is_seller && (order.status === 6 || order.status === 7)) {
      webln.sendPaymentAsync(order.escrow_invoice ?? '');
      setOpen({ ...open, webln: true });
    } else if (order.is_buyer && (order.status === 6 || order.status === 8)) {
      setOpen({ ...open, webln: true });
      webln
        .makeInvoice(lightning.amount)
        .then((invoice: object) => {
          if (invoice !== undefined) {
            updateInvoice((invoice as { paymentRequest: string }).paymentRequest);
            setOpen(closeAll);
          }
        })
        .catch(() => {
          setOpen(closeAll);
        });
    }
  };

  // Effect on Order Status change (used for WebLN)
  useEffect(() => {
    if (currentOrder && currentOrder?.status !== lastOrderStatus) {
      setLastOrderStatus(currentOrder.status);
      void handleWebln(currentOrder);
    }
  }, [slotUpdatedAt]);

  const escrowAction = function (action: EscrowAction, data: object, signedAddress?: string): void {
    submitAction({ action, escrow: data, address: signedAddress });
  };

  const signAddress = function (address: string, then: (signed: string) => void): void {
    const slot = garage.getSlot();
    const robot = slot?.getRobot();
    if (robot?.encPrivKey != null && slot?.token != null) {
      void signCleartextMessage(address, robot.encPrivKey, slot.token).then(then);
    }
  };

  const statusToContract = function (): Contract {
    const order = currentOrder;

    const baseContract: Contract = {
      title: 'Unknown Order Status',
      titleVariables: {},
      titleColor: 'primary',
      prompt: () => <span>Wops!</span>,
      bondStatus: 'hide',
      titleIcon: () => <></>,
    };

    if (!currentOrder) return baseContract;

    const status = order.status;
    const isBuyer = order.is_buyer;
    const isMaker = order.is_maker;
    const hyb = order as unknown as {
      hybrid_onchain_maker_bond?: boolean;
      hybrid_onchain_taker_bond?: boolean;
    };
    const onchainBondHeld =
      (Boolean(hyb.hybrid_onchain_maker_bond) && isMaker) ||
      (Boolean(hyb.hybrid_onchain_taker_bond) && !isMaker);

    // 0.9.8: another taker locked first (or this take expired): only our bond is left here
    if (order.lost_take) {
      baseContract.title = order.lost_take_taken
        ? 'Another robot took this order first'
        : 'Your take of this order is over';
      baseContract.titleColor = 'warning';
      baseContract.bondStatus = 'hide';
      baseContract.prompt = () => (
        <LostTakePrompt
          order={order}
          token={garage.getSlot()?.token ?? undefined}
          onAction={escrowAction}
          onSignedAddress={signAddress}
        />
      );
      return baseContract;
    }

    if (
      (isOnchainEscrow(order) && onchainEscrowStep(order)) ||
      hybridBondStep(order) ||
      lnOnchainTakeStep(order)
    ) {
      baseContract.title = onchainEscrowTitle(order);
      baseContract.titleColor = 'warning';
      baseContract.bondStatus = 'hide';
      baseContract.prompt = () => (
        <OnchainEscrowPrompt
          order={order}
          token={garage.getSlot()?.token ?? undefined}
          onAction={escrowAction}
          onSignedAddress={signAddress}
        />
      );
      return baseContract;
    }

    switch (status) {
      // 0: 'Waiting for maker bond'
      case 0:
        if (isMaker) {
          baseContract.title = 'Lock {{amountSats}} Sats to PUBLISH order';
          baseContract.titleVariables = { amountSats: pn(order.bond_satoshis) };
          baseContract.prompt = () => {
            return <LockInvoicePrompt order={order} concept={'bond'} />;
          };
          baseContract.bondStatus = 'hide';
        }
        break;
      // 1: 'Public'
      case 1:
        if (isMaker) {
          baseContract.title = 'Your order is public';
          baseContract.prompt = () => {
            return (
              <PublicWaitPrompt
                order={order}
                pauseLoading={loadingButtons.pauseOrder}
                onClickPauseOrder={pauseOrder}
              />
            );
          };
          baseContract.bondStatus = 'locked';
        }
        break;
      // 2: 'Paused'
      case 2:
        if (isMaker) {
          baseContract.title = 'Your order is paused';
          baseContract.prompt = () => {
            return (
              <PausedPrompt
                pauseLoading={loadingButtons.pauseOrder}
                onClickResumeOrder={pauseOrder}
              />
            );
          };
          baseContract.bondStatus = 'locked';
        }
        break;

      // 3: 'Waiting for taker bond'
      case 3:
        if (isMaker) {
          baseContract.title = 'A taker has been found!';
          baseContract.prompt = () => {
            return <TakerFoundPrompt />;
          };
          baseContract.bondStatus = 'locked';
        } else {
          baseContract.title = 'Lock {{amountSats}} Sats to TAKE order';
          baseContract.titleVariables = { amountSats: pn(order.bond_satoshis) };
          baseContract.prompt = () => {
            return <LockInvoicePrompt order={order} concept={'bond'} />;
          };
          baseContract.bondStatus = 'hide';
        }
        break;

      // 5: 'Expired'
      case 5:
        baseContract.title = 'The order has expired';
        baseContract.prompt = () => {
          return (
            <ExpiredPrompt
              loadingRenew={loadingButtons.renewOrder}
              order={order}
              badRequest={badRequest}
              onClickRenew={(password?: string) => {
                setLoadingButtons({ ...noLoadingButtons, renewOrder: true });
                renewOrder(password);
              }}
            />
          );
        };
        baseContract.bondStatus = 'hide'; // To do: show bond status according to expiry message.
        break;

      // 6: 'Waiting for trade collateral and buyer invoice'
      case 6:
        baseContract.bondStatus = 'locked';
        if (isBuyer) {
          baseContract.title = 'Submit payout info';
          baseContract.titleVariables = { amountSats: pn(order.invoice_amount) };
          baseContract.prompt = function () {
            return (
              <PayoutPrompt
                order={order}
                settings={settings}
                onClickSubmitInvoice={updateInvoice}
                loadingLightning={loadingButtons.submitInvoice}
                lightning={lightning}
                setLightning={setLightning}
                onClickSubmitAddress={updateAddress}
                loadingOnchain={loadingButtons.submitAddress}
                onchain={onchain}
                setOnchain={setOnchain}
              />
            );
          };
        } else {
          baseContract.title = 'Lock {{amountSats}} Sats as collateral';
          baseContract.titleVariables = { amountSats: pn(order.escrow_satoshis) };
          baseContract.titleColor = 'warning';
          baseContract.prompt = () => {
            return <LockInvoicePrompt order={order} concept={'escrow'} />;
          };
        }
        break;

      // 7: 'Waiting only for seller trade collateral'
      case 7:
        baseContract.bondStatus = 'locked';
        if (isBuyer) {
          baseContract.title = 'Your info looks good!';
          baseContract.prompt = () => {
            return <EscrowWaitPrompt />;
          };
        } else {
          baseContract.title = 'Lock {{amountSats}} Sats as collateral';
          baseContract.titleVariables = { amountSats: pn(order.escrow_satoshis) };
          baseContract.titleColor = 'warning';
          baseContract.prompt = () => {
            return <LockInvoicePrompt order={order} concept={'escrow'} />;
          };
        }
        break;

      // 8: 'Waiting only for buyer invoice'
      case 8:
        baseContract.bondStatus = 'locked';
        if (isBuyer) {
          baseContract.title = 'Submit payout info';
          baseContract.titleVariables = { amountSats: pn(order.invoice_amount) };
          baseContract.prompt = () => {
            return (
              <PayoutPrompt
                order={order}
                settings={settings}
                onClickSubmitInvoice={updateInvoice}
                loadingLightning={loadingButtons.submitInvoice}
                lightning={lightning}
                setLightning={setLightning}
                onClickSubmitAddress={updateAddress}
                loadingOnchain={loadingButtons.submitAddress}
                onchain={onchain}
                setOnchain={setOnchain}
              />
            );
          };
        } else {
          baseContract.title = 'The trade collateral is locked!';
          baseContract.prompt = () => {
            return <PayoutWaitPrompt />;
          };
        }
        break;

      // 9: 'Sending fiat - In chatroom'
      // 10: 'Fiat sent - In chatroom'
      case 9:
      case 10:
        baseContract.title = isBuyer ? 'Chat with the seller' : 'Chat with the buyer';
        baseContract.prompt = function () {
          return (
            <ChatPrompt
              order={order}
              onClickConfirmSent={() => {
                setOpen({ ...open, confirmFiatSent: true });
              }}
              onClickUndoConfirmSent={() => {
                setOpen({ ...open, confirmUndoFiatSent: true });
              }}
              onClickConfirmReceived={() => {
                setOpen({ ...open, confirmFiatReceived: true });
              }}
              loadingSent={loadingButtons.fiatSent}
              loadingUndoSent={loadingButtons.undoFiatSent}
              loadingReceived={loadingButtons.fiatReceived}
              onClickDispute={() => {
                setOpen({ ...open, confirmDispute: true });
              }}
              onClickCollabCancel={() => {
                setOpen({ ...open, confirmCollabCancel: true });
              }}
              loadingDispute={loadingButtons.openDispute}
              messages={messages}
              setMessages={setMessages}
            />
          );
        };
        baseContract.bondStatus = 'locked';
        break;

      // 11: 'In dispute'
      case 11:
        // 26 nov 2026: an on-chain bond behind a proxy (hybrid B maker, mixta C taker) is not
        // settled when the dispute opens: it stays locked until the decision
        baseContract.bondStatus = onchainBondHeld ? 'locked' : 'settled';
        if (order.statement_submitted) {
          baseContract.title = 'We have received your statement';
          baseContract.prompt = function () {
            return (
              <DisputeWaitPeerPrompt>
                <AttachChatPrompt
                  order={order}
                  shortAlias={currentOrder.shortAlias}
                  submitAction={submitAction}
                />
              </DisputeWaitPeerPrompt>
            );
          };
        } else {
          baseContract.title = 'A dispute has been opened';
          baseContract.prompt = function () {
            return (
              <DisputePrompt
                submitAction={submitAction}
                order={order}
                dispute={dispute}
                setDispute={setDispute}
                shortAlias={currentOrder.shortAlias}
              />
            );
          };
        }
        break;

      // 4: 'Cancelled' (an onchain order stays visible to its traders: bonds to take back)
      case 4:
        baseContract.title = 'Cancelled';
        baseContract.prompt = () => <></>;
        break;

      // 12: 'Collaboratively cancelled'
      case 12:
        baseContract.title = 'Collaboratively cancelled';
        baseContract.prompt = () => <></>;
        break;
      // 13: 'Sending satoshis to buyer'
      case 13:
        if (isBuyer) {
          baseContract.bondStatus = 'unlocked';
          baseContract.title = 'Attempting Lightning Payment';
          baseContract.prompt = function () {
            return <SendingSatsPrompt />;
          };
        } else {
          baseContract.title = 'Trade finished!';
          baseContract.titleColor = 'success';
          baseContract.titleIcon = function () {
            return <Bolt sx={{ width: '1em', height: '1em' }} color='warning' />;
          };
          baseContract.prompt = function () {
            return (
              <SuccessfulPrompt
                order={order}
                rateUserPlatform={rateUserPlatform}
                loadingRenew={loadingButtons.renewOrder}
                onClickRenew={() => {
                  renewOrder();
                  setLoadingButtons({ ...noLoadingButtons, renewOrder: true });
                }}
              />
            );
          };
        }
        break;

      // 14: 'Successful trade'
      case 14:
        baseContract.title = 'Trade finished!';
        baseContract.titleColor = 'success';
        baseContract.titleIcon = function () {
          return <Bolt sx={{ width: '1em', height: '1em' }} color='warning' />;
        };
        baseContract.prompt = function () {
          return (
            <SuccessfulPrompt
              order={order}
              rateUserPlatform={rateUserPlatform}
              loadingRenew={loadingButtons.renewOrder}
              onClickRenew={() => {
                renewOrder();
                setLoadingButtons({ ...noLoadingButtons, renewOrder: true });
              }}
            />
          );
        };
        break;

      // 15: 'Failed lightning network routing'
      case 15:
        if (isBuyer) {
          baseContract.bondStatus = 'unlocked';
          baseContract.title = 'Lightning Routing Failed';
          baseContract.prompt = function () {
            return (
              <RoutingFailedPrompt
                order={order}
                settings={settings}
                onClickSubmitInvoice={updateInvoice}
                loadingLightning={loadingButtons.submitInvoice}
                lightning={lightning}
                setLightning={setLightning}
                onClickSubmitAddress={updateAddress}
                loadingOnchain={loadingButtons.submitAddress}
                onchain={onchain}
                setOnchain={setOnchain}
              />
            );
          };
        } else {
          baseContract.title = 'Trade finished!';
          baseContract.titleColor = 'success';
          baseContract.titleIcon = function () {
            return <Bolt sx={{ width: '1em', height: '1em' }} color='warning' />;
          };
          baseContract.prompt = function () {
            return (
              <SuccessfulPrompt
                order={order}
                rateUserPlatform={rateUserPlatform}
                loadingRenew={loadingButtons.renewOrder}
                onClickRenew={() => {
                  renewOrder();
                  setLoadingButtons({ ...noLoadingButtons, renewOrder: true });
                }}
              />
            );
          };
        }
        break;

      // 16: 'Wait for dispute resolution'
      case 16:
        baseContract.bondStatus = onchainBondHeld ? 'locked' : 'settled';
        baseContract.title = 'We have the statements';
        baseContract.prompt = function () {
          return (
            <DisputeWaitResolutionPrompt>
              <AttachChatPrompt
                order={order}
                shortAlias={currentOrder.shortAlias}
                submitAction={submitAction}
              />
            </DisputeWaitResolutionPrompt>
          );
        };
        break;

      // 17: 'Maker lost dispute'
      // 18: 'Taker lost dispute'
      case 17:
      case 18:
        if ((status === 17 && isMaker) || (status === 18 && !isMaker)) {
          baseContract.title = 'You have lost the dispute';
          baseContract.prompt = function () {
            return <DisputeLoserPrompt order={order} />;
          };
          baseContract.bondStatus = 'settled';
        } else if ((status === 17 && !isMaker) || (status === 18 && isMaker)) {
          baseContract.title = 'You have won the dispute';
          baseContract.prompt = function () {
            return <DisputeWinnerPrompt order={order} />;
          };
        }
        break;

      default:
        break;
    }

    return baseContract;
  };

  const contract = statusToContract();

  return (
    <Box>
      <ConfirmDisputeDialog
        open={open.confirmDispute}
        onClose={() => {
          setOpen(closeAll);
        }}
        onAgreeClick={openDispute}
      />
      <ConfirmCancelDialog
        open={open.confirmCancel}
        onClose={() => {
          setOpen(closeAll);
        }}
        onCancelClick={cancel}
      />
      <ConfirmCollabCancelDialog
        open={open.confirmCollabCancel}
        onClose={() => {
          setOpen(closeAll);
        }}
        onCollabCancelClick={cancel}
        loading={loadingButtons.cancel}
        peerAskedCancel={currentOrder?.pending_cancel ?? false}
        isBuyer={currentOrder?.is_buyer ?? false}
      />
      <ConfirmFiatSentDialog
        open={open.confirmFiatSent}
        order={currentOrder ?? null}
        loadingButton={loadingButtons.fiatSent}
        onClose={() => {
          setOpen(closeAll);
        }}
        onConfirmClick={confirmFiatSent}
      />
      <ConfirmUndoFiatSentDialog
        open={open.confirmUndoFiatSent}
        loadingButton={loadingButtons.undoFiatSent}
        onClose={() => {
          setOpen(closeAll);
        }}
        onConfirmClick={confirmUndoFiatSent}
      />
      <ConfirmFiatReceivedDialog
        open={open.confirmFiatReceived}
        order={currentOrder ?? null}
        loadingButton={loadingButtons.fiatReceived}
        onClose={() => {
          setOpen(closeAll);
        }}
        onConfirmClick={confirmFiatReceived}
      />
      <CollabCancelAlert
        order={currentOrder ?? null}
        onAcceptCancel={() => {
          setOpen({ ...closeAll, confirmCollabCancel: true });
        }}
        onKeepTrading={() => {
          setKeptTradingAt(Date.now());
        }}
      />
      <Grid
        container
        spacing={0}
        sx={{
          alignItems: 'center',
          justifyContent: 'flex-start',
          flexDirection: 'column',
          padding: 1,
        }}
      >
        <Grid>
          <Title
            order={currentOrder ?? null}
            text={contract?.title}
            color={contract?.titleColor}
            icon={contract?.titleIcon}
            variables={contract?.titleVariables}
          />
        </Grid>
        {currentOrder ? (
          <Grid>
            <BtcWay onchain={btcWayOnchain(currentOrder)} />
          </Grid>
        ) : null}
        <Divider />

        <Grid sx={{ width: '100%', mt: 1 }}>
          <ActionNeededBanner
            order={
              (currentOrder && isKeptTrading(currentOrder)
                ? { ...currentOrder, pending_cancel: false }
                : currentOrder) as unknown as ActionOrder | undefined
            }
            alerts={settings.actionAlerts}
          />
        </Grid>

        <Grid>{contract?.prompt()}</Grid>

        {currentOrder && hasBondLeftover(currentOrder) ? (
          <Grid sx={{ width: '100%' }}>
            <BondLeftoverBox
              order={currentOrder}
              token={garage.getSlot()?.token ?? undefined}
              onAction={escrowAction}
            />
          </Grid>
        ) : null}

        {(() => {
          // rl31-beta14: the final summary of a finished order, below whatever prompt it has
          // (ratings, a bond or leftover still to recover...)
          const fs = (currentOrder as unknown as { final_summary?: FinalSummaryData } | undefined)
            ?.final_summary;
          const st = currentOrder?.status ?? -1;
          return fs && st >= 0 ? (
            <Grid sx={{ width: '100%', mt: 1 }}>
              <FinalSummary
                summary={fs}
                satsDenominated={Boolean(currentOrder?.sats_denominated)}
              />
            </Grid>
          ) : null;
        })()}

        {contract?.bondStatus !== 'hide' ? (
          <Grid sx={{ width: '100%', mt: 1 }}>
            <BondStatus status={contract?.bondStatus} isMaker={currentOrder?.is_maker ?? false} />
          </Grid>
        ) : (
          <></>
        )}
        <CancelButton
          order={currentOrder?.lost_take ? null : (currentOrder ?? null)}
          onClickCancel={cancel}
          openCancelDialog={() => {
            setOpen({ ...closeAll, confirmCancel: true });
          }}
          loading={loadingButtons.cancel}
        />
      </Grid>
    </Box>
  );
};

export default TradeBox;
