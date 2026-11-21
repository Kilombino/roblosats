import React, { Dispatch, SetStateAction, useContext, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, TextField, Grid, Paper, Typography, Tooltip, IconButton } from '@mui/material';
import { decryptMessage } from '../../../../pgp';

// Icons
import CircularProgress from '@mui/material/CircularProgress';
import { useTheme } from '@mui/material';
import MessageCard from '../MessageCard';
import ChatHeader from '../ChatHeader';
import { type EncryptedChatMessage, type ServerMessage } from '..';
import { apiClient } from '../../../../services/api';
import {
  type UseFederationStoreType,
  FederationContext,
} from '../../../../contexts/FederationContext';
import { type UseGarageStoreType, GarageContext } from '../../../../contexts/GarageContext';
import { type Order } from '../../../../models';
import getSettings from '../../../../utils/settings';
import { AttachFile, Send } from '@mui/icons-material';
import PrivacyWarningDialog from '../PrivacyWarningDialog';
import { ParsedFileMessage, parseImageMetadataJson } from '../../../../utils/nip17File';
import { playSound } from '../../../../utils/sound';
import { ApiChatTracker, nextOffset } from '../../../../utils/apiChat';
import { mobileAssetBase } from '../../../../utils/host';

interface ChatApiResponse {
  peer_connected?: boolean;
  peer_pubkey?: string;
  messages?: ServerMessage[];
}

interface Props {
  order: Order;
  userNick: string;
  takerNick: string;
  takerHashId: string;
  makerHashId: string;
  chatOffset: number;
  error: string;
  lastIndex: number;
  messages: EncryptedChatMessage[];
  setMessages: (
    messages: EncryptedChatMessage[] | ((prev: EncryptedChatMessage[]) => EncryptedChatMessage[]),
  ) => void;
  onSendMessage: (content: string) => Promise<object | void>;
  onSendFile: (file: File) => Promise<void>;
  peerPubKey?: string;
  setPeerPubKey: (peerPubKey: string) => void;
  setError: Dispatch<SetStateAction<string>>;
  setLastIndex: Dispatch<SetStateAction<number>>;
  blossomEnabled: boolean;
  coordinatorUrl?: string;
}

// 0.9.19 (RoboSats c49fe077): the API chat also polls on its own, from the latest index (the
// interval and effects read it through a ref: a stale closure asked from an old offset).
const CHAT_POLL_INTERVAL_MS = 5000;

const audioPath =
  getSettings().client == 'mobile'
    ? `${mobileAssetBase}static/assets/sounds`
    : '/static/assets/sounds';

const EncryptedApiChat: React.FC<Props> = ({
  order,
  userNick,
  takerNick,
  takerHashId,
  makerHashId,
  chatOffset,
  messages,
  peerPubKey,
  error,
  lastIndex,
  setPeerPubKey,
  setMessages,
  onSendMessage,
  onSendFile,
  setError,
  setLastIndex,
  blossomEnabled,
  coordinatorUrl,
}: Props): React.JSX.Element => {
  const { t } = useTranslation();
  const theme = useTheme();
  const { federation } = useContext<UseFederationStoreType>(FederationContext);
  const { garage } = useContext<UseGarageStoreType>(GarageContext);

  const [audio] = useState(() => new Audio(`${audioPath}/chat-open.mp3`));
  const [peerConnected, setPeerConnected] = useState<boolean>(false);
  const [value, setValue] = useState<string>('');
  const [waitingEcho, setWaitingEcho] = useState<boolean>(false);
  const [messageCount, setMessageCount] = useState<number>(0);
  const [serverMessages, setServerMessages] = useState<ServerMessage[]>([]);
  const [uploading, setUploading] = useState<boolean>(false);
  const [imageUrls, setImageUrls] = useState<Record<number, string>>({});
  const [privacyWarningOpen, setPrivacyWarningOpen] = useState<boolean>(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const lastIndexRef = useRef<number>(lastIndex);
  // 0.9.20: each server message is decrypted once (see utils/apiChat), and polls do not overlap
  const trackerRef = useRef<ApiChatTracker>(new ApiChatTracker());
  const pollingRef = useRef<boolean>(false);

  useEffect(() => {
    if (messages.length > messageCount) {
      playSound(audio);
      setMessageCount(messages.length);
    }
  }, [messages, messageCount]);

  useEffect(() => {
    if (serverMessages.length > 0 && peerPubKey !== undefined) {
      trackerRef.current.pending(serverMessages).forEach(onMessage);
    }
  }, [serverMessages, peerPubKey]);

  useEffect(() => {
    // messages already in the list (kept by the trade box) are not decrypted again
    messages.forEach((m) => {
      trackerRef.current.markDone(m.index);
    });
  }, [messages]);

  useEffect(() => {
    lastIndexRef.current = lastIndex;
  }, [lastIndex]);

  useEffect(() => {
    if (chatOffset === 0 || chatOffset > lastIndexRef.current) {
      loadMessages();
    }
  }, [chatOffset]);

  useEffect(() => {
    const interval = setInterval(loadMessages, CHAT_POLL_INTERVAL_MS);
    return () => clearInterval(interval);
  }, []);

  const loadMessages: () => void = () => {
    const shortAlias = garage.getSlot()?.activeOrder?.shortAlias;

    if (!shortAlias) return;

    const url = federation.getCoordinator(shortAlias)?.url ?? '';
    if (!url) return;
    if (pollingRef.current) return;
    pollingRef.current = true;
    apiClient
      .get(url, `/api/chat/?order_id=${order.id}&offset=${lastIndexRef.current}`, {
        tokenSHA256: garage.getSlot()?.getRobot()?.tokenSHA256 ?? '',
      })
      .then((raw) => {
        const results = raw as ChatApiResponse | undefined;
        if (results != null) {
          // the coordinator answered again: drop the error of a request that failed while offline
          setError((e) => (/^(Error: )?Request failed/.test(e) ? '' : e));
          setPeerConnected(results.peer_connected ?? false);
          setPeerPubKey((results.peer_pubkey ?? '').split('\\').join('\n'));
          // only an answer with something new re-runs the decryption effect
          if (trackerRef.current.pending(results.messages).length > 0)
            setServerMessages(results.messages ?? []);
        }
      })
      .catch((error) => {
        setError(error.toString());
        // no answer from the coordinator: we can't tell the peer is still there
        setPeerConnected(false);
      })
      .finally(() => {
        pollingRef.current = false;
      });
  };

  const onMessage = (dataFromServer: ServerMessage): void => {
    const slot = garage.getSlot();
    const robot = slot?.getRobot();
    if (slot && robot && dataFromServer != null) {
      // If we receive an encrypted message
      if (dataFromServer.message.substring(0, 27) === `-----BEGIN PGP MESSAGE-----`) {
        const senderPubKey = dataFromServer.nick === userNick ? robot.pubKey : peerPubKey;
        if (!senderPubKey || !robot.encPrivKey || !slot.token) {
          console.warn('[EncryptedApiChat] skipping decrypt: missing keys or token', {
            hasSenderPubKey: Boolean(senderPubKey),
            hasEncPrivKey: Boolean(robot.encPrivKey),
            hasToken: Boolean(slot.token),
          });
          return;
        }
        const tracker = trackerRef.current;
        tracker.start(dataFromServer.index);
        void decryptMessage(
          dataFromServer.message.split('\\').join('\n'),
          senderPubKey,
          robot.encPrivKey,
          slot.token,
        )
          .catch((err) => {
            // it will not decrypt on the next poll either: shown as such, the chat goes on
            console.warn('[EncryptedApiChat] could not decrypt message', dataFromServer.index, err);
            return {
              decryptedMessage: t('[This message could not be decrypted]'),
              validSignature: false,
            };
          })
          .then((decryptedData) => {
            tracker.finish(dataFromServer.index);
            setLastIndex((prev) => nextOffset(prev, dataFromServer.index));
            setMessages((prev: EncryptedChatMessage[]) => {
              const existingMessage = prev.find((item) => item.index === dataFromServer.index);
              if (existingMessage != null) {
                return prev;
              } else {
                let fileMetadata: ParsedFileMessage | undefined;
                let displayText = decryptedData.decryptedMessage;
                const imgMeta = parseImageMetadataJson(displayText);
                if (imgMeta) {
                  fileMetadata = imgMeta;
                  displayText = t('[Loading Encrypted Image]');
                }

                const message: EncryptedChatMessage = {
                  index: dataFromServer.index,
                  encryptedMessage: dataFromServer.message.split('\\').join('\n'),
                  plainTextMessage: displayText,
                  validSignature: decryptedData.validSignature,
                  userNick: dataFromServer.nick,
                  time: dataFromServer.time,
                  fileMetadata,
                };
                return [...prev, message].sort((a, b) => a.index - b.index);
              }
            });
          });
      } else {
        // not a PGP message: nothing to show, but the poll moves past it
        trackerRef.current.finish(dataFromServer.index);
        setLastIndex((prev) => nextOffset(prev, dataFromServer.index));
      }
    }
  };

  const onButtonClicked = (e: React.FormEvent<HTMLFormElement>): void => {
    const slot = garage.getSlot();
    const robot = slot?.getRobot();

    if (!robot) return;

    if (slot?.token && value.includes(slot.token)) {
      alert(
        `Aye! You just sent your own robot robot.token  to your peer in chat, that's a catastrophic idea! So bad your message was blocked.`,
      );
      setValue('');
    } else {
      setWaitingEcho(true);
      onSendMessage(value)
        .then((raw) => {
          const response = raw as ChatApiResponse | undefined;
          if (response) {
            setPeerConnected(response.peer_connected ?? false);
            if (response.messages != null) {
              setServerMessages(response.messages);
            }
          }
        })
        .finally(() => {
          setWaitingEcho(false);
          setValue('');
        });
    }
    e.preventDefault();
  };

  const clearFileInput = (): void => {
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  };

  const handleAttachClick = (): void => {
    // Clear any previous errors
    setError('');
    setPrivacyWarningOpen(true);
  };

  const handlePrivacyDialogClose = (confirmed: boolean): void => {
    setPrivacyWarningOpen(false);
    if (confirmed) {
      // Trigger file input click - works on both web and Android (with native implementation)
      fileInputRef.current?.click();
    }
  };

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>): void => {
    const file = e.target.files?.[0];
    if (!file) {
      // User cancelled file selection
      clearFileInput();
      return;
    }

    // Validate file size
    const maxSize = 10 * 1024 * 1024; // 10MB
    if (file.size > maxSize) {
      setError(t('File too large. Maximum size is 10MB.'));
      clearFileInput();
      return;
    }

    // Validate file type
    if (!file.type.startsWith('image/')) {
      setError(t('Only image files are allowed.'));
      clearFileInput();
      return;
    }

    // File is valid, proceed with upload
    setError(''); // Clear any previous errors
    setUploading(true);
    onSendFile(file)
      .catch((err) => {
        const errorMessage = err instanceof Error ? err.message : String(err);
        setError(errorMessage);
        console.error('File upload error:', err);
      })
      .finally(() => {
        setUploading(false);
        clearFileInput();
      });
  };

  return (
    <Grid
      container

      spacing={0.5}
      sx={{ alignItems: 'center', justifyContent: 'flex-start', flexDirection: 'column' }}
    >
      <Grid>
        <ChatHeader connected={Boolean(peerPubKey)} peerConnected={peerConnected} />
        <Paper
          elevation={1}
          style={{
            height: '18.42em',
            maxHeight: '18.42em',
            width: '100%',
            overflow: 'auto',
            backgroundColor: theme.palette.background.paper,
          }}
        >
          {messages.map((message, index) => {
            const isTaker = takerNick === message.userNick;
            const userConnected = message.userNick === userNick ? true : peerConnected;

            return (
              <li style={{ listStyleType: 'none' }} key={index}>
                <MessageCard
                  message={message}
                  isTaker={isTaker}
                  userConnected={userConnected}
                  takerNick={takerNick}
                  takerHashId={takerHashId}
                  makerHashId={makerHashId}
                  imageUrls={imageUrls}
                  setImageUrls={setImageUrls}
                  coordinatorUrl={coordinatorUrl}
                />
              </li>
            );
          })}
          <div
            style={{ float: 'left', clear: 'both' }}
            ref={(el) => {
              if (messages.length > messageCount) el?.scrollIntoView();
            }}
          />
        </Paper>
        <form noValidate onSubmit={onButtonClicked} style={{ width: '100%' }}>
          <Grid
            style={{ display: 'flex', width: '100%', marginTop: '8px' }}
            sx={{ alignItems: 'stretch' }}
          >
            <TextField
              label={t('Type a message')}
              variant='standard'
              size='small'
              multiline
              maxRows={8}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey) {
                  onButtonClicked(e as unknown as React.FormEvent<HTMLFormElement>);
                }
              }}
              value={value}
              onChange={(e) => {
                setValue(e.target.value);
              }}
              fullWidth={true}
            />
            <input
              type='file'
              ref={fileInputRef}
              style={{ display: 'none' }}
              accept='image/*'
              onChange={handleFileChange}
            />
            <Tooltip
              title={
                !blossomEnabled
                  ? t('This coordinator does not offer image uploads')
                  : peerPubKey === undefined
                    ? t('Waiting for peer...')
                    : ''
              }
            >
              <span>
                <IconButton
                  disabled={uploading || peerPubKey === undefined || !blossomEnabled}
                  onClick={handleAttachClick}
                  color='primary'
                >
                  {uploading ? <CircularProgress size={24} /> : <AttachFile />}
                </IconButton>
              </span>
            </Tooltip>
            <Button
              disabled={waitingEcho || peerPubKey === undefined}
              type='submit'
              variant='contained'
              color='primary'
              loading={waitingEcho}
            >
              <Send />
            </Button>
          </Grid>
          <Typography color='error' variant='caption'>
            {error}
          </Typography>
        </form>
      </Grid>
      <PrivacyWarningDialog open={privacyWarningOpen} onClose={handlePrivacyDialogClose} />
    </Grid>
  );
};

export default EncryptedApiChat;
