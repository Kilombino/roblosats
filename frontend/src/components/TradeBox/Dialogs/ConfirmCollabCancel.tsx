import React from 'react';
import { useTranslation } from 'react-i18next';
import {
  Dialog,
  DialogTitle,
  DialogActions,
  DialogContent,
  DialogContentText,
  Button,
  Alert,
} from '@mui/material';
import { LoadingButton } from '@mui/lab';

interface ConfirmCollabCancelDialogProps {
  open: boolean;
  loading: boolean;
  onClose: () => void;
  onCollabCancelClick: () => void;
  peerAskedCancel: boolean;
  /** 0.9.21: the warning depends on the role (the buyer is the one who can lose the fiat) */
  isBuyer?: boolean;
}

export const ConfirmCollabCancelDialog = ({
  open,
  loading,
  onClose,
  onCollabCancelClick,
  peerAskedCancel,
  isBuyer,
}: ConfirmCollabCancelDialogProps): React.JSX.Element => {
  const { t } = useTranslation();

  return (
    <Dialog open={open} onClose={onClose}>
      <DialogTitle id='cancel-dialog-title'>{t('Collaborative cancel the order?')}</DialogTitle>
      <DialogContent>
        <DialogContentText id='cancel-dialog-description'>
          {t(
            'The trade escrow has been posted. The order can be cancelled only if both, maker and taker, agree to cancel.',
          )}
          {peerAskedCancel ? ` ${t('Your peer has asked for cancellation')}` : ''}
        </DialogContentText>
        <Alert severity='error' sx={{ mt: 2 }} data-testid='collab-cancel-warning'>
          {peerAskedCancel
            ? isBuyer
              ? t('Do NOT accept if you have already sent the payment: you would lose it.')
              : t('Accept only if you have checked that no payment arrived.')
            : isBuyer
              ? t(
                  'If you have already sent the payment, do not cancel: you would lose it. Talk in the chat or open a dispute instead.',
                )
              : t('Ask only if no payment has arrived to your account.')}
        </Alert>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} autoFocus>
          {t('Go back')}
        </Button>
        <LoadingButton loading={loading} onClick={onCollabCancelClick} color='warning'>
          {peerAskedCancel ? t('Accept Cancelation') : t('Ask for Cancel')}
        </LoadingButton>
      </DialogActions>
    </Dialog>
  );
};

export default ConfirmCollabCancelDialog;
