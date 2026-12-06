// Buttons for Kilowallet's wallet inside its ROBLO tab (nothing is shown anywhere else).
import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Grid, Typography } from '@mui/material';
import { AccountBalanceWallet } from '@mui/icons-material';
import {
  hostOffers,
  walletAddress,
  walletInvoice,
  walletPay,
  walletPayInvoice,
} from '../../utils/hostWallet';

const cancelled = (e: unknown): boolean => /cancel/i.test(String(e));

/** "PAY WITH KILOWALLET" under an on-chain payment box (bond, deposit, fee). */
export const HostPayOnchain = ({
  address,
  sats,
  orderRef,
  feeHint,
}: {
  address: string;
  sats: number;
  orderRef: string;
  feeHint?: number;
}): React.JSX.Element | null => {
  const { t } = useTranslation();
  // Kept per payment (address and amount): the bond's box and the deposit's can be the same
  // component to React, and the bond's "sent" must not show on the deposit (nor block its button).
  const target = `${address}:${sats}`;
  const [busyFor, setBusyFor] = useState<string | null>(null);
  const [sent, setSent] = useState<{ target: string; txid: string } | null>(null);
  const [failed, setFailed] = useState<{ target: string; error: string } | null>(null);
  const busy = busyFor === target;
  const txid = sent?.target === target ? sent.txid : null;
  const error = failed?.target === target ? failed.error : null;
  if (!hostOffers('walletPay') || !address || !(sats > 0)) return null;
  return (
    <Grid sx={{ width: '100%', textAlign: 'center' }}>
      {txid ? (
        <Alert severity='success'>
          {t('Sent from Kilowallet')}: {txid.slice(0, 10)}…{txid.slice(-6)}
        </Alert>
      ) : (
        <Button
          variant='contained'
          color='secondary'
          disabled={busy}
          startIcon={<AccountBalanceWallet />}
          onClick={() => {
            const asked = target;
            setBusyFor(asked);
            setFailed(null);
            walletPay(address, sats, orderRef, feeHint ?? 0)
              .then((id) => {
                setSent({ target: asked, txid: id });
              })
              .catch((e) => {
                if (!cancelled(e)) setFailed({ target: asked, error: String(e) });
              })
              .finally(() => {
                setBusyFor((b) => (b === asked ? null : b));
              });
          }}
        >
          {t('Pay with Kilowallet')}
        </Button>
      )}
      {error ? <Alert severity='error'>{error}</Alert> : null}
    </Grid>
  );
};

/** "PAY WITH KILOWALLET (LIGHTNING)" under a hold invoice (bond or trade escrow). */
export const HostPayInvoice = ({
  invoice,
  orderRef,
}: {
  invoice: string;
  orderRef: string;
}): React.JSX.Element | null => {
  const { t } = useTranslation();
  // Kept per invoice: the bond's prompt and the escrow's are the same component to React, so a
  // plain "done" flag set by the bond showed "Locked from Kilowallet" on the seller's escrow (not
  // locked at all) and hid its button. Whether the escrow is locked comes from the coordinator
  // (the order moves on), whichever wallet paid it; this only remembers what this button did.
  const [busyFor, setBusyFor] = useState<string | null>(null);
  const [lockedFor, setLockedFor] = useState<string | null>(null);
  const [failed, setFailed] = useState<{ invoice: string; error: string } | null>(null);
  const busy = busyFor === invoice;
  const done = lockedFor === invoice;
  const error = failed?.invoice === invoice ? failed.error : null;
  if (!hostOffers('walletPayInvoice') || !invoice) return null;
  return (
    <Grid sx={{ width: '100%', textAlign: 'center' }}>
      {done ? (
        <Alert severity='success'>
          {t('Locked from Kilowallet. It stays locked until the trade ends.')}
        </Alert>
      ) : (
        <Button
          variant='contained'
          color='secondary'
          disabled={busy}
          startIcon={<AccountBalanceWallet />}
          onClick={() => {
            const asked = invoice;
            setBusyFor(asked);
            setFailed(null);
            walletPayInvoice(asked, orderRef)
              .then(() => {
                setLockedFor(asked);
              })
              .catch((e) => {
                if (!cancelled(e)) setFailed({ invoice: asked, error: String(e) });
              })
              .finally(() => {
                setBusyFor((b) => (b === asked ? null : b));
              });
          }}
        >
          {t('Pay with Kilowallet (Lightning)')}
        </Button>
      )}
      {done ? null : (
        <Typography variant='caption' color='text.secondary' component='div'>
          {t('Or lock it from another Lightning wallet: scan the QR or copy the invoice.')}
        </Typography>
      )}
      {error ? <Alert severity='error'>{error}</Alert> : null}
    </Grid>
  );
};

/** "USE A KILOWALLET ADDRESS": the user picks one in Kilowallet's RECEIVE menu. */
export const HostAddressButton = ({
  purpose,
  orderRef,
  onAddress,
}: {
  purpose: string;
  orderRef: string;
  onAddress: (address: string) => void;
}): React.JSX.Element | null => {
  const { t } = useTranslation();
  const [error, setError] = useState<string | null>(null);
  if (!hostOffers('walletAddress')) return null;
  return (
    <Grid sx={{ width: '100%', textAlign: 'center' }}>
      <Button
        size='small'
        variant='outlined'
        startIcon={<AccountBalanceWallet />}
        onClick={() => {
          setError(null);
          walletAddress(purpose, orderRef)
            .then(onAddress)
            .catch((e) => {
              if (!cancelled(e)) setError(String(e));
            });
        }}
      >
        {t('Use a Kilowallet address')}
      </Button>
      {error ? (
        <Typography variant='caption' color='error' component='div'>
          {error}
        </Typography>
      ) : null}
    </Grid>
  );
};

/** "INVOICE FROM MY KILOWALLET NODE" for the Lightning payout. */
export const HostInvoiceButton = ({
  sats,
  memo,
  onInvoice,
}: {
  sats: number;
  memo: string;
  onInvoice: (invoice: string) => void;
}): React.JSX.Element | null => {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!hostOffers('walletInvoice') || !(sats > 0)) return null;
  return (
    <Grid sx={{ width: '100%', textAlign: 'center', marginTop: 1 }}>
      <Button
        size='small'
        variant='outlined'
        disabled={busy}
        startIcon={<AccountBalanceWallet />}
        onClick={() => {
          setBusy(true);
          setError(null);
          walletInvoice(sats, memo)
            .then(onInvoice)
            .catch((e) => {
              if (!cancelled(e)) setError(String(e));
            })
            .finally(() => {
              setBusy(false);
            });
        }}
      >
        {t('Invoice from my Kilowallet node')}
      </Button>
      {error ? (
        <Typography variant='caption' color='error' component='div'>
          {error}
        </Typography>
      ) : null}
    </Grid>
  );
};
