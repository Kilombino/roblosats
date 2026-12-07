import React, { useContext, useState } from 'react';
import { Button, Grid, IconButton, Tooltip } from '@mui/material';
import { ManageSearch, Menu as MenuIcon, Notifications } from '@mui/icons-material';
import MenuDrawer from './MenuDrawer';
import NotificationsDrawer from './NotificationsDrawer';
import GoToOrder from '../../components/Dialogs/GoToOrder';
import { AppContext, UseAppStoreType } from '../../contexts/AppContext';
import { useTranslation } from 'react-i18next';
import { LoadingButton } from '@mui/lab';
import { UseFederationStoreType, FederationContext } from '../../contexts/FederationContext';

const TopBar = (): React.JSX.Element => {
  const { t } = useTranslation();
  const { windowSize, settings } = useContext<UseAppStoreType>(AppContext);
  const { loadingNotifications } = useContext<UseFederationStoreType>(FederationContext);

  const [showMenuDrawer, setShowMenuDrawer] = useState<boolean>(false);
  const [showNotificationsDrawer, setShowNotificationsDrawer] = useState<boolean>(false);
  const [showGoToOrder, setShowGoToOrder] = useState<boolean>(false);

  const mobileView = windowSize?.width < 50;

  return (
    <Grid
      container
      direction='row'
      spacing={1}
      sx={{
        justifyContent: 'space-between',
        // Above the page when it is taller than the screen (small phones), so the menu,
        // search and notifications buttons are never covered; the gaps stay clickable.
        position: 'relative',
        zIndex: 2,
        pointerEvents: 'none',
        '& > *': { pointerEvents: 'auto' },
      }}
    >
      {mobileView && (
        <Grid>
          <Button
            size='large'
            color='inherit'
            aria-label='open menu drawer'
            onClick={() => setShowMenuDrawer((s) => !s)}
          >
            <MenuIcon />
          </Button>
        </Grid>
      )}
      <span></span>
      {/* Phones: search (go to order) on every page, next to the notifications. On wider
          screens it is a tab of the bottom bar. */}
      {mobileView && (
        <Grid sx={{ marginLeft: 'auto' }}>
          <Tooltip title={t('Search order')} enterTouchDelay={0}>
            <IconButton
              size='large'
              color='primary'
              aria-label='search order'
              onClick={() => setShowGoToOrder(true)}
            >
              <ManageSearch />
            </IconButton>
          </Tooltip>
        </Grid>
      )}
      <Tooltip
        title={t('You need to enable nostr to receive notifications.')}
        disableHoverListener={settings.connection === 'nostr'}
      >
        <Grid>
          <LoadingButton
            aria-label='open notifications drawer'
            color='primary'
            size='large'
            onClick={() => setShowNotificationsDrawer((s) => !s)}
            disabled={settings.connection !== 'nostr'}
            loading={loadingNotifications && settings.connection === 'nostr'}
            endIcon={<Notifications />}
          />
        </Grid>
      </Tooltip>
      <MenuDrawer show={showMenuDrawer} setShow={setShowMenuDrawer} />
      <NotificationsDrawer show={showNotificationsDrawer} setShow={setShowNotificationsDrawer} />
      <GoToOrder open={showGoToOrder} onClose={() => setShowGoToOrder(false)} />
    </Grid>
  );
};

export default TopBar;
