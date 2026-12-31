"""Collaborative cancel requests are cleared when the buyer confirms 'fiat sent' (and when it is
undone), so a cancel after that needs a new request from one side and the other's acceptance."""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from api.logics import Logics
from api.models import Order

S = Order.Status


def make_order(status=S.CHA, maker_asked=False, taker_asked=False):
    maker = SimpleNamespace(id=1, username="maker", robot=SimpleNamespace(id=1))
    taker = SimpleNamespace(id=2, username="taker", robot=SimpleNamespace(id=2))
    logs, saved = [], []
    o = SimpleNamespace(
        id=7, status=status, maker=maker, taker=taker, is_fiat_sent=status == S.FSE,
        reverted_fiat_sent=False, maker_asked_cancel=maker_asked, taker_asked_cancel=taker_asked,
        logs_=logs, saved_=saved,
    )
    o.update_status = lambda st: setattr(o, "status", st)
    o.save = lambda update_fields=None: saved.append(tuple(update_fields or ()))
    o.log = lambda msg, level="INFO": logs.append(msg)
    return o


class Hardening(SimpleTestCase):
    def setUp(self):
        for target, value in (("is_buyer", True), ("is_seller", False)):
            p = patch.object(Logics, target, side_effect=lambda o, u, v=value: (u.id == 1) == v)
            p.start()
            self.addCleanup(p.stop)
        p = patch("api.logics.escrow_flow.is_onchain", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        p = patch("api.logics.nostr_send_order_event")
        p.start()
        self.addCleanup(p.stop)

    def test_fiat_sent_clears_a_pending_request(self):
        o = make_order(taker_asked=True)  # the seller (taker) asked early
        ok, err = Logics.confirm_fiat(o, o.maker)  # the buyer (maker) pays and confirms
        self.assertTrue(ok, err)
        self.assertEqual(o.status, S.FSE)
        self.assertFalse(o.maker_asked_cancel or o.taker_asked_cancel)
        self.assertTrue(any("cleared" in m for m in o.logs_))

    def test_undo_fiat_sent_cannot_revive_an_old_request(self):
        o = make_order(maker_asked=True)  # the buyer (maker) asked early, then paid anyway
        Logics.confirm_fiat(o, o.maker)
        ok, err = Logics.undo_confirm_fiat_sent(o, o.maker)
        self.assertTrue(ok, err)
        self.assertEqual(o.status, S.CHA)
        # the seller's cancel is now only a new request, not the acceptance of the old one
        with patch.object(Logics, "collaborative_cancel") as collab, patch.object(Logics, "_tell_collab_asked"):
            ok, err = Logics.cancel_order(o, o.taker)
        self.assertTrue(ok, err)
        collab.assert_not_called()
        self.assertTrue(o.taker_asked_cancel)
        self.assertFalse(o.maker_asked_cancel)
        self.assertEqual(o.status, S.CHA)

    def test_cancel_is_still_refused_after_fiat_sent(self):
        o = make_order(status=S.FSE, maker_asked=True)
        with patch.object(Logics, "collaborative_cancel") as collab:
            ok, err = Logics.cancel_order(o, o.taker)
        self.assertFalse(ok)
        self.assertEqual(err["error_code"], 1021)
        collab.assert_not_called()

    def test_without_requests_nothing_is_saved_for_them(self):
        o = make_order()
        Logics.confirm_fiat(o, o.maker)
        self.assertNotIn(("maker_asked_cancel", "taker_asked_cancel"), o.saved_)

    def test_a_request_in_chat_is_still_accepted_by_the_other_side(self):
        o = make_order(maker_asked=True)
        with patch.object(Logics, "collaborative_cancel") as collab:
            ok, err = Logics.cancel_order(o, o.taker)
        self.assertTrue(ok, err)
        collab.assert_called_once_with(o)
