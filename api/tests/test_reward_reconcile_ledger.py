"""reconcile_reward_withdrawals refunds through the Roblosats reward ledger."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from api.logics import Logics, ledger_add, ledger_amount, ledger_backed
from api.models import LNPayment, Robot


def _payment(user, h, sats, ppm=0, budget=0, age=3600):
    escrow, _ = User.objects.get_or_create(username="escrow-test")
    now = timezone.now()
    return LNPayment.objects.create(
        concept=LNPayment.Concepts.WITHREWA,
        type=LNPayment.Types.NORM,
        sender=escrow,
        receiver=user,
        status=LNPayment.Status.VALIDI,
        invoice=f"inv-{h}",
        num_satoshis=sats,
        routing_budget_ppm=ppm,
        routing_budget_sats=budget,
        payment_hash=h,
        created_at=now - timedelta(seconds=age),
        expires_at=now - timedelta(seconds=age - 60),
    )


class ReconcileLedgerTest(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="rec-robot")
        self.robot = Robot.objects.get(user=self.user)

    def _run(self, status, **extra):
        node = {"status": status, "failure_reason": 2, "fee": 1.0, "preimage": "ab"}
        node.update(extra)
        with patch("api.logics.LNNode.track_payment", return_value=node):
            return Logics.reconcile_reward_withdrawals()

    def test_failed_refunds_exact_ledger_withdrawal_once(self):
        h = "a" * 64
        ledger_add(self.robot.pk, 1000, "test", "seed:1")
        ledger_add(self.robot.pk, -1000, "withdraw", f"withdraw:{h}")
        _payment(self.user, h, 990, ppm=10000, budget=10)
        res = self._run(LNPayment.Status.FAILRO)
        self.assertEqual(res[h], "failed, 1000 Sats refunded")
        self.robot.refresh_from_db()
        self.assertEqual(self.robot.earned_rewards, 1000)
        self.assertEqual(ledger_amount(f"withdraw_refund:{h}"), 1000)
        self.assertEqual(ledger_backed(self.robot.pk)[0] + ledger_backed(self.robot.pk)[1], 1000)
        self.assertEqual(LNPayment.objects.get(pk=h).status, LNPayment.Status.FAILRO)
        # a second run touches nothing
        self.assertEqual(self._run(LNPayment.Status.FAILRO), {})
        self.robot.refresh_from_db()
        self.assertEqual(self.robot.earned_rewards, 1000)

    def test_already_refunded_by_hand_is_not_refunded_twice(self):
        h = "b" * 64
        ledger_add(self.robot.pk, -500, "withdraw", f"withdraw:{h}")
        ledger_add(self.robot.pk, 500, "withdraw_refund", f"withdraw_refund:{h}")
        _payment(self.user, h, 500)
        res = self._run(LNPayment.Status.FAILRO)
        self.assertEqual(res[h], "failed, already refunded")
        self.robot.refresh_from_db()
        self.assertEqual(self.robot.earned_rewards, 0)

    def test_pre_ledger_withdrawal_refunds_upstream_amount_into_ledger(self):
        h = "c" * 64
        _payment(self.user, h, 300)
        res = self._run(None)  # never initiated + expired -> FAILRO
        self.assertEqual(res[h], "failed, 300 Sats refunded")
        self.assertEqual(ledger_amount(f"withdraw_refund:{h}"), 300)
        self.robot.refresh_from_db()
        self.assertEqual(self.robot.earned_rewards, 300)

    def test_succeeded_counts_claimed_and_keeps_ledger(self):
        h = "d" * 64
        ledger_add(self.robot.pk, -700, "withdraw", f"withdraw:{h}")
        _payment(self.user, h, 700)
        res = self._run(LNPayment.Status.SUCCED)
        self.assertEqual(res[h], "succeeded")
        self.robot.refresh_from_db()
        self.assertEqual((self.robot.earned_rewards, self.robot.claimed_rewards), (0, 700))
        self.assertEqual(ledger_amount(f"withdraw_refund:{h}"), 0)

    def test_after_seconds_gate(self):
        h = "e" * 64
        _payment(self.user, h, 300)
        with patch.dict("os.environ", {"REWARD_RECONCILE_AFTER_SECONDS": "3153600000"}):
            self.assertEqual(self._run(None), {})
        self.assertEqual(LNPayment.objects.get(pk=h).status, LNPayment.Status.VALIDI)
