"""Roblosats 0.9.23: the Telegram notices say whether the order's BTC moves over Lightning or on
chain (Kilombino TG 20313)."""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from api.models import Order
from api.notifications import Notifications, btc_way_tag


class BtcWayTag(TestCase):
    def test_tags(self):
        self.assertEqual(btc_way_tag(SimpleNamespace(escrow_type=Order.EscrowTypes.LIGHTNING)), "⚡ Lightning ·")
        self.assertEqual(btc_way_tag(SimpleNamespace(escrow_type=Order.EscrowTypes.ONCHAIN, taker_lightning=False)), "⛓️ on-chain ·")
        self.assertEqual(btc_way_tag(SimpleNamespace(escrow_type=Order.EscrowTypes.ONCHAIN, taker_lightning=True)),
                         "⛓️ on-chain · ⚡ taken with Lightning ·")
        self.assertEqual(btc_way_tag(None), "")

    def test_the_telegram_text_carries_it_and_the_stored_notice_does_not(self):
        n = Notifications.__new__(Notifications)
        robot = SimpleNamespace(nostr_pubkey=None, telegram_enabled=True, telegram_chat_id="1", webhook_enabled=False)
        order = SimpleNamespace(id=7, escrow_type=Order.EscrowTypes.ONCHAIN, taker_lightning=False)
        with patch.object(Notifications, "save_message") as save, patch.object(Notifications, "send_telegram_message") as tg:
            n.send_message(order, robot, "✅ Your order 7 was taken", "link")
        tg.assert_called_once_with("1", "⛓️ on-chain · ✅ Your order 7 was taken", "link")
        self.assertEqual(save.call_args.args[2], "✅ Your order 7 was taken")
