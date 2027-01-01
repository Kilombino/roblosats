import React, { useContext, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useTheme } from '@mui/material';
import {
  Tab,
  Tabs,
  Paper,
  CircularProgress,
  Grid,
  Typography,
  Box,
  Stepper,
  Step,
  StepLabel,
} from '@mui/material';
import { useNavigate, useParams } from 'react-router-dom';

import TradeBox from '../../components/TradeBox';
import {
  hasOnchainSteps,
  tradeBoxNoOverflowSx,
  tradeBoxWidthEm,
} from '../../components/TradeBox/onchainEscrowSteps';
import OrderDetails from '../../components/OrderDetails';

import { AppContext, type UseAppStoreType } from '../../contexts/AppContext';
import { FederationContext, type UseFederationStoreType } from '../../contexts/FederationContext';
import { NoRobotDialog, WarningDialog } from '../../components/Dialogs';
import { Order } from '../../models';
import { type UseGarageStoreType, GarageContext } from '../../contexts/GarageContext';

const OrderPage = (): React.JSX.Element => {
  const { garage } = useContext<UseGarageStoreType>(GarageContext);
  const { navigateToPage } = useContext<UseAppStoreType>(AppContext);
  const params = useParams();
  const navigate = useNavigate();
  const previousSlot = useRef(garage.currentSlot);
  const switchedSlot = previousSlot.current !== garage.currentSlot;
  const activeOrder = garage.getSlot()?.activeOrder;

  useEffect(() => {
    previousSlot.current = garage.currentSlot;
    if (switchedSlot && activeOrder) {
      navigateToPage(`order/${activeOrder.shortAlias}/${activeOrder.id}`, navigate);
    }
  }, [garage.currentSlot]);

  if (
    switchedSlot &&
    activeOrder &&
    (activeOrder.id !== Number(params.orderId) || activeOrder.shortAlias !== params.shortAlias)
  ) {
    return <CircularProgress />;
  }

  return <OrderPageContent key={`${params.shortAlias}:${params.orderId}`} />;
};

const OrderPageContent = (): React.JSX.Element => {
  const {
    windowSize,
    setOpen,
    acknowledgedWarning,
    setAcknowledgedWarning,
    navbarHeight,
    slotUpdatedAt,
  } = useContext<UseAppStoreType>(AppContext);
  const { federation } = useContext<UseFederationStoreType>(FederationContext);
  const { garage } = useContext<UseGarageStoreType>(GarageContext);
  const theme = useTheme();
  const { t } = useTranslation();
  const params = useParams();

  const doublePageWidth: number = 50;
  const maxHeight: number = (windowSize?.height - navbarHeight) * 0.85 - 3;
  // 0.9.24: the single view (phones) is centred with its ORDER/CONTRACT tabs on top; short screens
  // pushed the tabs up under the top bar's search and notification buttons (the search icon sat on
  // «CONTRATO» at 390 px). Its paper is kept short enough that the tabs start below the top bar:
  // the tabs (3.5em) plus the top bar (4em) kept free on both sides of the centred box.
  // windowSize is in units of the theme's font size (14 px on phones), while a Paper's "em" is its
  // own (16 px): the height goes in px so the tabs really end up below the top bar.
  const singleMaxHeightPx: number =
    Math.min(maxHeight, windowSize?.height - navbarHeight - 3.5 - 2 * 4) *
    theme.typography.fontSize;

  const [tab, setTab] = useState<'order' | 'contract'>('contract');
  const [currentOrder, setCurrentOrder] = useState<Order | null>(null);
  const [openNoRobot, setOpenNoRobot] = useState<boolean>(false);
  const [orderStep, setOrderStep] = useState<number>(0);
  // The order object is updated in place: setCurrentOrder with the same object does not
  // repaint, so a counter forces it (16 nov 2026: the phone stayed on "Releasing the onchain
  // escrow…" after the trade had finished).
  const [, setRefreshed] = useState<number>(0);

  useEffect(() => {
    let cancelled = false;
    const shortAlias = params.shortAlias;
    const orderId = Number(params.orderId);
    const slot = garage.getSlot();
    if (slot?.token) {
      let order = new Order({ id: orderId, shortAlias });
      if (slot.activeOrder?.id === orderId && slot.activeOrder?.shortAlias === shortAlias) {
        order = slot.activeOrder;
      } else if (slot.lastOrder?.id === orderId && slot.lastOrder?.shortAlias === shortAlias) {
        order = slot.lastOrder;
      }
      void order.fecth(federation, slot).then((updatedOrder) => {
        if (cancelled || garage.getSlot() !== slot) return;
        setCurrentOrder(updatedOrder);
        setRefreshed((n) => n + 1);
        slot.updateSlotFromOrder(updatedOrder);
      });
    } else {
      setOpenNoRobot(true);
    }

    return () => {
      cancelled = true;
    };
  }, [params.orderId, params.shortAlias, openNoRobot, garage.currentSlot, slotUpdatedAt]);

  useEffect(() => {
    if (!currentOrder) return;

    // Same five steps for maker and taker (rl31-beta12): publish, take, setup, trade, finish.
    setOrderStep(0);
    if ([1, 2, 3].includes(currentOrder.status)) {
      setOrderStep(1);
    } else if ([6, 7, 8].includes(currentOrder.status)) {
      setOrderStep(2);
    } else if ([9, 10, 11, 12].includes(currentOrder.status)) {
      setOrderStep(3);
    } else if ([13, 14, 15, 16, 17, 18].includes(currentOrder.status)) {
      setOrderStep(5);
    }
  }, [currentOrder?.status]);

  const onClickCoordinator = function (): void {
    if (currentOrder?.shortAlias != null) {
      setOpen((open) => {
        return { ...open, coordinator: currentOrder?.shortAlias };
      });
    }
  };

  const orderDetailsSpace = currentOrder ? (
    <OrderDetails
      shortAlias={String(currentOrder.shortAlias)}
      currentOrder={currentOrder}
      setCurrentOrder={setCurrentOrder}
      onClickCoordinator={onClickCoordinator}
    />
  ) : (
    <></>
  );

  const tradeBoxSpace = currentOrder ? <TradeBox currentOrder={currentOrder} /> : <></>;
  // 0.9.14-beta7 (TG 15643): onchain prompts get a wider box where it fits, and nothing in the
  // box may overflow it (the funding screen of #38 scrolled sideways)
  const onchainSteps = hasOnchainSteps(currentOrder);
  const doubleView = windowSize.width > doublePageWidth;
  // Roblosats (4 Dec 2026): the order and trade boxes were fixed 21em columns; they grow with the
  // window up to 30em each (two side by side when they fit), never narrower than before.
  const paneW = doubleView
    ? Math.max(21, Math.min(30, Math.floor((windowSize.width - 4) / 2)))
    : Math.max(21, Math.min(30, Math.floor(windowSize.width * 0.95 - 1)));
  const tradeW = Math.max(tradeBoxWidthEm(onchainSteps, windowSize.width, doubleView), paneW);
  const detailsW = doubleView
    ? Math.max(21, Math.min(paneW, Math.floor(windowSize.width - 4 - tradeW)))
    : paneW;

  const steps = [t('Publish'), t('Take'), t('Setup'), t('Trade'), t('Finish')];

  return (
    <Box>
      <WarningDialog
        open={!acknowledgedWarning && currentOrder?.status === 0}
        onClose={() => {
          setAcknowledgedWarning(true);
        }}
        longAlias={federation.getCoordinator(params.shortAlias ?? '')?.longAlias ?? ''}
      />
      <NoRobotDialog
        open={openNoRobot}
        onClose={() => {
          setOpenNoRobot(false);
        }}
        onClickGenerateRobot={() => garage.generateRobot(federation)}
      />
      {!currentOrder?.maker && !currentOrder?.bad_request && !currentOrder?.lost_take && (
        <CircularProgress />
      )}

      {currentOrder?.bad_request && currentOrder.status !== 5 ? (
        <>
          <Typography align='center' variant='subtitle2' color='secondary'>
            {t(currentOrder.bad_request)}
          </Typography>
          {currentOrder?.bad_request?.includes('password') && (
            <Grid size={6} style={{ width: `${detailsW}em` }}>
              <Paper
                elevation={12}
                style={{
                  width: `${detailsW}em`,
                  maxHeight: `${maxHeight}em`,
                  overflow: 'auto',
                }}
              >
                {orderDetailsSpace}
              </Paper>
            </Grid>
          )}
        </>
      ) : null}
      {currentOrder?.lost_take && !currentOrder.bad_request ? (
        // 0.9.8: lost the race for this order: only our bond, to take it back
        <Paper
          elevation={12}
          style={{ width: `${detailsW}em`, maxHeight: `${maxHeight}em`, overflow: 'auto' }}
          sx={tradeBoxNoOverflowSx}
        >
          {tradeBoxSpace}
        </Paper>
      ) : null}
      {currentOrder?.maker &&
      !currentOrder.lost_take &&
      (!currentOrder.bad_request || currentOrder.status === 5) ? (
        currentOrder.is_participant ? (
          windowSize.width > doublePageWidth ? (
            // DOUBLE PAPER VIEW
            <Grid
              container
              direction='row'

              spacing={2}
              style={{ width: `${detailsW + 1 + tradeW}em` }}
              sx={{ alignItems: 'flex-start', justifyContent: 'center' }}
            >
              <Grid size={12} style={{ width: `${detailsW + tradeW}em` }}>
                <Stepper activeStep={orderStep}>
                  {steps.map((label) => (
                    <Step key={label}>
                      <StepLabel>{t(label)}</StepLabel>
                    </Step>
                  ))}
                </Stepper>
              </Grid>
              <Grid size={6} style={{ width: `${detailsW}em` }}>
                <Paper
                  elevation={12}
                  style={{
                    width: `${detailsW}em`,
                    maxHeight: `${maxHeight}em`,
                    overflow: 'auto',
                  }}
                >
                  {orderDetailsSpace}
                </Paper>
              </Grid>
              <Grid size={6} style={{ width: `${tradeW}em` }}>
                <Paper
                  elevation={12}
                  style={{
                    width: `${tradeW}em`,
                    maxHeight: `${maxHeight}em`,
                    overflow: 'auto',
                  }}
                  sx={tradeBoxNoOverflowSx}
                >
                  {tradeBoxSpace}
                </Paper>
              </Grid>
            </Grid>
          ) : (
            // SINGLE PAPER VIEW
            <Box>
              <Box sx={{ borderBottom: 1, borderColor: 'divider', width: `${tradeW}em` }}>
                <Tabs
                  value={tab}
                  onChange={(_mouseEvent, value) => {
                    setTab(value);
                  }}
                  variant='fullWidth'
                >
                  <Tab label={t('Order')} value='order' />
                  <Tab label={t('Contract')} value='contract' />
                </Tabs>
              </Box>
              <Paper
                elevation={12}
                style={{
                  width: `${tradeW}em`,
                  maxHeight: `${singleMaxHeightPx}px`,
                  overflow: 'auto',
                }}
                sx={tradeBoxNoOverflowSx}
              >
                <div style={{ display: tab === 'order' ? '' : 'none' }}>{orderDetailsSpace}</div>
                <div style={{ display: tab === 'contract' ? '' : 'none' }}>{tradeBoxSpace}</div>
              </Paper>
            </Box>
          )
        ) : (
          <Paper
            elevation={12}
            style={{
              width: `${detailsW}em`,
              maxHeight: `${maxHeight}em`,
              overflow: 'auto',
            }}
          >
            {orderDetailsSpace}
          </Paper>
        )
      ) : (
        <></>
      )}
    </Box>
  );
};

export default OrderPage;
