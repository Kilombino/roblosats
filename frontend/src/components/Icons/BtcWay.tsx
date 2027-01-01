/**
 * Roblosats 0.9.23 (Kilombino TG 20311): how an order's BTC moves, in the coin icons of 0.9.22 and
 * in words: the gold coin "BTC on-chain" (an onchain escrow, which upstream RoboSats does not
 * have) or the gold coin with the winged bolt "BTC over Lightning".
 */
import React from 'react';
import { useTranslation } from 'react-i18next';
import { Typography } from '@mui/material';
import CoinIcon from './CoinIcon';

const BtcWay = ({ onchain }: { onchain: boolean }): React.JSX.Element => {
  const { t } = useTranslation();
  return (
    <Typography
      variant='body2'
      color='text.secondary'
      data-testid={onchain ? 'btc-way-onchain' : 'btc-way-lightning'}
      sx={{ display: 'inline-flex', alignItems: 'center', gap: '0.35em' }}
    >
      <CoinIcon coin='btc' lightning={!onchain} size='1.3em' />
      {onchain ? t('BTC on-chain') : t('BTC over Lightning')}
    </Typography>
  );
};

export default BtcWay;
