import React from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Box, Button } from '@mui/material';
import { Handshake } from '@mui/icons-material';
import { type Order } from '../../models';
import { collabCancelKind, isKeptTrading, keepTrading } from '../../utils/collabCancel';

interface CollabCancelAlertProps {
  order: Order | null;
  /** opens the collaborative cancel dialog (the same one as in the order options) */
  onAcceptCancel?: () => void;
  /** called after "Keep trading" hides the request */
  onKeepTrading?: () => void;
}

const CollabCancelAlert = ({
  order,
  onAcceptCancel,
  onKeepTrading,
}: CollabCancelAlertProps): React.JSX.Element => {
  const { t } = useTranslation();
  const kind = collabCancelKind(order);

  if (kind === null || order === null) return <></>;

  if (kind === 'peer_asked') {
    if (isKeptTrading(order)) return <></>;
    return (
      <Alert severity='warning' style={{ width: '100%' }} data-testid='collab-cancel-alert'>
        {t('{{nickname}} is asking for a collaborative cancel', {
          nickname: order.is_maker ? order.taker_nick : order.maker_nick,
        })}
        <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, mt: 1 }}>
          {/* 0.9.21: keep trading is the prominent choice; accepting is never the default */}
          <Button
            size='small'
            variant='contained'
            color='primary'
            onClick={() => {
              keepTrading(order);
              onKeepTrading?.();
            }}
            data-testid='collab-cancel-keep'
          >
            {t('Keep trading')}
          </Button>
          <Button
            size='small'
            variant='outlined'
            color='warning'
            startIcon={<Handshake />}
            onClick={onAcceptCancel}
            data-testid='collab-cancel-accept'
          >
            {t('Accept cancellation')}
          </Button>
        </Box>
      </Alert>
    );
  }

  if (kind === 'you_asked') {
    return (
      <Alert severity='info' style={{ width: '100%' }} data-testid='collab-cancel-alert'>
        {t('You asked for a collaborative cancellation')}{' '}
        {t('The order is cancelled as soon as your counterpart accepts.')}
      </Alert>
    );
  }

  // too_late: status 10
  return (
    <Alert severity='info' style={{ width: '100%' }} data-testid='collab-cancel-alert'>
      {t(
        'The payment is marked as sent, so the order can no longer be cancelled by agreement. If something went wrong, talk in the chat or open a dispute.',
      )}
    </Alert>
  );
};

export default CollabCancelAlert;
