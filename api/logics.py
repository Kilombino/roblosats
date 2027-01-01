import math
from decimal import Decimal
from contextlib import contextmanager
from datetime import timedelta

from decouple import config, Csv
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.db.models import F, Q, Sum
from django.utils import timezone
from django.utils.html import format_html
from django.db import connection, transaction

from api.escrow import flow as escrow_flow
from api import hybrid_swap
from api.lightning.node import LNNode
from api.errors import new_error
from api.models import (
    Currency,
    LNPayment,
    MarketTick,
    OnchainPayment,
    Order,
    TakeOrder,
    Robot,
)
from api.tasks import send_devfund_donation, send_notification, nostr_send_order_event
from api.utils import get_minning_fee, validate_onchain_address, location_country

FEE = float(config("FEE"))
MAKER_FEE_SPLIT = float(config("MAKER_FEE_SPLIT"))

ESCROW_USERNAME = config("ESCROW_USERNAME")
PENALTY_TIMEOUT = int(config("PENALTY_TIMEOUT"))

MIN_ORDER_SIZE = config("MIN_ORDER_SIZE", cast=int, default=20_000)
MAX_ORDER_SIZE = config("MAX_ORDER_SIZE", cast=int, default=500_000)

EXP_MAKER_BOND_INVOICE = int(config("EXP_MAKER_BOND_INVOICE"))
EXP_TAKER_BOND_INVOICE = int(config("EXP_TAKER_BOND_INVOICE"))

BLOCK_TIME = float(config("BLOCK_TIME"))
MAX_MINING_NETWORK_SPEEDUP_EXPECTED = float(
    config("MAX_MINING_NETWORK_SPEEDUP_EXPECTED")
)

GEOBLOCKED_COUNTRIES = config("GEOBLOCKED_COUNTRIES", cast=Csv(), default="")



def acquire_order_lock(order_id, space=7391):
    if connection.vendor != "postgresql":
        raise ImproperlyConfigured("order_lock needs PostgreSQL (pg_advisory_lock)")
    with connection.cursor() as c:
        c.execute("SELECT pg_advisory_lock(%s, %s)", [space, int(order_id)])


def release_order_lock(order_id, space=7391):
    with connection.cursor() as c:
        c.execute("SELECT pg_advisory_unlock(%s, %s)", [space, int(order_id)])


def payout_min_fee_rate():
    """0.9.10: lowest sat/vB for an onchain swap payout (PAYOUT_MIN_FEE_RATE, default 1).
    LND's SendCoins takes whole sat/vB and lifts 1 to its own floor of 253 sat/kw."""
    return max(1.0, config("PAYOUT_MIN_FEE_RATE", cast=float, default=1.0))


@contextmanager
def order_lock(order_id, space=7391):
    """Serializes everything done to one order (user actions and expiry) with a
    PostgreSQL session advisory lock. Unlike select_for_update it needs no
    surrounding transaction, so each step is still committed as it happens: a
    payment already sent can never be rolled back in the database by an error
    later in the same request. Re-entrant within one connection, and released
    by PostgreSQL if the process dies. space=7392 is used for robots."""
    acquire_order_lock(order_id, space)
    try:
        yield
    finally:
        release_order_lock(order_id, space)


# Reward ledger (23 oct 2026). Robot.earned_rewards is only a cached number: any bug
# that inflates it (the concurrent-cancel exploit did) used to be withdrawable as is.
# Every credit and withdrawal is now also an append-only row with a unique
# fingerprint, so the same bond can never be credited twice whatever the request
# interleaving, and a withdrawal pays at most what the ledger backs.
LEDGER_TABLE = "coord_reward_ledger"


def ensure_ledger():
    """Creates the ledger the first time. Balances that already exist then are
    recorded once as 'opening' rows; nothing else is ever backed implicitly."""
    # Checked on every call (one cheap query) rather than cached in the process: a
    # cached flag outlives a rolled-back transaction that had created the table
    # (every Django TestCase does that), and later calls then fail on a missing table.
    with connection.cursor() as c:
        c.execute("SELECT to_regclass(%s)", [LEDGER_TABLE])
        if c.fetchone()[0] is not None:
            return
    with transaction.atomic(), connection.cursor() as c:
        c.execute("SELECT pg_advisory_xact_lock(7393, 0)")
        c.execute("SELECT to_regclass(%s)", [LEDGER_TABLE])
        if c.fetchone()[0] is None:
            c.execute(
                f"""
                CREATE TABLE {LEDGER_TABLE} (
                    id bigserial PRIMARY KEY,
                    robot_id integer NOT NULL,
                    order_id integer,
                    kind text NOT NULL,
                    amount bigint NOT NULL,
                    fingerprint text NOT NULL UNIQUE,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    available_at timestamptz NOT NULL DEFAULT now(),
                    note text NOT NULL DEFAULT ''
                );
                CREATE INDEX {LEDGER_TABLE}_robot ON {LEDGER_TABLE} (robot_id);
                CREATE FUNCTION {LEDGER_TABLE}_append_only() RETURNS trigger AS $$
                BEGIN RAISE EXCEPTION '{LEDGER_TABLE} is append-only'; END
                $$ LANGUAGE plpgsql;
                CREATE TRIGGER {LEDGER_TABLE}_no_change BEFORE UPDATE OR DELETE
                    ON {LEDGER_TABLE} FOR EACH ROW
                    EXECUTE FUNCTION {LEDGER_TABLE}_append_only();
                CREATE TRIGGER {LEDGER_TABLE}_no_truncate BEFORE TRUNCATE
                    ON {LEDGER_TABLE} FOR EACH STATEMENT
                    EXECUTE FUNCTION {LEDGER_TABLE}_append_only();
                INSERT INTO {LEDGER_TABLE} (robot_id, kind, amount, fingerprint, note)
                    SELECT id, 'opening', earned_rewards, 'opening:' || id,
                           'balance when the ledger was created'
                    FROM api_robot WHERE earned_rewards > 0;
                """
            )


SELF_INVOICE_ERROR = (
    "This invoice comes from the coordinator's own node: use an invoice from "
    "another Lightning wallet"
)


def ledger_add(robot_id, amount, kind, fingerprint, order_id=None, note="", delay=0):
    """Appends one row; False if the fingerprint is already there (nothing written)."""
    ensure_ledger()
    with connection.cursor() as c:
        c.execute(
            f"""INSERT INTO {LEDGER_TABLE}
                (robot_id, order_id, kind, amount, fingerprint, note, available_at)
                VALUES (%s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))
                ON CONFLICT (fingerprint) DO NOTHING RETURNING id""",
            [robot_id, order_id, kind, int(amount), fingerprint, note, int(delay)],
        )
        return c.fetchone() is not None


def ledger_credit(robot, amount, kind, fingerprint, order_id=None, note=""):
    """Credits a reward once per fingerprint: ledger row and balance together."""
    delay = config("REWARD_WITHDRAW_DELAY", cast=int, default=0)
    with transaction.atomic():
        if not ledger_add(robot.pk, amount, kind, fingerprint, order_id, note, delay):
            return False
        Robot.objects.filter(pk=robot.pk).update(
            earned_rewards=F("earned_rewards") + int(amount)
        )
        if order_id and int(amount) > 0:  # 0.9.4: the robot is told about its reward

            def tell():
                try:
                    from api import step_alerts

                    step_alerts.on_reward(robot, int(amount), order_id, delay)
                except Exception:
                    pass

            transaction.on_commit(tell)
    return True


def ledger_amount(fingerprint):
    """The amount of the ledger row with this fingerprint (0 if there is none)."""
    ensure_ledger()
    with connection.cursor() as c:
        c.execute(
            f"SELECT amount FROM {LEDGER_TABLE} WHERE fingerprint = %s", [fingerprint]
        )
        row = c.fetchone()
    return int(row[0]) if row else 0


def ledger_backed(robot_id):
    """(withdrawable now, still waiting) according to the ledger."""
    ensure_ledger()
    with connection.cursor() as c:
        c.execute(
            f"""SELECT COALESCE(SUM(amount) FILTER (WHERE available_at <= now()), 0),
                       COALESCE(SUM(amount) FILTER (WHERE available_at > now()), 0)
                FROM {LEDGER_TABLE} WHERE robot_id = %s""",
            [robot_id],
        )
        now, waiting = c.fetchone()
    return int(now), int(waiting)


def ledger_withdrawn_24h(robot_id=None):
    """Net sats withdrawn in the last 24 h by one robot, or by all of them (None)."""
    ensure_ledger()
    with connection.cursor() as c:
        c.execute(
            f"""SELECT COALESCE(-SUM(amount), 0) FROM {LEDGER_TABLE}
                WHERE (%s IS NULL OR robot_id = %s)
                AND kind IN ('withdraw', 'withdraw_refund')
                AND created_at > now() - interval '24 hours'""",
            [robot_id, robot_id],
        )
        return int(c.fetchone()[0])


def ledger_last_withdrawal(robot_id):
    """When the robot last withdrew (a withdrawal later refunded does not count)."""
    ensure_ledger()
    with connection.cursor() as c:
        c.execute(
            f"""SELECT MAX(w.created_at) FROM {LEDGER_TABLE} w
                WHERE w.robot_id = %s AND w.kind = 'withdraw'
                AND NOT EXISTS (SELECT 1 FROM {LEDGER_TABLE} r
                    WHERE r.fingerprint = 'withdraw_refund:' || substr(w.fingerprint, 10))""",
            [robot_id],
        )
        return c.fetchone()[0]


def withdrawable_rewards(robot):
    """What a robot can withdraw now: its balance, capped by the ledger (only rows
    already available), by REWARD_WITHDRAW_DAILY_MAX, by REWARD_WITHDRAW_GLOBAL_DAILY_MAX
    (all robots together) and nothing during REWARD_WITHDRAW_COOLDOWN seconds after its
    last withdrawal. Also shown in the app, so the invoice the user makes matches what
    will be paid."""
    backed, waiting = ledger_backed(robot.pk)
    sats = min(robot.earned_rewards, backed)
    if robot.earned_rewards > backed + waiting:
        print(
            f"REWARD LEDGER MISMATCH Robot({robot.pk}) balance "
            f"{robot.earned_rewards} > ledger {backed + waiting}",
            flush=True,
        )
    daily_max = config("REWARD_WITHDRAW_DAILY_MAX", cast=int, default=0)
    if daily_max:
        sats = min(sats, daily_max - ledger_withdrawn_24h(robot.pk))
    # A circuit breaker for bugs nobody knows of yet: whatever inflates balances,
    # no more than this leaves the coordinator as rewards in a day.
    global_max = config("REWARD_WITHDRAW_GLOBAL_DAILY_MAX", cast=int, default=0)
    if global_max:
        sats = min(sats, global_max - ledger_withdrawn_24h())
    cooldown = config("REWARD_WITHDRAW_COOLDOWN", cast=int, default=0)
    if cooldown:
        last = ledger_last_withdrawal(robot.pk)
        if last and timezone.now() - last < timedelta(seconds=cooldown):
            sats = 0
    return max(int(sats), 0)


def _freed_at(rows, excess):
    """When enough of these (created_at, sats) withdrawals, oldest first, leave the
    24-hour window to free [excess] Sats; None if they never do."""
    freed = 0
    for created_at, sats in rows:
        freed += sats
        if freed >= excess:
            return created_at + timedelta(hours=24)
    return None


def rewards_wait(robot):
    """(Sats waiting, when they can be withdrawn) for a robot that can't withdraw now,
    so the app can say when to come back. The time is the latest of the limits that
    hold it back; None when nothing is coming."""
    backed, waiting = ledger_backed(robot.pk)
    sats = min(robot.earned_rewards, backed + waiting)
    if sats < 1:
        return 0, None
    times = []
    if min(robot.earned_rewards, backed) < 1:
        with connection.cursor() as c:
            c.execute(
                f"""SELECT MIN(available_at) FROM {LEDGER_TABLE}
                    WHERE robot_id = %s AND amount > 0 AND available_at > now()""",
                [robot.pk],
            )
            first = c.fetchone()[0]
        if first is None:
            return sats, None
        times.append(first)
    cooldown = config("REWARD_WITHDRAW_COOLDOWN", cast=int, default=0)
    if cooldown:
        last = ledger_last_withdrawal(robot.pk)
        if last and timezone.now() - last < timedelta(seconds=cooldown):
            times.append(last + timedelta(seconds=cooldown))
    for robot_id, cap in (
        (robot.pk, config("REWARD_WITHDRAW_DAILY_MAX", cast=int, default=0)),
        (None, config("REWARD_WITHDRAW_GLOBAL_DAILY_MAX", cast=int, default=0)),
    ):
        if cap and cap - ledger_withdrawn_24h(robot_id) < 1:
            with connection.cursor() as c:
                c.execute(
                    f"""SELECT created_at, -amount FROM {LEDGER_TABLE}
                        WHERE (%s IS NULL OR robot_id = %s) AND kind = 'withdraw'
                        AND created_at > now() - interval '24 hours'
                        ORDER BY created_at""",
                    [robot_id, robot_id],
                )
                at = _freed_at(c.fetchall(), ledger_withdrawn_24h(robot_id) - cap + 1)
            if at is None:
                return sats, None
            times.append(at)
    return sats, (max(times) if times else None)


def payout_problem(lnpayment):
    """Why a buyer payout must not be sent now, or None. Checked right before every
    attempt, against LND and not only the database: the escrow that backs it must be
    settled in LND and cover it, and PAYOUT_MAX_SATS (if set) caps a single payout."""
    if lnpayment.concept != LNPayment.Concepts.PAYBUYER:
        return "not a buyer payout"
    order = Order.objects.filter(payout=lnpayment).first()
    if order is None:
        return "no order has this payout"
    if order.status not in (Order.Status.PAY, Order.Status.FAI):
        return f"order status is {order.get_status_display()}"
    if order.is_swap is True:
        return "the buyer switched to an onchain payout"
    if lnpayment.status not in (LNPayment.Status.FLIGHT, LNPayment.Status.FAILRO):
        return f"payout status is {lnpayment.get_status_display()}"
    escrow = order.trade_escrow
    if escrow is None or escrow.status != LNPayment.Status.SETLED:
        return "the trade escrow is not settled"
    if escrow.num_satoshis < lnpayment.num_satoshis:
        return f"payout {lnpayment.num_satoshis} > escrow {escrow.num_satoshis}"
    cap = config("PAYOUT_MAX_SATS", cast=int, default=0)
    if cap and lnpayment.num_satoshis > cap:
        return f"payout {lnpayment.num_satoshis} is over PAYOUT_MAX_SATS ({cap})"
    try:
        if not LNNode.double_check_htlc_is_settled(escrow.payment_hash):
            return "the lightning node does not show the trade escrow as settled"
    except Exception as e:
        return f"could not check the escrow in the lightning node ({e})"
    return None


class Logics:
    @classmethod
    def validate_already_maker_or_taker(cls, user):
        """Validates if a use is already not part of an active order"""

        active_order_status = [
            Order.Status.WFB,
            Order.Status.PUB,
            Order.Status.PAU,
            Order.Status.TAK,
            Order.Status.WF2,
            Order.Status.WFE,
            Order.Status.WFI,
            Order.Status.CHA,
            Order.Status.FSE,
            Order.Status.DIS,
            Order.Status.WFR,
        ]
        """Checks if the user is already partipant of an active order"""
        queryset_maker = Order.objects.filter(
            maker=user, status__in=active_order_status
        )
        if queryset_maker.exists():
            return (
                False,
                new_error(1000),
                queryset_maker[0],
            )

        queryset_taker = Order.objects.filter(
            taker=user, status__in=active_order_status
        )
        queryset_pretaker = TakeOrder.objects.filter(
            taker=user, expires_at__gt=timezone.now()
        )
        if queryset_taker.exists():
            return (
                False,
                new_error(1001),
                queryset_taker[0],
            )
        elif queryset_pretaker.exists():
            return (
                False,
                new_error(1002),
                queryset_pretaker[0].order,
            )

        # Edge case when the user is in an order that is failing payment and he is the buyer
        queryset = Order.objects.filter(
            Q(maker=user) | Q(taker=user),
            status__in=[Order.Status.FAI, Order.Status.PAY],
        )
        if queryset.exists():
            order = queryset[0]
            if cls.is_buyer(order, user):
                return (
                    False,
                    new_error(1003),
                    order,
                )

        return True, None, None

    @classmethod
    def validate_order_size(cls, order):
        """Validates if order size in Sats is within limits at t0"""
        if not order.has_range:
            if order.t0_satoshis > MAX_ORDER_SIZE:
                return False, new_error(
                    1004,
                    {
                        "order_amount": order.t0_satoshis,
                        "max_order_size": MAX_ORDER_SIZE,
                    },
                )
            if order.t0_satoshis < MIN_ORDER_SIZE:
                return False, new_error(
                    1005,
                    {
                        "order_amount": order.t0_satoshis,
                        "min_order_size": MIN_ORDER_SIZE,
                    },
                )
        elif order.has_range:
            min_sats = cls.sats_for_amount(order, order.min_amount)
            max_sats = cls.sats_for_amount(order, order.max_amount)
            if min_sats > max_sats / 1.5:
                return False, new_error(1006)
            elif max_sats > MAX_ORDER_SIZE:
                return False, new_error(
                    1007, {"max_sats": int(max_sats), "max_order_size": MAX_ORDER_SIZE}
                )
            elif min_sats < MIN_ORDER_SIZE:
                return False, new_error(
                    1008, {"min_sats": int(min_sats), "min_order_size": MIN_ORDER_SIZE}
                )
            elif min_sats < max_sats / 15:
                return False, new_error(1009)

        return True, None

    @classmethod
    def validate_location(cls, order) -> bool:
        if not (order.latitude or order.longitude):
            return True, None

        country = location_country(order.longitude, order.latitude)
        if country in GEOBLOCKED_COUNTRIES:
            return False, new_error(1010, {"country": country})
        else:
            return True, None

    def validate_amount_within_range(order, amount):
        if amount > float(order.max_amount) or amount < float(order.min_amount):
            return False, new_error(1011)

        return True, None

    def user_activity_status(last_seen):
        if last_seen > (timezone.now() - timedelta(minutes=2)):
            return "Active"
        elif last_seen > (timezone.now() - timedelta(minutes=10)):
            return "Seen recently"
        else:
            return "Inactive"

    @classmethod
    def take(cls, order, user, amount=None, lightning=False, onchain=False):
        is_penalized, time_out = cls.is_penalized(user)
        take_order = TakeOrder.objects.filter(
            taker=user, order=order, expires_at__gt=timezone.now()
        )
        if is_penalized:
            return False, new_error(1012, {"time_out": time_out})
        elif take_order.exists():
            order.log(
                f"Order already Pre-Taken by Robot({user.robot.id},{user.username}) for {order.amount} fiat units"
            )
            return True, None
        else:
            # Mixta C/D (26 nov 2026): a Lightning order taken with an onchain bond gets the
            # onchain window for its bond (pushed to 3 h after it is seen in the mempool).
            onchain_take = bool(onchain) and not escrow_flow.is_onchain(order)
            take_secs = (
                config("ESCROW_BOND_SECONDS", cast=int, default=3 * 3600)
                if onchain_take
                else order.t_to_expire(Order.Status.TAK)
            )
            take_order = TakeOrder.objects.create(
                taker=user,
                order=order,
                lightning=bool(lightning) and escrow_flow.is_onchain(order),
                onchain=onchain_take,
                expires_at=timezone.now() + timedelta(seconds=take_secs),
            )

            if order.has_range:
                take_order.amount = amount
            else:
                take_order.amount = order.amount
            take_order.save(update_fields=["amount"])
            try:  # 0.9.4: an onchain take gives hours for the bond: tell both robots
                from api import step_alerts

                step_alerts.on_take_started(order, take_order)
            except Exception:
                pass

            order.log(
                f"Pre-Taken by Robot({user.robot.id},{user.username}) for {order.amount} fiat units"
            )
            return True, None

    def is_buyer(order, user):
        is_maker = order.maker == user
        is_taker = order.taker == user
        is_pretaker = TakeOrder.objects.filter(
            taker=user, order=order, expires_at__gt=timezone.now()
        ).exists()
        return (is_maker and order.type == Order.Types.BUY) or (
            (is_pretaker or is_taker) and order.type == Order.Types.SELL
        )

    def is_seller(order, user):
        is_maker = order.maker == user
        is_taker = order.taker == user
        is_pretaker = TakeOrder.objects.filter(
            taker=user, order=order, expires_at__gt=timezone.now()
        ).exists()
        return (is_maker and order.type == Order.Types.SELL) or (
            (is_pretaker or is_taker) and order.type == Order.Types.BUY
        )

    def calc_sats(amount, exchange_rate, premium):
        exchange_rate = float(exchange_rate or 0)
        premium_rate = exchange_rate * (1 + float(premium or 0) / 100)
        if premium_rate <= 0:
            # No market price (feed down or currency never priced): no sats at market.
            # make rejects such relative orders; fixed-price orders never come here.
            return 0
        return (float(amount) / premium_rate) * 100 * 1000 * 1000

    # --- Fixed price (Roblosats rl31-beta17) ---------------------------------------------
    # The maker sets the price per BTC (order.fixed_price, in the order's currency: fiat, or
    # Spamcoin for currency 1000). The sats are amount / fixed_price, so nothing about the
    # order needs the coordinator's exchange rate; the premium against the market is only
    # shown, and only when there is a market price.
    PREMIUM_MIN, PREMIUM_MAX = -99.99, 999  # Order.premium / MarketTick.premium: 5 digits

    @staticmethod
    def is_fixed_price(order):
        fp = order.fixed_price
        return isinstance(fp, (int, float, Decimal)) and fp > 0

    @staticmethod
    def market_rate(currency):
        """The coordinator's price for the currency, or 0 when it has none."""
        try:
            rate = float(currency.exchange_rate or 0)
        except (TypeError, ValueError):
            return 0
        return rate if rate > 0 and math.isfinite(rate) else 0

    # --- "丰 sat" orders (Roblosats rl31-beta19) ---------------------------------------------
    # The amount is in sats; what is paid in exchange is sats × price per BTC in the order's
    # currency: the fixed price, else the price frozen when the taker's bond locked, else the
    # market price + premium (None without a market price).
    @classmethod
    def price_per_btc(cls, order):
        if cls.is_fixed_price(order):
            return float(order.fixed_price)
        if order.contract_price and order.contract_price > 0:
            return float(order.contract_price)
        rate = cls.market_rate(order.currency)
        if not rate:
            return None
        return rate * (1 + float(order.premium or 0) / 100)

    @classmethod
    def exchange_total(cls, order, sats):
        """What is paid in exchange for 'sats' of a sats order, in the order's currency."""
        price = cls.price_per_btc(order)
        if price is None or sats is None:
            return None
        return round(float(sats) / 100_000_000 * price, 8)

    @classmethod
    def fiat_of(cls, order):
        """The amount paid in exchange (the order's currency): order.amount, or for a sats order
        its sats × price."""
        if getattr(order, "sats_denominated", False) is True:
            return cls.exchange_total(order, order.last_satoshis or order.amount)
        return order.amount

    @classmethod
    def lock_contract_price(cls, order):
        """A sats order at market price + premium: the price is final when the trade amount is."""
        if getattr(order, "sats_denominated", False) is True and not cls.is_fixed_price(order):
            price = cls.price_per_btc(order)
            if price:
                order.contract_price = Decimal(str(round(price, 8)))

    @classmethod
    def sats_for_amount(cls, order, amount):
        if getattr(order, "sats_denominated", False) is True:
            return float(amount)
        if cls.is_fixed_price(order):
            return float(amount) / float(order.fixed_price) * 100_000_000
        return cls.calc_sats(amount, order.currency.exchange_rate, order.premium)

    @classmethod
    def clamp_premium(cls, premium):
        return max(cls.PREMIUM_MIN, min(cls.PREMIUM_MAX, round(float(premium), 2)))

    @classmethod
    def fixed_price_premium(cls, order):
        """The fixed price against the market price in %, or None without a market price."""
        rate = cls.market_rate(order.currency)
        if not rate:
            return None
        return cls.clamp_premium((float(order.fixed_price) / rate - 1) * 100)

    SPAMCOIN_CURRENCY = 1000

    @classmethod
    def spamcoin_sats(cls, order):
        if "spamcoin" not in (order.payment_method or "").lower():
            return None
        if order.currency.currency == cls.SPAMCOIN_CURRENCY:
            if getattr(order, "sats_denominated", False) is True:
                total = cls.exchange_total(order, order.last_satoshis or order.amount)
                return None if total is None else round(total * 100_000_000)
            return round(float(order.amount) * 100_000_000)
        try:
            ratio = Currency.objects.get(currency=cls.SPAMCOIN_CURRENCY).exchange_rate
        except Currency.DoesNotExist:
            return None
        if not ratio or not order.last_satoshis:
            return None
        return round(order.last_satoshis * float(ratio))

    @classmethod
    def satoshis_now(cls, order, take_amount=None):
        """checks trade amount in sats"""
        if getattr(order, "sats_denominated", False) is True:
            if take_amount is not None:
                amount = take_amount
            else:
                amount = order.amount if order.amount is not None else order.max_amount
            return int(Decimal(str(amount)))
        if cls.is_fixed_price(order):
            if take_amount is not None:
                amount = take_amount
            else:
                amount = order.amount if order.amount is not None else order.max_amount
            satoshis_now = cls.sats_for_amount(order, amount)
        elif order.is_explicit:
            satoshis_now = order.satoshis
        else:
            if take_amount is not None:
                amount = take_amount
            else:
                amount = order.amount if order.amount is not None else order.max_amount

            satoshis_now = cls.calc_sats(
                amount, order.currency.exchange_rate, order.premium
            )
        return int(satoshis_now)

    @classmethod
    def price_and_premium_now(cls, order):
        """computes order price and premium with current rates"""
        if cls.is_fixed_price(order):
            # The maker's price as it is; the premium is None without a market price.
            return float(order.fixed_price), cls.fixed_price_premium(order)
        if getattr(order, "sats_denominated", False) is True:
            price = cls.price_per_btc(order)
            return (round(price, 8) if price else 0), float(order.premium or 0)
        exchange_rate = cls.market_rate(order.currency)
        if not order.is_explicit:
            premium = order.premium
            price = exchange_rate * (1 + float(premium) / 100)
        else:
            amount = order.amount if not order.has_range else order.max_amount
            order_rate = float(amount) / (float(order.satoshis) / 100_000_000)
            premium = (order_rate / exchange_rate - 1) if exchange_rate else 0
            premium = int(premium * 10_000) / 100  # 2 decimals left
            price = order_rate

        if not price or price <= 0:
            return 0, premium
        significant_digits = 5
        price = round(
            price, significant_digits - int(math.floor(math.log10(abs(price)))) - 1
        )

        return price, premium

    @classmethod
    def take_order_expires(cls, take_order):
        if take_order.expires_at > timezone.now():
            take_order.expires_at = timezone.now()
            take_order.save(update_fields=["expires_at"])
        cls.cancel_bond(take_order.taker_bond)
        if take_order.taker:
            # 0.9.8: by the take itself, also when the order became a Lightning order since
            # (case B): the bond of a take that lost the race stayed "waiting" forever.
            escrow_flow.release_take_bond(take_order)

    @classmethod
    def order_expires(cls, order):
        """General cases when time runs out.

        Runs under the order's lock (order_lock) so it can't interleave with a user
        action (cancel, confirm...) on the same order: otherwise a cancel sent
        right at the expiry time could slash and reward twice.
        """
        with order_lock(order.pk):
            order.refresh_from_db()
            return cls._order_expires_locked(order)

    @classmethod
    def _order_expires_locked(cls, order):

        # Do not change order status if an order in any with
        # any of these status is sent to expire here
        does_not_expire = [
            Order.Status.UCA,
            Order.Status.EXP,
            Order.Status.TLD,
            Order.Status.DIS,
            Order.Status.CCA,
            Order.Status.PAY,
            Order.Status.SUC,
            Order.Status.FAI,
            Order.Status.MLD,
        ]

        # in any case, if order is_swap and there is an onchain_payment, cancel it.
        if order.status not in does_not_expire:
            cls.cancel_onchain_payment(order)

        if order.status in does_not_expire:
            return False

        elif order.status == Order.Status.WFB:
            order.update_status(Order.Status.EXP)
            order.expiry_reason = Order.ExpiryReasons.NMBOND
            cls.cancel_bond(order.maker_bond)
            if escrow_flow.is_onchain(order):
                escrow_flow.release_bond(order, "maker")
            order.save(update_fields=["expiry_reason"])

            order.log("Order expired while waiting for maker bond")
            order.log("Maker bond was cancelled")

            return True

        elif order.status in [Order.Status.PUB, Order.Status.PAU]:
            cls.return_bond(order.maker_bond)
            if escrow_flow.is_onchain(order):
                escrow_flow.release_bond(order, "maker")
            order.update_status(Order.Status.EXP)
            order.expiry_reason = Order.ExpiryReasons.NTAKEN

            take_orders_queryset = TakeOrder.objects.filter(order=order)
            for idx, take_order in enumerate(take_orders_queryset):
                cls.take_order_expires(take_order)

            order.save(update_fields=["expiry_reason"])

            send_notification.delay(order_id=order.id, message="order_expired_untaken")

            nostr_send_order_event.delay(order_id=order.id)

            order.log("Order expired while public or paused")
            order.log("Maker bond was **unlocked**")

            return True

        elif order.status in (Order.Status.WF2, Order.Status.WFE) and escrow_flow.is_onchain(order):
            return escrow_flow.expire_funding(order)

        elif order.status == Order.Status.WF2:
            """Weird case where an order expires and both participants
            did not proceed with the contract. Likely the site was
            down or there was a bug. Still bonds must be charged
            to avoid service DDOS."""

            cls.settle_bond(order.maker_bond)
            cls.settle_bond(order.taker_bond)
            cls.cancel_escrow(order)
            order.update_status(Order.Status.EXP)
            order.expiry_reason = Order.ExpiryReasons.NESINV
            order.save(update_fields=["expiry_reason"])

            order.log(
                "Order expired while waiting for both buyer invoice and seller escrow"
            )
            order.log("Maker bond was **settled**")
            order.log("Taker bond was **settled**")

            return True

        elif order.status == Order.Status.WFE:
            maker_is_seller = cls.is_seller(order, order.maker)
            # If maker is seller, settle the bond and order goes to expired
            if maker_is_seller:
                cls.settle_bond(order.maker_bond)
                cls.return_bond(order.taker_bond)
                # If seller is offline the escrow LNpayment does not exist
                try:
                    cls.cancel_escrow(order)
                except Exception:
                    pass
                order.update_status(Order.Status.EXP)
                order.expiry_reason = Order.ExpiryReasons.NESCRO
                order.save(update_fields=["expiry_reason"])
                # Reward taker with part of the maker bond
                cls.add_slashed_rewards(order, order.maker_bond, order.taker_bond)

                order.log("Order expired while waiting for escrow of the maker/seller")
                order.log("Maker bond was **settled**")
                order.log("Taker bond was **unlocked**")

                return True

            # If maker is buyer, settle the taker's bond order goes back to public
            else:
                cls.settle_bond(order.taker_bond)
                # If seller is offline the escrow LNpayment does not even exist
                try:
                    cls.cancel_escrow(order)
                except Exception:
                    pass
                # Reward maker with part of the taker bond. Before publishing: a hybrid B
                # order goes back onchain there and loses its maker_bond (the proxy), and the
                # reward then crashed or was refused (rl31-beta22).
                cls.add_slashed_rewards(order, order.taker_bond, order.maker_bond)
                cls.publish_order(order)
                send_notification.delay(order_id=order.id, message="order_published")

                order.log("Order expired while waiting for escrow of the taker/seller")
                order.log("Taker bond was **settled**")

                return True

        elif order.status == Order.Status.WFI:
            # The trade could happen without a buyer invoice. However, this user
            # is likely AFK; will probably desert the contract as well.

            maker_is_buyer = cls.is_buyer(order, order.maker)
            # If maker is buyer, settle the bond and order goes to expired
            if maker_is_buyer:
                cls.settle_bond(order.maker_bond)
                cls.return_bond(order.taker_bond)
                cls.return_escrow(order)
                order.update_status(Order.Status.EXP)
                order.expiry_reason = Order.ExpiryReasons.NINVOI
                order.save(update_fields=["expiry_reason"])
                # Reward taker with part of the maker bond
                cls.add_slashed_rewards(order, order.maker_bond, order.taker_bond)

                order.log("Order expired while waiting for invoice of the maker/buyer")
                order.log("Maker bond was **settled**")
                order.log("Taker bond was **unlocked**")

                return True

            # If maker is seller settle the taker's bond, order goes back to public
            else:
                cls.settle_bond(order.taker_bond)
                cls.return_escrow(order)
                # Reward maker with part of the taker bond (before publishing: see WFE)
                cls.add_slashed_rewards(order, order.taker_bond, order.maker_bond)
                cls.publish_order(order)
                send_notification.delay(order_id=order.id, message="order_published")

                order.log("Order expired while waiting for invoice of the taker/buyer")
                order.log("Taker bond was **settled**")

                return True

        elif order.status in [Order.Status.CHA, Order.Status.FSE]:
            # Another weird case. The time to confirm 'fiat sent or received' expired. Yet no dispute
            # was opened. Hint: a seller-scammer could persuade a buyer to not click "fiat
            # sent", we assume this is a dispute case by default.
            cls.open_dispute(order)
            order.log(
                "Order expired during chat and a dispute was opened automatically"
            )
            return True

    @classmethod
    def kick_taker(cls, take_order):
        """The taker did not lock the taker_bond. Now he has to go"""
        cls.take_order_expires(take_order)
        # Add a time out to the taker
        if take_order.taker:
            robot = take_order.taker.robot
            robot.penalty_expiration = timezone.now() + timedelta(
                seconds=PENALTY_TIMEOUT
            )
            robot.save(update_fields=["penalty_expiration"])

        take_order.order.log("Taker was kicked out of the order")
        return True

    @classmethod
    def open_dispute(cls, order, user=None):
        # Always settle escrow and bonds during a dispute. Disputes
        # can take long to resolve, it might trigger force closure
        # for unresolved HTLCs) Dispute winner will have to submit a
        # new invoice for value of escrow + bond.

        valid_status_open_dispute = [
            Order.Status.CHA,
            Order.Status.FSE,
        ]

        onchain = escrow_flow.is_onchain(order)
        if onchain and order.status == Order.Status.PAY:
            valid_status_open_dispute = valid_status_open_dispute + [Order.Status.PAY]

        if order.status not in valid_status_open_dispute:
            return False, new_error(1013)

        if order.status != Order.Status.PAY and order.expires_at and timezone.now() < order.expires_at - timedelta(hours=18):
            return False, new_error(1054)

        # 0.9.12 (Kilombino, TG 14873): only Lightning hold invoices are settled now (their HTLCs
        # can force-close channels if held for long). An onchain bond is not: in an onchain order
        # both bonds are already inside the escrow output, and the decision's release splits
        # them; the onchain maker bond of a hybrid B order (behind a proxy) stays locked until
        # the decision (penalized if its owner loses, returned on chain if it wins, penalized
        # earlier only if its timelock gets close: bonds.guard_disputed_bonds).
        def settle_ln_bond(bond):
            if bond is None or escrow_flow.is_bond_proxy(bond):
                return False
            return cls.settle_bond(bond)

        if onchain:
            settle_ln_bond(order.maker_bond)
            settle_ln_bond(order.taker_bond)  # hybrid A: the Lightning taker bond
        elif not order.trade_escrow.status == LNPayment.Status.SETLED:
            cls.settle_escrow(order)
            settle_ln_bond(order.maker_bond)
            settle_ln_bond(order.taker_bond)

        order.is_disputed = True
        order.update_status(Order.Status.DIS)
        order.expires_at = timezone.now() + timedelta(
            seconds=order.t_to_expire(Order.Status.DIS)
        )
        order.save(update_fields=["is_disputed", "expires_at"])

        # User could be None if a dispute is open automatically due to time expiration.
        if user is not None:
            robot = user.robot
            robot.num_disputes = robot.num_disputes + 1
            if robot.orders_disputes_started:
                robot.orders_disputes_started = (
                    f"{robot.orders_disputes_started},{order.id}"
                )
            else:
                robot.orders_disputes_started = str(order.id)
            robot.save(update_fields=["num_disputes", "orders_disputes_started"])

        send_notification.delay(order_id=order.id, message="dispute_opened")
        order.log(
            f"Dispute was opened {f'by Robot({user.robot.id},{user.username})' if user else ''}"
        )
        for side, bond in (("Maker", order.maker_bond), ("Taker", order.taker_bond)):
            if bond is None:
                if onchain:
                    order.log(f"{side} bond stays **inside the onchain escrow** until the decision")
            elif escrow_flow.is_bond_proxy(bond):
                order.log(f"{side} bond (onchain) stays **locked** until the decision: penalized only if its owner loses")
            else:
                order.log(f"{side} bond was **settled**")

        return True, None

    @staticmethod
    def statement_has_chat(statement):
        """A statement sent with "attach chat logs" is JSON {statement, messages}."""
        import json

        if not statement or not str(statement).lstrip().startswith("{"):
            return False
        try:
            return isinstance(json.loads(statement).get("messages"), list)
        except (ValueError, AttributeError):
            return False

    @classmethod
    def chat_attached(cls, order, side):
        statement = order.maker_statement if side == "maker" else order.taker_statement
        late = order.maker_chat_log if side == "maker" else order.taker_chat_log
        return bool(late) or cls.statement_has_chat(statement)

    MAX_CHAT_LOG = 1_000_000

    @classmethod
    def attach_dispute_chat(cls, order, user, chat_log):
        """Roblosats (26 nov 2026, Kilombino TG 15581/15584): a party that sent its statement
        without the chat attaches its decrypted chat later, once, while the dispute is open."""
        import json

        if order.status not in (Order.Status.DIS, Order.Status.WFR):
            return False, {"bad_request": "The dispute is no longer open"}
        if user == order.maker:
            side = "maker"
        elif user == order.taker:
            side = "taker"
        else:
            return False, new_error(1047)
        statement = order.maker_statement if side == "maker" else order.taker_statement
        if statement in (None, ""):
            return False, {"bad_request": "Send your statement first"}
        if cls.chat_attached(order, side):
            return False, {"bad_request": "Your chat is already attached to the dispute"}
        if not chat_log or len(chat_log) > cls.MAX_CHAT_LOG:
            return False, {"bad_request": "The chat could not be attached (empty or too long)"}
        try:
            messages = json.loads(chat_log)
            if isinstance(messages, dict):
                messages = messages.get("messages")
            if not isinstance(messages, list):
                raise ValueError
        except ValueError:
            return False, {"bad_request": "The chat could not be attached (not a chat log)"}
        now = timezone.now()
        updated = Order.objects.filter(pk=order.pk, **{f"{side}_chat_log__isnull": True}).update(
            **{f"{side}_chat_log": json.dumps({"messages": messages}, ensure_ascii=False),
               f"{side}_chat_log_at": now}
        )
        if not updated:
            return False, {"bad_request": "Your chat is already attached to the dispute"}
        order.refresh_from_db()
        order.log(
            f"Robot({user.robot.id},{user.username}) attached its chat ({len(messages)} messages) to the dispute"
        )
        try:
            from roblosats_admin import alerts

            alerts.queue("dispute_evidence", order.id, {"side": side, "messages": len(messages)})
        except Exception:
            pass
        return True, None

    def dispute_statement(order, user, statement):
        """Updates the dispute statements"""

        if not order.status == Order.Status.DIS:
            return False, new_error(1014)

        if len(statement) > 50_000:
            return False, new_error(2000)

        if len(statement) < 100:
            return False, new_error(2001)

        if order.maker == user:
            order.maker_statement = statement
            order.save(update_fields=["maker_statement"])
        else:
            order.taker_statement = statement
            order.save(update_fields=["taker_statement"])

        # If both statements are in, move status to wait for dispute resolution
        if order.maker_statement not in [None, ""] and order.taker_statement not in [
            None,
            "",
        ]:
            order.update_status(Order.Status.WFR)
            order.expires_at = timezone.now() + timedelta(
                seconds=order.t_to_expire(Order.Status.WFR)
            )
            order.save(update_fields=["status", "expires_at"])

        else:
            try:  # 0.9.4: the other trader is told to send its statement too
                from api import step_alerts

                step_alerts.on_statement(order, user)
            except Exception:
                pass

        order.log(
            f"Dispute statement submitted by Robot({user.robot.id},{user.username}) with length of {len(statement)} chars"
        )
        return True, None

    def compute_swap_fee_rate(balance):
        shape = str(config("SWAP_FEE_SHAPE"))

        if shape == "linear":
            MIN_SWAP_FEE = config("MIN_SWAP_FEE", cast=float, default=0.01)
            MIN_POINT = float(config("MIN_POINT"))
            MAX_SWAP_FEE = float(config("MAX_SWAP_FEE"))
            MAX_POINT = float(config("MAX_POINT"))
            if float(balance.onchain_fraction) > MIN_POINT:
                swap_fee_rate = MIN_SWAP_FEE
            else:
                slope = (MAX_SWAP_FEE - MIN_SWAP_FEE) / (MAX_POINT - MIN_POINT)
                swap_fee_rate = (
                    slope * (balance.onchain_fraction - MAX_POINT) + MAX_SWAP_FEE
                )

        elif shape == "exponential":
            MIN_SWAP_FEE = config("MIN_SWAP_FEE", cast=float, default=0.01)
            MAX_SWAP_FEE = float(config("MAX_SWAP_FEE"))
            SWAP_LAMBDA = float(config("SWAP_LAMBDA"))
            swap_fee_rate = MIN_SWAP_FEE + (MAX_SWAP_FEE - MIN_SWAP_FEE) * math.exp(
                -SWAP_LAMBDA * float(balance.onchain_fraction)
            )

        return swap_fee_rate * 100

    @classmethod
    def create_onchain_payment(cls, order, user, preliminary_amount):
        """
        Creates an empty OnchainPayment for order.payout_tx.
        It sets the fees to be applied to this order if onchain Swap is used.
        If the user submits a LN invoice instead. The returned OnchainPayment goes unused.
        """
        # Make sure no invoice payout is attached to order
        if order.status != Order.Status.FAI:
            order.payout = None

        # Create onchain_payment
        onchain_payment = OnchainPayment.objects.create(receiver=user)

        # Compute a safer available  onchain liquidity: (confirmed_utxos - reserve - pending_outgoing_txs))
        # Accounts for already committed outgoing TX for previous users.
        confirmed = onchain_payment.balance.onchain_confirmed
        # We assume a reserve of 300K Sats (3 times higher than LND's default anchor reserve)
        reserve = 300_000
        pending_txs = OnchainPayment.objects.filter(
            status__in=[OnchainPayment.Status.VALID, OnchainPayment.Status.QUEUE]
        ).aggregate(Sum("num_satoshis"))["num_satoshis__sum"]

        if pending_txs is None:
            pending_txs = 0

        available_onchain = confirmed - reserve - pending_txs
        if (
            preliminary_amount > available_onchain
        ):  # Not enough onchain balance to commit for this swap.
            return False

        suggested_mining_fee_rate = get_minning_fee("suggested", preliminary_amount)

        # Hardcap mining fee suggested at 1000 sats/vbyte
        if suggested_mining_fee_rate > 1000:
            suggested_mining_fee_rate = 1000

        # 0.9.10: the floor is PAYOUT_MIN_FEE_RATE (1 sat/vB; it was a fixed 2.05 that made every
        # swap payout pay twice what the BLAKE2b mempool needs). LND sends whole sat/vB (int()).
        onchain_payment.suggested_mining_fee_rate = max(payout_min_fee_rate(), suggested_mining_fee_rate)
        onchain_payment.swap_fee_rate = cls.compute_swap_fee_rate(
            onchain_payment.balance
        )
        onchain_payment.save()

        order.payout_tx = onchain_payment
        order.save(update_fields=["payout_tx"])

        order.log(
            f"Empty OnchainPayment({order.payout_tx.id},{order.payout_tx}) was created. Available onchain balance is {available_onchain} Sats"
        )

        return True

    @classmethod
    def payout_amount(cls, order, user):
        """Computes buyer invoice amount. Uses order.last_satoshis,
        that is the final trade amount set at Taker Bond time
        Adds context for onchain swap.
        """
        if not cls.is_buyer(order, user):
            return False, None

        if user == order.maker:
            fee_fraction = FEE * MAKER_FEE_SPLIT
        elif user == order.taker:
            fee_fraction = FEE * (1 - MAKER_FEE_SPLIT)

        fee_sats = order.last_satoshis * fee_fraction

        context = {}
        # context necessary for the user to submit a LN invoice
        context["invoice_amount"] = round(
            order.last_satoshis - fee_sats
        )  # Trading fee to buyer is charged here.

        # context necessary for the user to submit an onchain address
        MIN_SWAP_AMOUNT = config("MIN_SWAP_AMOUNT", cast=int, default=20_000)
        if escrow_flow.has_any_proxy(order):
            # Hybrid B: the buyer made an onchain order; mixta C: the buyer took with an onchain
            # bond. The swap is how it still gets it onchain, down to the onchain escrow minimum.
            MIN_SWAP_AMOUNT = min(
                MIN_SWAP_AMOUNT,
                config("ESCROW_MIN_SATS", cast=int, default=config("MIN_ORDER_SIZE", cast=int, default=20000)),
            )
        MAX_SWAP_AMOUNT = config("MAX_SWAP_AMOUNT", cast=int, default=500_000)

        if context["invoice_amount"] < MIN_SWAP_AMOUNT:
            context["swap_allowed"] = False
            context["swap_failure_reason"] = (
                f"Order amount is smaller than the minimum swap available of {MIN_SWAP_AMOUNT} Sats"
            )
            order.log(
                f"Onchain payment option was not offered: amount is smaller than the minimum swap available of {MIN_SWAP_AMOUNT} Sats",
                level="WARN",
            )
            return True, context
        elif context["invoice_amount"] > MAX_SWAP_AMOUNT:
            context["swap_allowed"] = False
            context["swap_failure_reason"] = (
                f"Order amount is bigger than the maximum swap available of {MAX_SWAP_AMOUNT} Sats"
            )
            order.log(
                f"Onchain payment option was not offered: amount is bigger than the maximum swap available of {MAX_SWAP_AMOUNT} Sats",
                level="WARN",
            )
            return True, context

        if config("DISABLE_ONCHAIN", cast=bool, default=True):
            context["swap_allowed"] = False
            context["swap_failure_reason"] = "On-the-fly submarine swaps are disabled"
            order.log(
                "Onchain payment option was not offered: on-the-fly submarine swaps are disabled"
            )
            return True, context

        if order.payout_tx is None or (
            order.status == Order.Status.FAI
            and order.payout_tx.status == OnchainPayment.Status.CANCE
        ):
            # Creates the OnchainPayment object and checks node balance
            valid = cls.create_onchain_payment(
                order, user, preliminary_amount=context["invoice_amount"]
            )
            if valid:
                order.log(
                    f"Suggested mining fee is {order.payout_tx.suggested_mining_fee_rate} Sats/vbyte, the swap fee rate is {order.payout_tx.swap_fee_rate}%"
                )
            else:
                context["swap_allowed"] = False
                context["swap_failure_reason"] = (
                    "Not enough onchain liquidity available to offer a swap"
                )
                order.log(
                    "Onchain payment option was not offered: onchain liquidity available to offer a swap",
                    level="WARN",
                )
                return True, context

        context["swap_allowed"] = True
        context["suggested_mining_fee_rate"] = float(
            order.payout_tx.suggested_mining_fee_rate
        )
        context["swap_fee_rate"] = order.payout_tx.swap_fee_rate
        if order.swap_surcharge_sats:
            # rl31-beta21, hybrid B: the seller already paid for this swap (up to this much)
            context["swap_paid_by_seller_sats"] = int(order.swap_surcharge_sats)

        return True, context

    @classmethod
    def escrow_amount(cls, order, user):
        """Computes escrow invoice amount. Uses order.last_satoshis,
        that is the final trade amount set at Taker Bond time"""

        if user == order.maker:
            fee_fraction = FEE * MAKER_FEE_SPLIT
        elif user == order.taker:
            fee_fraction = FEE * (1 - MAKER_FEE_SPLIT)

        fee_sats = order.last_satoshis * fee_fraction

        if cls.is_seller(order, user):
            escrow_amount = round(
                order.last_satoshis + fee_sats
            )  # Trading fee to seller is charged here.
            # rl31-beta21, hybrid B: the Lightning seller also pays the buyer's swap to onchain.
            escrow_amount += int(order.swap_surcharge_sats or 0)

        return True, {"escrow_amount": escrow_amount}

    @classmethod
    def update_address(cls, order, user, address, mining_fee_rate):
        # Empty address?
        if not address:
            return False, new_error(4000)
        # only the buyer can post a buyer address
        if not cls.is_buyer(order, user):
            return False, new_error(1015)
        rescue = order.status == Order.Status.FAI
        if rescue:
            problem = cls.onchain_rescue_problem(order, user)
            if problem:
                return False, problem
        # not the right time to submit
        elif not (
            order.taker_bond.status
            == order.maker_bond.status
            == LNPayment.Status.LOCKED
        ) or order.status not in [Order.Status.WFI, Order.Status.WF2]:
            order.log(
                f"Robot({user.robot.id},{user.username}) attempted to submit an address while the order was in status {order.status}",
                level="ERROR",
            )
            return False, new_error(1016)
        # not a valid address
        valid, context = validate_onchain_address(address)
        if not valid:
            order.log(
                format_html("The address {address} is not valid", address=address),
                level="WARN",
            )
            return False, context

        payout_context = cls.payout_amount(order, user)[1]
        if rescue and not payout_context.get("swap_allowed"):
            return False, new_error(
                4007, {"reason": payout_context.get("swap_failure_reason", "")}
            )
        num_satoshis = payout_context["invoice_amount"]
        if mining_fee_rate:
            # not a valid mining fee
            min_mining_fee_rate = get_minning_fee("minimum", num_satoshis)

            min_mining_fee_rate = max(payout_min_fee_rate(), min_mining_fee_rate)

            if float(mining_fee_rate) < min_mining_fee_rate:
                order.log(
                    f"The onchain fee {float(mining_fee_rate)} Sats/vbytes proposed by Robot({user.robot.id},{user.username}) is less than the current minimum mining fee {min_mining_fee_rate} Sats",
                    level="WARN",
                )
                return False, new_error(
                    4001, {"min_mining_fee_rate": min_mining_fee_rate}
                )
            elif float(mining_fee_rate) > 500:
                order.log(
                    f"The onchain fee {float(mining_fee_rate)} Sats/vbytes proposed by Robot({user.robot.id},{user.username}) is higher than the absolute maximum mining fee 500 Sats",
                    level="WARN",
                )
                return False, new_error(4002)
            order.payout_tx.mining_fee_rate = float(mining_fee_rate)
        # If not mining fee provider use backend's suggested fee rate
        else:
            order.payout_tx.mining_fee_rate = order.payout_tx.suggested_mining_fee_rate

        tx = order.payout_tx
        tx.address = address
        tx.mining_fee_sats = int(tx.mining_fee_rate * 280)
        tx.num_satoshis = num_satoshis
        if order.swap_surcharge_sats:
            # rl31-beta21, hybrid B: the seller's surcharge pays the swap
            tx.sent_satoshis = hybrid_swap.sent_satoshis(order, tx)
        else:
            tx.sent_satoshis = int(
                float(tx.num_satoshis)
                - float(tx.num_satoshis) * float(tx.swap_fee_rate) / 100
                - float(tx.mining_fee_sats)
            )

        if float(tx.sent_satoshis) < 20_000:
            order.log(
                f"The onchain Sats to be sent ({float(tx.sent_satoshis)}) are below the dust limit of 20,000 Sats",
                level="WARN",
            )
            return False, new_error(4003)
        if rescue:
            return cls.pay_onchain_rescue(order, user, tx)
        tx.status = OnchainPayment.Status.VALID
        tx.save()

        order.is_swap = True
        order.save(update_fields=["is_swap"])

        order.log(
            f"Robot({user.robot.id},{user.username}) added an onchain address OnchainPayment({tx.id},{address[:6]}...{address[-4:]}) as payout method. Amount to be sent is {tx.sent_satoshis} Sats, mining fee is {tx.mining_fee_sats} Sats"
        )
        cls.move_state_updated_payout_method(order)

        # 0.9.7, hybrid B / mixta C: the buyer's onchain bond goes back automatically here too
        if escrow_flow.has_any_proxy(order):
            try:
                escrow_flow.default_bond_return(order, user, escrow_flow._spk_for_address(address), address)
            except Exception as e:
                order.log(f"bond return address not set from the payout address: {e}", level="WARN")

        return True, None

    @classmethod
    def onchain_rescue_problem(cls, order, user):
        if not cls.is_buyer(order, user):
            return new_error(1015)
        payout = order.payout
        if payout is None or payout.receiver != user:
            return new_error(1016)
        if payout.in_flight or payout.status not in (
            LNPayment.Status.FAILRO,
            LNPayment.Status.EXPIRE,
        ):
            return new_error(4006)
        escrow = order.trade_escrow
        if escrow is None or escrow.status != LNPayment.Status.SETLED:
            return new_error(1016)
        return None

    @classmethod
    def pay_onchain_rescue(cls, order, user, tx):
        payout = order.payout
        previous = payout.status
        claimed = LNPayment.objects.filter(
            pk=payout.pk,
            status__in=[LNPayment.Status.FAILRO, LNPayment.Status.EXPIRE],
            in_flight=False,
        ).update(status=LNPayment.Status.CANCEL)
        if claimed != 1:
            return False, new_error(4006)

        def undo():
            LNPayment.objects.filter(
                pk=payout.pk, status=LNPayment.Status.CANCEL
            ).update(status=previous)

        try:
            ln_status = LNNode.payment_status(payout.payment_hash)
        except Exception as e:
            undo()
            order.log(
                f"Onchain rescue refused: could not check LNPayment({payout.payment_hash},{payout!s}) in the lightning node ({e})",
                level="WARN",
            )
            return False, new_error(4008)
        if ln_status not in (None, LNPayment.Status.FAILRO):
            undo()
            order.log(
                f"Onchain rescue refused: the lightning node shows LNPayment({payout.payment_hash},{payout!s}) as {LNPayment.Status(ln_status).label}",
                level="WARN",
            )
            return False, new_error(4006)
        try:
            if not LNNode.double_check_htlc_is_settled(order.trade_escrow.payment_hash):
                undo()
                return False, new_error(1016)
        except Exception:
            undo()
            return False, new_error(4008)

        tx.status = OnchainPayment.Status.QUEUE
        tx.save()
        order.is_swap = True
        order.save(update_fields=["is_swap"])
        order.log(
            f"Lightning payout LNPayment({payout.payment_hash},{payout!s}) was **cancelled**: Robot({user.robot.id},{user.username}) switched to the onchain address OnchainPayment({tx.id},{tx.address[:6]}...{tx.address[-4:]}). Amount to be sent is {tx.sent_satoshis} Sats, mining fee is {tx.mining_fee_sats} Sats"
        )
        cls.complete_order(order)
        order.contract_finalization_time = timezone.now()
        order.save(update_fields=["contract_finalization_time"])
        send_notification.delay(order_id=order.id, message="trade_successful")
        order.log("**Paying buyer onchain address** after a failed lightning payout")
        return True, None

    @classmethod
    def update_invoice(cls, order, user, invoice, routing_budget_ppm):
        # Empty invoice?
        if not invoice:
            order.log(
                f"Robot({user.robot.id},{user.username}) submitted an empty invoice",
                level="WARN",
            )
            return False, new_error(3000)
        # only the buyer can post a buyer invoice
        if not cls.is_buyer(order, user):
            return False, new_error(1017)
        if not order.taker_bond:
            return False, new_error(1018)
        if (
            not (
                order.taker_bond.status
                == order.maker_bond.status
                == LNPayment.Status.LOCKED
            )
            and not order.status == Order.Status.FAI
        ):
            return False, new_error(1019)
        if order.status == Order.Status.FAI:
            if order.payout.status != LNPayment.Status.EXPIRE:
                return False, new_error(3001)
        if order.status not in (Order.Status.WF2, Order.Status.WFI, Order.Status.FAI):
            return False, new_error(3001)
        if order.payout and order.payout.status == LNPayment.Status.FLIGHT:
            return False, new_error(3001)

        # cancel onchain_payout if existing
        cls.cancel_onchain_payment(order)

        num_satoshis = cls.payout_amount(order, user)[1]["invoice_amount"]
        routing_budget_sats = float(num_satoshis) * (
            float(routing_budget_ppm) / 1_000_000
        )
        num_satoshis = int(num_satoshis - routing_budget_sats)
        payout = LNNode.validate_ln_invoice(invoice, num_satoshis, routing_budget_ppm)

        if not payout["valid"]:
            return False, payout["context"]

        if order.payout:
            if order.payout.payment_hash == payout["payment_hash"]:
                return False, new_error(3002)

        order.payout = LNPayment.objects.create(
            concept=LNPayment.Concepts.PAYBUYER,
            type=LNPayment.Types.NORM,
            sender=User.objects.get(username=ESCROW_USERNAME),
            receiver=user,
            routing_budget_ppm=routing_budget_ppm,
            routing_budget_sats=routing_budget_sats,
            invoice=invoice,
            status=LNPayment.Status.VALIDI,
            num_satoshis=num_satoshis,
            description=payout["description"],
            payment_hash=payout["payment_hash"],
            created_at=payout["created_at"],
            expires_at=payout["expires_at"],
        )

        order.is_swap = False
        order.save(update_fields=["payout", "is_swap"])

        order.log(
            f"Robot({user.robot.id},{user.username}) added the invoice LNPayment({order.payout.payment_hash},{order.payout.payment_hash}) as payout method. Amount to be sent is {order.payout.num_satoshis} Sats, routing budget is {order.payout.routing_budget_sats} Sats ({order.payout.routing_budget_ppm}ppm)"
        )

        cls.move_state_updated_payout_method(order)

        return True, None

    @classmethod
    def move_state_updated_payout_method(cls, order):
        # If the order status is 'Waiting for invoice'. Move forward to 'chat'
        if order.status == Order.Status.WFI:
            order.update_status(Order.Status.CHA)
            order.expires_at = timezone.now() + timedelta(
                seconds=order.t_to_expire(Order.Status.CHA)
            )
            send_notification.delay(order_id=order.id, message="fiat_exchange_starts")

        # If the order status is 'Waiting for both'. Move forward to 'waiting for escrow'
        elif order.status == Order.Status.WF2:
            # If the escrow does not exist, or is not locked move to WFE.
            if order.trade_escrow is None:
                order.update_status(Order.Status.WFE)

            # If the escrow is locked move to Chat.
            elif order.trade_escrow.status == LNPayment.Status.LOCKED:
                order.update_status(Order.Status.CHA)
                order.expires_at = timezone.now() + timedelta(
                    seconds=order.t_to_expire(Order.Status.CHA)
                )
                send_notification.delay(
                    order_id=order.id, message="fiat_exchange_starts"
                )
            else:
                order.update_status(Order.Status.WFE)

        # If the order status is 'Failed Routing'. Retry payment.
        elif LNNode.double_check_htlc_is_settled(order.trade_escrow.payment_hash):
            if order.transition_status(
                Order.Status.PAY, from_statuses=[Order.Status.FAI]
            ):
                order.payout.status = LNPayment.Status.FLIGHT
                order.payout.routing_attempts = 0
                order.payout.save(update_fields=["status", "routing_attempts"])

        order.save(update_fields=["expires_at"])
        return True

    def is_penalized(user):
        """Checks if a user that is not participant of orders
        has a limit on taking or making a order"""

        if user.robot.penalty_expiration:
            if user.robot.penalty_expiration > timezone.now():
                time_out = (user.robot.penalty_expiration - timezone.now()).seconds
                return True, time_out

        return False, None

    @classmethod
    def close_public_order(
        cls, order, actor="maker", notification_message="public_order_cancelled"
    ):
        """Closes a Public/Paused order: unlocks the maker bond, expires
        every pending pretaker bond, notifies and republishes the Nostr
        event. Shared by the maker's own cancel flow and the coordinator's
        admin action. Refuses orders that are not Public/Paused."""

        if order.status not in [Order.Status.PUB, Order.Status.PAU]:
            return False, None

        # Return the maker bond. If this fails, the order is left untouched.
        if escrow_flow.is_onchain(order):
            escrow_flow.release_bond(order, "maker")
        elif not cls.return_bond(order.maker_bond):
            return False, None

        # Atomically flip PUB/PAU -> UCA. If the status is no longer
        # PUB/PAU (e.g. a taker locked the bond concurrently and the
        # contract was formalized), do not clobber the live contract.
        if not order.transition_status(
            Order.Status.UCA,
            from_statuses=[Order.Status.PUB, Order.Status.PAU],
        ):
            return False, None

        order.log(f"Order cancelled by {actor} while public or paused")
        order.log("Maker bond was **unlocked**")

        take_orders_queryset = TakeOrder.objects.filter(order=order)
        for idx, take_order in enumerate(take_orders_queryset):
            order.log("Pretaker bond was **unlocked**")
            try:
                cls.take_order_expires(take_order)
            except Exception as e:
                order.log(
                    f"Failed to expire TakeOrder({take_order.id}): {e}",
                    level="ERROR",
                )

        send_notification.delay(order_id=order.id, message=notification_message)

        nostr_send_order_event.delay(order_id=order.id)

        return True, None

    @classmethod
    def cancel_order(cls, order, user, cancel_status=None):
        # If cancel status is specified, do no cancel the order
        # if it is not the correct one.
        # This prevents the client from cancelling an order that
        # recently changed status.
        if cancel_status is not None:
            if order.status != cancel_status:
                return False, new_error(
                    1020, {"order_status": order.status, "cancel_status": cancel_status}
                )

        # Do not change order status if an is in order
        # any of these status
        do_not_cancel = [
            Order.Status.UCA,
            Order.Status.EXP,
            Order.Status.TLD,
            Order.Status.DIS,
            Order.Status.CCA,
            Order.Status.PAY,
            Order.Status.SUC,
            Order.Status.FAI,
            Order.Status.MLD,
        ]

        if order.status in do_not_cancel:
            return False, new_error(1021)

        # 1) When maker cancels before bond
        # The order never shows up on the book and order
        # status becomes "cancelled"
        if order.status == Order.Status.WFB and order.maker == user:
            cls.cancel_bond(order.maker_bond)
            if escrow_flow.is_onchain(order):
                escrow_flow.release_bond(order, "maker")
            order.update_status(Order.Status.UCA)

            order.log("Order expired while waiting for maker bond")
            order.log("Maker bond was cancelled")

            nostr_send_order_event.delay(order_id=order.id)

            return True, None

        elif order.status in [Order.Status.PUB, Order.Status.PAU]:
            if order.maker == user:
                # 2.a) When maker cancels after bond
                #
                # The order disapears from book and goes to cancelled. If strict, maker is charged the bond
                # to prevent DDOS on the LN node and order book. If not strict, maker is returned
                # the bond (more user friendly).
                # Return the maker bond (Maker gets returned the bond for cancelling public order)
                valid, _ = cls.close_public_order(order)
                if valid:
                    return True, None
                # Fall through to the generic error, as when the
                # bond could not be unlocked before the refactor.
            else:
                # 2.b) When pretaker cancels before bond
                # LNPayment "take_order" is expired
                take_order_query = TakeOrder.objects.filter(
                    order=order, taker=user, expires_at__gt=timezone.now()
                )

                if take_order_query.exists():
                    take_order = take_order_query.first()
                    # adds a timeout penalty
                    cls.kick_taker(take_order)

                    order.log("Taker cancelled before locking the bond")

                    return True, None

        # 4) When taker or maker cancel after bond (before escrow)
        #
        # The order goes into cancelled status if maker cancels.
        # The order goes into the public book if taker cancels.
        # In both cases there is a small fee.

        # 4.a) When maker cancel after bond (before escrow)
        # The order into cancelled status if maker cancels.
        elif order.status in [Order.Status.WF2, Order.Status.WFE] and escrow_flow.is_onchain(order) and user in (order.maker, order.taker):
            escrow_flow.cancel_before_escrow(order, "maker" if user == order.maker else "taker")
            nostr_send_order_event.delay(order_id=order.id)
            return True, None

        elif (
            order.status in [Order.Status.WF2, Order.Status.WFE] and order.maker == user
        ):
            # cancel onchain payment if existing
            cls.cancel_onchain_payment(order)
            # Settle the maker bond (Maker loses the bond for canceling an ongoing trade)
            valid = cls.settle_bond(order.maker_bond)
            cls.return_bond(order.taker_bond)  # returns taker bond
            cls.cancel_escrow(order)

            if valid:
                order.update_status(Order.Status.UCA)
                # Reward taker with part of the maker bond
                cls.add_slashed_rewards(order, order.maker_bond, order.taker_bond)

                order.log("Maker cancelled before escrow was locked")
                order.log("Maker bond was **settled**")
                order.log("Taker bond was **unlocked**")

                nostr_send_order_event.delay(order_id=order.id)

                return True, None

        # 4.b) When taker cancel after bond (before escrow)
        # The order into cancelled status if mtker cancels.
        elif (
            order.status in [Order.Status.WF2, Order.Status.WFE] and order.taker == user
        ):
            # cancel onchain payment if existing
            cls.cancel_onchain_payment(order)
            # Settle the maker bond (Maker loses the bond for canceling an ongoing trade)
            valid = cls.settle_bond(order.taker_bond)
            if valid:
                # Reward maker with part of the taker bond (before publishing: a hybrid B
                # order loses its maker_bond proxy there, rl31-beta22)
                cls.add_slashed_rewards(order, order.taker_bond, order.maker_bond)
                cls.publish_order(order)
                send_notification.delay(order_id=order.id, message="order_published")

                order.log("Taker cancelled before escrow was locked")
                order.log("Taker bond was **settled**")
                order.log("Maker bond was **unlocked**")

                nostr_send_order_event.delay(order_id=order.id)

                return True, None

        # 5) When trade collateral has been posted (after escrow)
        #
        # Always goes to CCA status. Collaboration is needed.
        # When a user asks for cancel, 'order.m/t/aker_asked_cancel' goes True.
        # When the second user asks for cancel. Order is totally cancelled.
        # Must have a small cost for both parties to prevent node DDOS.
        elif order.status in [Order.Status.WFI, Order.Status.CHA]:
            # if the maker had asked, and now the taker does: cancel order, return everything
            if order.maker_asked_cancel and user == order.taker:
                cls.collaborative_cancel(order)
                order.log(
                    f"Taker Robot({user.robot.id},{user.username}) accepted the collaborative cancellation"
                )

                nostr_send_order_event.delay(order_id=order.id)

                return True, None

            # if the taker had asked, and now the maker does: cancel order, return everything
            elif order.taker_asked_cancel and user == order.maker:
                cls.collaborative_cancel(order)
                order.log(
                    f"Maker Robot({user.robot.id},{user.username}) accepted the collaborative cancellation"
                )

                nostr_send_order_event.delay(order_id=order.id)

                return True, None

            # Otherwise just make true the asked for cancel flags
            elif user == order.taker:
                order.taker_asked_cancel = True
                order.save(update_fields=["taker_asked_cancel"])
                cls._tell_collab_asked(order, user)
                order.log(
                    f"Taker Robot({user.robot.id},{user.username}) asked for collaborative cancellation"
                )
                return True, None

            elif user == order.maker:
                order.maker_asked_cancel = True
                order.save(update_fields=["maker_asked_cancel"])
                cls._tell_collab_asked(order, user)
                order.log(
                    f"Maker Robot({user.robot.id},{user.username}) asked for collaborative cancellation"
                )
                return True, None

        order.log(
            f"Cancel request was sent by Robot({user.robot.id},{user.username}) on an invalid status {order.status}: *{Order.Status(order.status).label}*"
        )
        return False, new_error(1021)

    @staticmethod
    def _clear_collab_cancel_requests(order, why):
        """A cancel by agreement is refused once the fiat is sent (FSE). Requests made before
        are dropped then, so after undoing 'fiat sent' a cancel needs a new request."""
        if not (order.maker_asked_cancel or order.taker_asked_cancel):
            return
        order.maker_asked_cancel = False
        order.taker_asked_cancel = False
        order.save(update_fields=["maker_asked_cancel", "taker_asked_cancel"])
        order.log(f"Pending collaborative cancellation requests were cleared: {why}")

    @staticmethod
    def _tell_collab_asked(order, user):
        try:  # 0.9.4: the other trader is told it can accept
            from api import step_alerts

            step_alerts.on_collab_asked(order, user)
        except Exception:
            pass

    @classmethod
    def collaborative_cancel(cls, order):
        if order.status not in [Order.Status.WFI, Order.Status.CHA]:
            return
        if escrow_flow.is_onchain(order):
            escrow_flow.collaborative_cancel(order)
            return
        # cancel onchain payment if existing
        cls.cancel_onchain_payment(order)
        cls.return_bond(order.maker_bond)
        cls.return_bond(order.taker_bond)
        cls.return_escrow(order)
        order.update_status(Order.Status.CCA)
        send_notification.delay(order_id=order.id, message="collaborative_cancelled")

        nostr_send_order_event.delay(order_id=order.id)

        order.log("Order was collaboratively cancelled")
        order.log("Maker bond was **unlocked**")
        order.log("Taker bond was **unlocked**")
        order.log("Trade escrow was **unlocked**")

        return

    @classmethod
    def publish_order(cls, order):
        old_status = order.status
        order.status = Order.Status.PUB
        order.expires_at = order.created_at + timedelta(
            seconds=order.t_to_expire(Order.Status.PUB)
        )
        if order.has_range:
            order.amount = None
            order.last_satoshis = cls.satoshis_now(order)
            order.last_satoshis_time = timezone.now()

        # clear fields in case of re-publishing after expiry
        escrow_flow.to_onchain(order)  # hybrid: a Lightning seller failed, onchain order again
        order._prev_taker_id = order.taker_id  # 0.9.4: the step notice tells the taker that left
        order.taker = None
        order.taker_bond = None
        order.trade_escrow = None
        order.payout = None
        order.payout_tx = None

        order.save()  # update all fields
        order.announce_status(old_status, Order.Status.PUB)

        nostr_send_order_event.delay(order_id=order.id)

        order.log(f"Order({order.id},{str(order)}) is public in the order book")
        return

    def compute_cltv_expiry_blocks(order, invoice_concept):
        """Computes timelock CLTV expiry of the last hop in blocks for hodl invoices

        invoice_concepts (str): maker_bond, taker_bond, trade_escrow
        """
        # Every invoice_concept must be locked by at least the fiat exchange duration
        # Every invoice must also be locked for deposit_time (order.escrow_duration or WFE status)
        cltv_expiry_secs = order.t_to_expire(Order.Status.CHA)
        cltv_expiry_secs += order.t_to_expire(Order.Status.WFE)

        # Maker bond must also be locked for the full public duration plus the taker bond locking time
        if invoice_concept == "maker_bond":
            cltv_expiry_secs += order.t_to_expire(Order.Status.PUB)
            cltv_expiry_secs += order.t_to_expire(Order.Status.TAK)
            # Mixta D (26 nov 2026, TG 15602): a Lightning BUY may be taken by a seller with an
            # onchain bond; then this bond backs an onchain flow: room for the onchain take,
            # the onchain funding and the release (escrow_flow.mixta_d_window checks it)
            if order.type == Order.Types.BUY and not escrow_flow.is_onchain(order) and escrow_flow.onchain_take_enabled():
                cltv_expiry_secs += config("ESCROW_BOND_SECONDS", cast=int, default=3 * 3600)
                cltv_expiry_secs += config("ESCROW_FUNDING_SECONDS", cast=int, default=3 * 3600)
                cltv_expiry_secs += config("ESCROW_D_RELEASE_MARGIN", cast=int, default=6 * 3600)

        # Add a safety marging by multiplying by the maxium expected mining network speed up
        safe_cltv_expiry_secs = cltv_expiry_secs * MAX_MINING_NETWORK_SPEEDUP_EXPECTED
        # Convert to blocks using assummed average block time (~8 mins/block)
        cltv_expiry_blocks = int(safe_cltv_expiry_secs / (BLOCK_TIME * 60))

        return cltv_expiry_blocks

    @classmethod
    def gen_maker_hold_invoice(cls, order, user):
        # Do not gen and cancel if order is older than expiry time
        if order.expires_at < timezone.now():
            cls.order_expires(order)
            return False, new_error(1022)

        # Return the previous invoice if there was one and is still unpaid
        if order.maker_bond:
            return True, {
                "bond_invoice": order.maker_bond.invoice,
                "bond_satoshis": order.maker_bond.num_satoshis,
            }

        # If there was no maker_bond object yet, generates one
        order.last_satoshis = cls.satoshis_now(order)
        order.last_satoshis_time = timezone.now()
        bond_satoshis = int(order.last_satoshis * order.bond_size / 100)

        if user.robot.wants_stealth:
            description = f"{config('NODE_ALIAS')} - Payment reference: {order.reference}. This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."
        else:
            description = f"{config('NODE_ALIAS')} - Publishing '{str(order)}' - Maker bond - This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."

        # Gen hold Invoice
        try:
            hold_payment = LNNode.gen_hold_invoice(
                bond_satoshis,
                description,
                invoice_expiry=order.t_to_expire(Order.Status.WFB),
                cltv_expiry_blocks=cls.compute_cltv_expiry_blocks(order, "maker_bond"),
                order_id=order.id,
                lnpayment_concept=LNPayment.Concepts.MAKEBOND.label,
                time=int(timezone.now().timestamp()),
            )
        except Exception as e:
            print(str(e))
            if "failed to connect to all addresses" in str(e):
                return False, new_error(1023)
            elif "wallet locked" in str(e):
                return False, new_error(1024)

        order.maker_bond = LNPayment.objects.create(
            concept=LNPayment.Concepts.MAKEBOND,
            type=LNPayment.Types.HOLD,
            sender=user,
            receiver=User.objects.get(username=ESCROW_USERNAME),
            invoice=hold_payment["invoice"],
            preimage=hold_payment["preimage"],
            status=LNPayment.Status.INVGEN,
            num_satoshis=bond_satoshis,
            description=description,
            payment_hash=hold_payment["payment_hash"],
            created_at=hold_payment["created_at"],
            expires_at=hold_payment["expires_at"],
            cltv_expiry=hold_payment["cltv_expiry"],
        )

        order.save(update_fields=["last_satoshis", "last_satoshis_time", "maker_bond"])

        order.log(
            f"Maker bond LNPayment({order.maker_bond.payment_hash},{str(order.maker_bond)}) was created"
        )

        return True, {
            "bond_invoice": hold_payment["invoice"],
            "bond_satoshis": bond_satoshis,
        }

    @classmethod
    def finalize_contract(cls, take_order):
        """When the taker locks the taker_bond
        the contract is final"""
        order = take_order.order

        order.taker = take_order.taker
        order.taker_bond = take_order.taker_bond
        if escrow_flow.is_onchain(order) and take_order.lightning and take_order.taker_bond is not None:
            # Hybrid: the onchain order was taken with Lightning (Roblosats rl31-beta10)
            order.taker_lightning = True
            if cls.is_seller(order, take_order.taker):
                escrow_flow.to_lightning(order)  # case B: Lightning order from now on
            else:
                order.log("Taken with Lightning by the buyer: Lightning taker bond, onchain escrow (case A)")
        elif not escrow_flow.is_onchain(order) and getattr(take_order, "onchain", False):
            # Mixta C/D (26 nov 2026): the Lightning order was taken with an onchain bond
            escrow_flow.onchain_take_contract(order, take_order)

        if order.has_range:
            order.amount = take_order.amount
        cls.lock_contract_price(order)  # rl31-beta19: a sats order at market price

        # THE TRADE AMOUNT IS FINAL WITH THE CONFIRMATION OF THE TAKER BOND!
        # (This is the last update to "last_satoshis", it becomes the escrow amount next)
        order.last_satoshis = cls.satoshis_now(order)
        order.last_satoshis_time = timezone.now()
        order.spamcoin_sats = cls.spamcoin_sats(order)

        # With the bond confirmation the order is extended 'public_order_duration' hours
        order.expires_at = timezone.now() + timedelta(
            seconds=order.t_to_expire(Order.Status.WF2)
        )
        old_status = order.status
        order.status = Order.Status.WF2
        order.save(
            update_fields=[
                "status",
                "taker",
                "taker_bond",
                "amount",
                "last_satoshis",
                "last_satoshis_time",
                "spamcoin_sats",
                "contract_price",  # a market-price 丰 sat order's price, final from here
                "expires_at",
                "taker_lightning",
                "maker_lightning",
                "escrow_type",
                "maker_bond",
            ]
        )
        order.announce_status(old_status, Order.Status.WF2)
        escrow_flow.on_contract(order)

        if order.taker_bond is not None:
            order.taker_bond.status = LNPayment.Status.LOCKED
            order.taker_bond.save(update_fields=["status"])

        # Both users robots are added one more contract // Unsafe can add more than once.
        order.maker.robot.total_contracts += 1
        order.taker.robot.total_contracts += 1
        order.maker.robot.save(update_fields=["total_contracts"])
        order.taker.robot.save(update_fields=["total_contracts"])

        # 0.9.8: the other onchain takes lost the race: free their bonds and tell them
        try:
            escrow_flow.lose_race(order, take_order)
        except Exception as e:
            order.log(f"Could not close the other onchain takes: {e}", level="ERROR")

        take_order.delete()

        # Log a market tick
        try:
            market_tick = MarketTick.log_a_tick(order)
            order.log(
                f"New Market Tick logged as MarketTick({market_tick.id},{market_tick})"
            )
        except Exception:
            pass
        send_notification.delay(order_id=order.id, message="order_taken_confirmed")

        nostr_send_order_event.delay(order_id=order.id)

        order.log(
            f"**Contract formalized.** Maker: Robot({order.maker.robot.id},{order.maker}). Taker: Robot({order.taker.robot.id},{order.taker}). API median price {order.currency.exchange_rate} {dict(Currency.currency_choices)[order.currency.currency]}/BTC. Premium is {order.premium}%. Contract size {order.last_satoshis} Sats"
        )
        return True

    @classmethod
    def gen_taker_hold_invoice(cls, order, user):
        take_order = TakeOrder.objects.filter(
            taker=user, order=order, expires_at__gt=timezone.now()
        ).first()

        # Do not gen and kick out the taker if order is older than expiry time
        if order.expires_at < timezone.now():
            cls.order_expires(order)
            return False, new_error(1025)

        # Do not gen if a taker invoice exist. Do not return if it is already locked. Return the old one if still waiting.
        if take_order.taker_bond:
            return True, {
                "bond_invoice": take_order.taker_bond.invoice,
                "bond_satoshis": take_order.taker_bond.num_satoshis,
                "expires_at": take_order.expires_at,
            }

        # If there was no taker_bond object yet, generates one
        take_order.last_satoshis = cls.satoshis_now(order, take_order.amount)
        take_order.last_satoshis_time = timezone.now()
        bond_satoshis = int(take_order.last_satoshis * order.bond_size / 100)
        pos_text = "Buying" if cls.is_buyer(order, user) else "Selling"
        if user.robot.wants_stealth:
            description = f"{config('NODE_ALIAS')} - Payment reference: {order.reference}. This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."
        else:
            description = (
                f"{config('NODE_ALIAS')} - Taking 'Order {order.id}' {pos_text} BTC for {str(float(take_order.amount)) + Currency.currency_dict[str(order.currency.currency)]}"
                + " - Taker bond - This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."
            )

        # Gen hold Invoice
        try:
            hold_payment = LNNode.gen_hold_invoice(
                bond_satoshis,
                description,
                invoice_expiry=order.t_to_expire(Order.Status.TAK),
                cltv_expiry_blocks=cls.compute_cltv_expiry_blocks(order, "taker_bond"),
                order_id=order.id,
                lnpayment_concept=LNPayment.Concepts.TAKEBOND.label,
                time=int(timezone.now().timestamp()),
            )

        except Exception as e:
            if "status = StatusCode.UNAVAILABLE" in str(e):
                return False, new_error(1023)

        take_order.taker_bond = LNPayment.objects.create(
            concept=LNPayment.Concepts.TAKEBOND,
            type=LNPayment.Types.HOLD,
            sender=user,
            receiver=User.objects.get(username=ESCROW_USERNAME),
            invoice=hold_payment["invoice"],
            preimage=hold_payment["preimage"],
            status=LNPayment.Status.INVGEN,
            num_satoshis=bond_satoshis,
            description=description,
            payment_hash=hold_payment["payment_hash"],
            created_at=hold_payment["created_at"],
            expires_at=hold_payment["expires_at"],
            cltv_expiry=hold_payment["cltv_expiry"],
        )

        take_order.expires_at = timezone.now() + timedelta(
            seconds=order.t_to_expire(Order.Status.TAK)
        )
        take_order.save(
            update_fields=[
                "expires_at",
                "last_satoshis",
                "last_satoshis_time",
                "taker_bond",
                "expires_at",
            ]
        )

        order.log(
            f"Taker bond invoice LNPayment({hold_payment['payment_hash']},{str(take_order.taker_bond)}) was created"
        )

        return True, {
            "bond_invoice": hold_payment["invoice"],
            "bond_satoshis": bond_satoshis,
            "expires_at": take_order.expires_at,
        }

    def trade_escrow_received(order):
        """Moves the order forward"""
        # If status is 'Waiting for both' move to Waiting for invoice
        if order.status == Order.Status.WF2:
            order.update_status(Order.Status.WFI)
        # If status is 'Waiting for invoice' move to Chat
        elif order.status == Order.Status.WFE:
            order.update_status(Order.Status.CHA)
            order.expires_at = timezone.now() + timedelta(
                seconds=order.t_to_expire(Order.Status.CHA)
            )
            order.save(update_fields=["expires_at"])
            send_notification.delay(order_id=order.id, message="fiat_exchange_starts")

    @classmethod
    def gen_escrow_hold_invoice(cls, order, user):
        # Do not generate if escrow deposit time has expired
        if order.expires_at < timezone.now():
            cls.order_expires(order)
            return False, new_error(1026)

        # Do not gen if an escrow invoice exist. Do not return if it is already locked. Return the old one if still waiting.
        if order.trade_escrow:
            return True, {
                "escrow_invoice": order.trade_escrow.invoice,
                "escrow_satoshis": order.trade_escrow.num_satoshis,
            }

        # rl31-beta21, hybrid B: price the buyer's swap the seller pays, once, before the invoice
        if cls.is_seller(order, user):
            hybrid_swap.fix_surcharge(order)

        # If there was no taker_bond object yet, generate one
        escrow_satoshis = cls.escrow_amount(order, user)[1][
            "escrow_amount"
        ]  # Amount was fixed when taker bond was locked, fee applied here
        order.log(f"Escrow invoice amount is calculated as {escrow_satoshis} Sats")

        if user.robot.wants_stealth:
            description = f"{config('NODE_ALIAS')} - Payment reference: {order.reference}. This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."
        else:
            description = f"{config('NODE_ALIAS')} - Escrow amount for '{str(order)}' - It WILL FREEZE IN YOUR WALLET. It will be released to the buyer once you confirm you received the fiat. It will automatically return if buyer does not confirm the payment."

        # Gen hold Invoice
        try:
            hold_payment = LNNode.gen_hold_invoice(
                escrow_satoshis,
                description,
                invoice_expiry=order.t_to_expire(Order.Status.WF2),
                cltv_expiry_blocks=cls.compute_cltv_expiry_blocks(
                    order, "trade_escrow"
                ),
                order_id=order.id,
                lnpayment_concept=LNPayment.Concepts.TRESCROW.label,
                time=int(timezone.now().timestamp()),
            )

        except Exception as e:
            if "status = StatusCode.UNAVAILABLE" in str(e):
                return False, new_error(1023)

        order.trade_escrow = LNPayment.objects.create(
            concept=LNPayment.Concepts.TRESCROW,
            type=LNPayment.Types.HOLD,
            sender=user,
            receiver=User.objects.get(username=ESCROW_USERNAME),
            invoice=hold_payment["invoice"],
            preimage=hold_payment["preimage"],
            status=LNPayment.Status.INVGEN,
            num_satoshis=escrow_satoshis,
            description=description,
            payment_hash=hold_payment["payment_hash"],
            created_at=hold_payment["created_at"],
            expires_at=hold_payment["expires_at"],
            cltv_expiry=hold_payment["cltv_expiry"],
        )

        order.save(update_fields=["trade_escrow"])

        order.log(
            f"Trade escrow invoice LNPayment({hold_payment['payment_hash']},{str(order.trade_escrow)}) was created"
        )

        return True, {
            "escrow_invoice": hold_payment["invoice"],
            "escrow_satoshis": escrow_satoshis,
        }

    def settle_escrow(order):
        """Settles the trade escrow hold invoice. Like settle_bond, True only the
        first time: LND reports success again on an already settled invoice."""
        order.trade_escrow.refresh_from_db(fields=["status"])
        if order.trade_escrow.status == LNPayment.Status.SETLED:
            return False
        if LNNode.settle_hold_invoice(order.trade_escrow.preimage):
            order.trade_escrow.status = LNPayment.Status.SETLED
            order.trade_escrow.save(update_fields=["status"])
            order.log("Trade escrow was **settled**")
            return True

    def settle_bond(bond):
        """Settles the bond hold invoice.

        Returns True only the first time: settling an already settled hold
        invoice succeeds in LND, so without this guard a repeated call would
        be reported as a new slash and rewards would be credited again.
        """
        if bond is None:
            return False
        if escrow_flow.is_bond_proxy(bond):  # hybrid: an onchain maker bond, penalized onchain
            return escrow_flow.proxy_settle(bond)
        bond.refresh_from_db(fields=["status"])
        if bond.status == LNPayment.Status.SETLED:
            return False
        if LNNode.settle_hold_invoice(bond.preimage):
            bond.status = LNPayment.Status.SETLED
            bond.save(update_fields=["status"])
            return True

    def return_escrow(order):
        """returns the trade escrow"""
        # No escrow invoice yet (maker cancels in WF2 before it is generated): nothing to
        # return. Without this the cancel raised after settling the bonds, leaving the
        # order stuck and the taker unrewarded.
        if order.trade_escrow is None:
            return False
        if LNNode.cancel_return_hold_invoice(order.trade_escrow.payment_hash):
            order.trade_escrow.status = LNPayment.Status.RETNED
            order.trade_escrow.save(update_fields=["status"])
            order.log("Trade escrow was **unlocked**")
            return True

    def cancel_escrow(order):
        """returns the trade escrow"""
        # Same as return escrow, but used when the invoice was never LOCKED
        if order.trade_escrow is None:
            return False
        if LNNode.cancel_return_hold_invoice(order.trade_escrow.payment_hash):
            order.trade_escrow.status = LNPayment.Status.CANCEL
            order.trade_escrow.save(update_fields=["status"])
            order.log("Trade escrow was **cancelled**")
            return True

    def return_bond(bond):
        """returns a bond"""
        if bond is None:
            return
        if escrow_flow.is_bond_proxy(bond):
            return escrow_flow.proxy_return(bond, LNPayment.Status.RETNED)
        try:
            LNNode.cancel_return_hold_invoice(bond.payment_hash)
            bond.status = LNPayment.Status.RETNED
            bond.save(update_fields=["status"])
            return True
        except Exception as e:
            if "invoice already settled" in str(e):
                bond.status = LNPayment.Status.SETLED
                bond.save(update_fields=["status"])
                return True
            else:
                raise e

    def cancel_onchain_payment(order):
        """Cancel onchain_payment if existing"""

        if order.payout_tx:
            order.payout_tx.status = OnchainPayment.Status.CANCE
            order.payout_tx.save(update_fields=["status"])

            order.log(
                f"Onchain payment OnchainPayment({order.payout_tx.id},{str(order.payout_tx)}) was **cancelled**"
            )

            return True
        else:
            return False

    def cancel_bond(bond):
        """cancel a bond"""
        # Same as return bond, but used when the invoice was never LOCKED
        if bond is None:
            return True
        if escrow_flow.is_bond_proxy(bond):
            return escrow_flow.proxy_return(bond, LNPayment.Status.CANCEL)
        try:
            LNNode.cancel_return_hold_invoice(bond.payment_hash)
            bond.status = LNPayment.Status.CANCEL
            bond.save(update_fields=["status"])
            return True
        except Exception as e:
            if "invoice already settled" in str(e):
                bond.status = LNPayment.Status.SETLED
                bond.save(update_fields=["status"])
                return True
            else:
                raise e

    @classmethod
    def pay_buyer(cls, order):
        """Pays buyer invoice or onchain address"""

        # Pay to buyer invoice
        if not order.is_swap:
            # Background process "follow_invoices" will try to pay this invoice until success
            order.payout.status = LNPayment.Status.FLIGHT
            order.payout.save(update_fields=["status"])

            order.update_status(Order.Status.PAY)
            order.contract_finalization_time = timezone.now()
            order.save(update_fields=["contract_finalization_time"])

            send_notification.delay(order_id=order.id, message="trade_successful")
            order.log("**Paying buyer invoice**")
            return True

        # Pay onchain to address
        else:
            if not order.payout_tx.status == OnchainPayment.Status.VALID:
                return False
            else:
                # Add onchain payment to queue
                order.payout_tx.status = OnchainPayment.Status.QUEUE
                order.payout_tx.save(update_fields=["status"])

                cls.complete_order(order)
                order.contract_finalization_time = timezone.now()
                order.save(update_fields=["contract_finalization_time"])

                send_notification.delay(order_id=order.id, message="trade_successful")
                order.log("**Paying buyer onchain address**")
                return True

    @classmethod
    def complete_order(cls, order):
        """
        Completes the order after the the sats are successfully paid out
        and computes the coordinator revenue.
        """
        if not order.transition_status(
            Order.Status.SUC,
            from_statuses=[Order.Status.FSE, Order.Status.PAY, Order.Status.FAI],
        ):
            return

        # rl31-beta21, hybrid B: the unused part of the seller's swap surcharge goes back
        try:
            hybrid_swap.refund_seller(order)
        except Exception as e:
            order.log(f"Hybrid B: swap surcharge refund failed: {e}", level="ERROR")

        # Computes coordinator trade revenue
        cls.compute_proceeds(order)

    @classmethod
    def confirm_fiat(cls, order, user):
        """If Order is in the CHAT states:
        If user is buyer: fiat_sent goes to true.
        If User is seller and fiat_sent is true: settle the escrow and pay buyer invoice!
        """

        if order.status == Order.Status.CHA or order.status == Order.Status.FSE:
            # If buyer mark fiat sent
            if cls.is_buyer(order, user):
                order.update_status(Order.Status.FSE)
                order.is_fiat_sent = True
                order.save(update_fields=["is_fiat_sent"])

                order.log("Buyer confirmed 'fiat sent'")
                cls._clear_collab_cancel_requests(order, "the buyer confirmed 'fiat sent'")

            # If seller and fiat was sent, SETTLE ESCROW AND PAY BUYER INVOICE
            elif cls.is_seller(order, user):
                if not order.is_fiat_sent:
                    return False, new_error(1027)

                if escrow_flow.is_onchain(order):
                    try:
                        escrow_flow.seller_confirms(order)
                    except escrow_flow.EscrowError as e:
                        return False, {"bad_request": str(e)}
                    cls.return_bond(order.taker_bond)
                    cls.return_bond(order.maker_bond)
                    order.log("Taker bond was **unlocked**")
                    order.log("Maker bond was **unlocked**")
                    return True, None

                # Make sure the trade escrow is at least as big as the buyer invoice
                num_satoshis = (
                    order.payout_tx.num_satoshis
                    if order.is_swap
                    else order.payout.num_satoshis
                )
                if order.trade_escrow.num_satoshis <= num_satoshis:
                    return False, new_error(1028)

                # !!! KEY LINE - SETTLES THE TRADE ESCROW !!!
                if cls.settle_escrow(order):
                    order.trade_escrow.status = LNPayment.Status.SETLED
                    order.trade_escrow.save(update_fields=["status"])

                # Double check the escrow is settled.
                if LNNode.double_check_htlc_is_settled(order.trade_escrow.payment_hash):
                    # RETURN THE BONDS
                    cls.return_bond(order.taker_bond)
                    cls.return_bond(order.maker_bond)
                    order.log("Taker bond was **unlocked**")
                    order.log("Maker bond was **unlocked**")
                    # !!! KEY LINE - PAYS THE BUYER INVOICE !!!
                    cls.pay_buyer(order)

                    return True, None

        else:
            return False, new_error(1029)

        return True, None

    @classmethod
    def undo_confirm_fiat_sent(cls, order, user):
        """If Order is in the CHAT states:
        If user is buyer: fiat_sent goes to true.
        """
        if not cls.is_buyer(order, user):
            return False, new_error(1030)

        if order.status != Order.Status.FSE:
            return False, new_error(1031)
        order.update_status(Order.Status.CHA)
        order.is_fiat_sent = False
        order.reverted_fiat_sent = True
        order.save(update_fields=["is_fiat_sent", "reverted_fiat_sent"])
        # a request to cancel made before "fiat sent" must be made again (and accepted again)
        cls._clear_collab_cancel_requests(order, "the buyer reverted 'fiat sent'")

        order.log(
            f"Buyer Robot({user.robot.id},{user.username}) reverted the confirmation of 'fiat sent'"
        )

        return True, None

    def pause_unpause_public_order(order, user):
        if not order.maker == user:
            return False, new_error(1032)
        else:
            if order.status == Order.Status.PUB:
                order.update_status(Order.Status.PAU)
                order.log(
                    f"Robot({user.robot.id},{user.username}) paused the public order"
                )

                nostr_send_order_event.delay(order_id=order.id)
            elif order.status == Order.Status.PAU:
                order.update_status(Order.Status.PUB)
                order.log(
                    f"Robot({user.robot.id},{user.username}) made public the paused order"
                )

                nostr_send_order_event.delay(order_id=order.id)
            else:
                order.log(
                    f"Robot({user.robot.id},{user.username}) tried to pause/unpause an order that was not public or paused",
                    level="WARN",
                )
                return False, new_error(1033)

        return True, None

    @classmethod
    def rate_platform(cls, user, rating):
        user.robot.platform_rating = rating
        user.robot.save(update_fields=["platform_rating"])
        return True, None

    @classmethod
    def reward_source_problem(cls, order, slashed_bond, staked_bond, reward):
        """Why a slashed bond must not be rewarded, or None: one bond is this order's
        maker bond and the other a taker bond of another robot (the taker's link is
        already cleared when the order goes back to the book, so it can't be required),
        the slashed bond was never rewarded under another order, it is settled in the
        database AND in LND (the sats really are the coordinator's), and the reward is
        not larger than the smaller bond."""
        pair = {slashed_bond.pk, staked_bond.pk}
        if order.maker_bond_id not in pair or len(pair) != 2:
            return "the bonds are not this order's maker bond and a taker bond"
        other = staked_bond if slashed_bond.pk == order.maker_bond_id else slashed_bond
        if other.concept != LNPayment.Concepts.TAKEBOND:
            return "the other bond is not a taker bond"
        if slashed_bond.sender_id == staked_bond.sender_id:
            return "slashed and staked bond are the same robot's"
        ensure_ledger()
        with connection.cursor() as c:
            c.execute(
                f"SELECT 1 FROM {LEDGER_TABLE} WHERE kind = 'slash_reward' "
                "AND fingerprint LIKE %s AND order_id <> %s LIMIT 1",
                [f"slash_reward:%:{slashed_bond.payment_hash}", order.id],
            )
            if c.fetchone():
                return "the slashed bond was already rewarded in another order"
        slashed_bond.refresh_from_db(fields=["status"])
        if slashed_bond.status != LNPayment.Status.SETLED:
            return "the slashed bond is not settled"
        if reward < 0 or reward > min(slashed_bond.num_satoshis, staked_bond.num_satoshis):
            return f"reward {reward} is larger than the smaller bond"
        if escrow_flow.is_bond_proxy(slashed_bond):
            # hybrid: the onchain maker bond went to the coordinator in its penalty transaction
            if not escrow_flow.proxy_is_penalized(slashed_bond):
                return "the onchain maker bond is not penalized"
            return None
        try:
            if not LNNode.double_check_htlc_is_settled(slashed_bond.payment_hash):
                return "the lightning node does not show the slashed bond as settled"
        except Exception as e:
            return f"could not check the slashed bond in the lightning node ({e})"
        return None

    @classmethod
    def add_slashed_rewards(cls, order, slashed_bond, staked_bond):
        """
        When a bond is slashed due to overtime, rewards the user that was waiting.

        slashed_bond is the bond settled by the robot who forfeits his bond.
        staked_bond is the bond that was at stake by the robot who is rewarded.

        It may happen that the Sats at stake by the maker are larger than the Sats
        at stake by the taker (range amount orders where the taker does not take the
        maximum available). In those cases, the change is added back also to the robot
        that was slashed (discounted by the forfeited amount).
        """
        reward_fraction = config("SLASHED_BOND_REWARD_SPLIT", cast=float, default=0.5)
        if staked_bond is None:
            order.log(
                f"Reward for slashed bond {slashed_bond.payment_hash} NOT CREDITED: no staked bond",
                level="WARN",
            )
            return

        # What the coordinator really gets from the slashed bond: a Lightning bond whole; an
        # onchain maker bond behind a proxy (hybrid B) only its penalty output, the rest went
        # to the miners.
        received = slashed_bond.num_satoshis
        if escrow_flow.is_bond_proxy(slashed_bond):
            # rl31-beta22 (order #23): the upstream "return" of a maker bond bigger than the
            # taker's (range orders) does not apply to an onchain bond: the whole bond was
            # penalized onchain, nothing is the faulty maker's any more. Upstream credited it
            # the difference as rewards (1,830 of the 1,830 the coordinator got). Now the
            # innocent taker gets the reward share of what the penalty paid, at most of its
            # own bond, and the coordinator keeps the rest.
            received = escrow_flow.proxy_penalty_sats(slashed_bond)
            if received <= 0:
                order.log(
                    f"Reward for slashed bond {slashed_bond.payment_hash} NOT CREDITED: the penalty pays nothing",
                    level="WARN",
                )
                return
            slashed_satoshis = min(received, staked_bond.num_satoshis)
            slashed_return = 0
        elif staked_bond.num_satoshis < slashed_bond.num_satoshis:
            slashed_satoshis = min(slashed_bond.num_satoshis, staked_bond.num_satoshis)
            slashed_return = int(slashed_bond.num_satoshis - slashed_satoshis)
        else:
            slashed_satoshis = slashed_bond.num_satoshis
            slashed_return = 0

        reward = int(slashed_satoshis * reward_fraction)
        rewarded_robot = staked_bond.sender.robot
        problem = cls.reward_source_problem(order, slashed_bond, staked_bond, reward)
        if problem:
            order.log(
                f"Reward for slashed bond {slashed_bond.payment_hash} NOT CREDITED: {problem}",
                level="WARN",
            )
            return
        # Upstream's guard (v0.8.8, LNPayment.rewarded_at): only the call that marks the
        # bond as rewarded goes on. Kept together with the ledger below.
        claimed = LNPayment.objects.filter(
            pk=slashed_bond.pk, rewarded_at__isnull=True
        ).update(rewarded_at=timezone.now())
        if not claimed:
            order.log(
                f"Reward for slashed bond {slashed_bond.payment_hash} NOT CREDITED: already rewarded",
                level="WARN",
            )
            return
        # One credit per slashed bond, enforced by the ledger's unique fingerprint: a
        # second call for the same bond (concurrent cancels, retries) credits nothing,
        # and neither proceeds nor the devfund donation are counted again.
        if not ledger_credit(
            rewarded_robot,
            reward,
            "slash_reward",
            f"slash_reward:{order.id}:{slashed_bond.payment_hash}",
            order_id=order.id,
        ):
            order.log(
                f"Slashed bond {slashed_bond.payment_hash} was already rewarded: DUPLICATE CREDIT REFUSED",
                level="WARN",
            )
            return

        slashed_robot_log = ""
        # The coordinator may hold big returns for review instead of crediting them (22 oct
        # 2026: the exploit lived on these, a bond far bigger than the take, cancelled at
        # once). Held sats stay with the coordinator; an admin credits them if legitimate.
        hold_above = config("HOLD_SLASHED_RETURN_ABOVE", cast=int, default=0)
        if slashed_return > 100 and hold_above and slashed_return > hold_above:
            slashed_robot = slashed_bond.sender.robot
            slashed_robot_log = f"Robot({slashed_robot.id},{slashed_robot.user.username}) return of {slashed_return} Sats HELD FOR REVIEW"
        elif slashed_return > 100:
            slashed_robot = slashed_bond.sender.robot
            ledger_credit(
                slashed_robot,
                slashed_return,
                "slash_return",
                f"slash_return:{order.id}:{slashed_bond.payment_hash}",
                order_id=order.id,
            )
            slashed_robot_log = f"Robot({slashed_robot.id},{slashed_robot.user.username}) was returned {slashed_return} Sats)"

        if escrow_flow.is_bond_proxy(slashed_bond):
            new_proceeds = int(received - reward)  # what the penalty really paid, minus the reward
        else:
            new_proceeds = int(slashed_satoshis * (1 - reward_fraction))
        Order.objects.filter(pk=order.pk).update(proceeds=F("proceeds") + new_proceeds)
        order.refresh_from_db(fields=["proceeds"])
        transaction.on_commit(
            lambda: send_devfund_donation.delay(order.id, new_proceeds, "slashed bond")
        )
        order.log(
            f"Robot({rewarded_robot.id},{rewarded_robot.user.username}) was rewarded {reward} Sats. {slashed_robot_log}"
        )
        return

    @classmethod
    def withdraw_rewards(cls, user, invoice, routing_budget_ppm):
        # only a user with positive withdraw balance can use this

        with transaction.atomic():
            user.robot = Robot.objects.select_for_update().get(pk=user.robot.pk)

            if user.robot.earned_rewards < 1:
                return False, new_error(3003)

            # Pay at most what the ledger backs and has already become available, and
            # at most REWARD_WITHDRAW_DAILY_MAX per robot and day. A balance bigger
            # than its ledger (inflated by some bug) is never paid beyond the ledger.
            num_satoshis = withdrawable_rewards(user.robot)
            if num_satoshis < 1:
                sats, at = rewards_wait(user.robot)
                when = (
                    f"You can withdraw {sats} Sats from {at:%Y-%m-%d %H:%M} UTC."
                    if at
                    else "Try again later."
                )
                return False, {
                    "bad_invoice": f"Your rewards are not available for withdrawal yet. {when}"
                }
            withdrawn_balance = num_satoshis

            # Optional limits on what leaves as rewards, whatever inflated a balance:
            # one withdrawal per robot every REWARD_WITHDRAW_COOLDOWN seconds, and at
            # most REWARD_WITHDRAW_GLOBAL_DAILY_MAX Sats for all robots in 24 hours.
            withdrawals = LNPayment.objects.filter(
                concept=LNPayment.Concepts.WITHREWA,
                status__in=[
                    LNPayment.Status.VALIDI,
                    LNPayment.Status.FLIGHT,
                    LNPayment.Status.SUCCED,
                ],
            )
            # The refusals say when to come back, so nobody has to guess.
            cooldown = config("REWARD_WITHDRAW_COOLDOWN", cast=int, default=0)
            if cooldown:
                last = withdrawals.filter(receiver=user).order_by("-created_at").first()
                if last and last.created_at > timezone.now() - timedelta(
                    seconds=cooldown
                ):
                    until = last.created_at + timedelta(seconds=cooldown)
                    return False, {
                        "bad_invoice": "You withdrew your rewards recently. You can "
                        f"withdraw again from {until:%Y-%m-%d %H:%M} UTC."
                    }
            global_max = config("REWARD_WITHDRAW_GLOBAL_DAILY_MAX", cast=int, default=0)
            if global_max:
                recent = withdrawals.filter(
                    created_at__gt=timezone.now() - timedelta(hours=24)
                ).order_by("created_at")
                withdrawn = recent.aggregate(sats=Sum("num_satoshis"))["sats"] or 0
                if withdrawn + num_satoshis > global_max:
                    # Room comes back as past withdrawals leave the 24-hour window.
                    until, freed = None, 0
                    excess = withdrawn + num_satoshis - global_max
                    if num_satoshis <= global_max:
                        for created_at, sats in recent.values_list(
                            "created_at", "num_satoshis"
                        ):
                            freed += sats
                            if freed >= excess:
                                until = created_at + timedelta(hours=24)
                                break
                    when = (
                        f"Try again from {until:%Y-%m-%d %H:%M} UTC."
                        if until
                        else "Try again later."
                    )
                    return False, {
                        "bad_invoice": f"Reward withdrawals are paused for now. {when}"
                    }

            if routing_budget_ppm is not None and routing_budget_ppm is not False:
                routing_budget_sats = float(num_satoshis) * (
                    float(routing_budget_ppm) / 1_000_000
                )
                num_satoshis = int(num_satoshis - routing_budget_sats)
            else:
                # start deprecate in the future
                routing_budget_sats = int(
                    max(
                        num_satoshis * float(config("PROPORTIONAL_ROUTING_FEE_LIMIT")),
                        float(config("MIN_FLAT_ROUTING_FEE_LIMIT_REWARD")),
                    )
                )  # 1000 ppm or 2 sats
                routing_budget_ppm = (
                    routing_budget_sats / float(num_satoshis)
                ) * 1_000_000
                # end deprecate

            reward_payout = LNNode.validate_ln_invoice(
                invoice, num_satoshis, routing_budget_ppm
            )

            if not reward_payout["valid"]:
                return False, reward_payout["context"]

            try:
                destination = LNNode.decode_payreq(invoice).destination or None
            except Exception:
                destination = None

            # An invoice of the coordinator's own node can't be paid (LND refuses
            # self-payments): refuse it before anything is debited.
            if destination is not None and destination == LNNode.get_identity_pubkey():
                return False, {"bad_invoice": SELF_INVOICE_ERROR}

            # Nodes that rewards are never paid to (the coordinator's blocklist, e.g. the
            # nodes of a known exploit): the balance stays with the coordinator.
            blocked = config("BLOCKED_PAYOUT_NODES", cast=Csv(), default="")
            if blocked and destination in blocked:
                return False, {"bad_invoice": "Invalid invoice"}

            try:
                with transaction.atomic():
                    lnpayment = LNPayment.objects.create(
                        concept=LNPayment.Concepts.WITHREWA,
                        type=LNPayment.Types.NORM,
                        sender=User.objects.get(username=ESCROW_USERNAME),
                        status=LNPayment.Status.VALIDI,
                        receiver=user,
                        invoice=invoice,
                        num_satoshis=num_satoshis,
                        description=reward_payout["description"],
                        payment_hash=reward_payout["payment_hash"],
                        created_at=reward_payout["created_at"],
                        expires_at=reward_payout["expires_at"],
                        # When the withdrawal started: reconcile_reward_withdrawals
                        # counts the age from here, not from the invoice timestamp.
                        last_routing_time=timezone.now(),
                    )
            except Exception:
                return False, new_error(3004)

            if not ledger_add(
                user.robot.pk,
                -withdrawn_balance,
                "withdraw",
                f"withdraw:{lnpayment.payment_hash}",
            ):
                return False, new_error(3004)

            # Take exactly the withdrawn balance out (credits that arrive while
            # the payment is in flight are kept, not wiped).
            Robot.objects.filter(pk=user.robot.pk).update(
                earned_rewards=F("earned_rewards") - withdrawn_balance
            )

        # Pays the invoice. pay_invoice resolves its own errors; anything that
        # still escapes is treated as uncertain (no refund, no HTTP 500).
        try:
            paid, failure_reason = LNNode.pay_invoice(lnpayment)
        except Exception as e:
            print(f"withdraw_rewards {lnpayment.payment_hash}: {e}", flush=True)
            paid, failure_reason = False, "Payment status is uncertain"
        if paid:
            Robot.objects.filter(pk=user.robot.pk).update(
                claimed_rewards=F("claimed_rewards") + num_satoshis
            )
            return True, None

        # Re-fetch lnpayment to get the status written by pay_invoice.
        lnpayment.refresh_from_db(fields=["status"])

        # Only restore rewards when the node has confirmed the payment definitively
        # failed (FAILRO). Any other outcome — stream ended without a final status
        # (VALIDI, unchanged) or still in-flight (FLIGHT on CLN PENDING) — means the
        # HTLC may still settle. Restoring rewards in that window would allow a second
        # withdrawal against the same funds. The LNPayment row with its payment_hash
        # stays in the DB; a retry with the same invoice is blocked by the duplicate-
        # hash guard above (error 3004) until the hash is resolved or expires.
        if lnpayment.status == LNPayment.Status.FAILRO:
            # The refunded sats were already withdrawable: they come back available
            # right away, not after REWARD_WITHDRAW_DELAY like a new reward.
            with transaction.atomic():
                if ledger_add(
                    user.robot.pk,
                    withdrawn_balance,
                    "withdraw_refund",
                    f"withdraw_refund:{lnpayment.payment_hash}",
                ):
                    Robot.objects.filter(pk=user.robot.pk).update(
                        earned_rewards=F("earned_rewards") + withdrawn_balance
                    )
            if failure_reason == SELF_INVOICE_ERROR:
                return False, {"bad_invoice": SELF_INVOICE_ERROR}
            return False, new_error(3005, {"failure_reason": failure_reason})

        # Payment outcome is ambiguous (in-flight or stream ended without final status).
        # Rewards remain at 0 until the payment resolves. The user should retry later.
        return False, new_error(3006, {"failure_reason": failure_reason})

    @classmethod
    def reconcile_reward_withdrawals(cls):
        """Settles reward withdrawals left in VALIDI/FLIGHT by a request that was cut
        short (worker killed by the gunicorn timeout, node restart...), once the node
        knows how they ended:

        - succeeded: SUCCED and the amount counted as claimed, as the request does;
        - failed, or never started and the invoice already expired: FAILRO and the
          withdrawn balance back through the reward ledger (fingerprint
          withdraw_refund:<hash>, the same one the request itself uses, so it is
          refunded once whoever gets there first);
        - in flight, not started but still payable, or node unreachable: left for
          the next run.

        The payment row is re-read under a row lock and only changed while still
        VALIDI/FLIGHT, so running it twice (or alongside the request) is harmless.
        """
        pending = (LNPayment.Status.VALIDI, LNPayment.Status.FLIGHT)
        stale = timezone.now() - timedelta(
            seconds=config("REWARD_RECONCILE_AFTER_SECONDS", cast=int, default=300)
        )
        queryset = LNPayment.objects.filter(
            concept=LNPayment.Concepts.WITHREWA, status__in=pending
        ).filter(
            Q(last_routing_time__lt=stale)
            | Q(last_routing_time__isnull=True, created_at__lt=stale)
        )

        results = {}
        for lnpayment in queryset:
            payment_hash = lnpayment.payment_hash
            try:
                node = LNNode.track_payment(lnpayment)
            except Exception as e:
                results[payment_hash] = f"node lookup failed: {e}"
                continue

            new_status = node["status"]
            if new_status is None and lnpayment.expires_at < timezone.now():
                new_status = LNPayment.Status.FAILRO
            if new_status not in (LNPayment.Status.SUCCED, LNPayment.Status.FAILRO):
                continue

            with transaction.atomic():
                lnpayment = LNPayment.objects.select_for_update().get(pk=payment_hash)
                if lnpayment.status not in pending:
                    continue
                robot = (
                    Robot.objects.select_for_update()
                    .filter(user_id=lnpayment.receiver_id)
                    .first()
                )
                lnpayment.status = new_status
                if new_status == LNPayment.Status.SUCCED:
                    lnpayment.fee = node["fee"]
                    lnpayment.preimage = node["preimage"]
                    lnpayment.save(update_fields=["status", "fee", "preimage"])
                    if robot is not None:
                        Robot.objects.filter(pk=robot.pk).update(
                            claimed_rewards=F("claimed_rewards")
                            + lnpayment.num_satoshis
                        )
                    results[payment_hash] = "succeeded"
                    print(
                        f"REWARD WITHDRAWAL RECONCILED {payment_hash}: succeeded",
                        flush=True,
                    )
                    continue

                lnpayment.failure_reason = node["failure_reason"]
                lnpayment.save(update_fields=["status", "failure_reason"])
                # What the withdrawal took out of the ledger (it can be more than
                # num_satoshis: the routing budget comes out of the balance too);
                # rows older than the ledger fall back to the payment itself.
                withdrawn = ledger_amount(f"withdraw:{payment_hash}")
                if withdrawn < 0:
                    refund = -withdrawn
                else:
                    refund = lnpayment.num_satoshis
                    if lnpayment.routing_budget_ppm > 0:
                        refund += int(lnpayment.routing_budget_sats)
                if robot is None:
                    results[payment_hash] = "failed, robot not found, nothing refunded"
                elif ledger_add(
                    robot.pk,
                    refund,
                    "withdraw_refund",
                    f"withdraw_refund:{payment_hash}",
                ):
                    # Back available right away, like the request's own refund.
                    Robot.objects.filter(pk=robot.pk).update(
                        earned_rewards=F("earned_rewards") + refund
                    )
                    results[payment_hash] = f"failed, {refund} Sats refunded"
                else:
                    results[payment_hash] = "failed, already refunded"
                print(
                    f"REWARD WITHDRAWAL RECONCILED {payment_hash}: "
                    f"{results[payment_hash]}",
                    flush=True,
                )

        return results

    @classmethod
    def compute_proceeds(cls, order):
        """
        Computes Coordinator trade proceeds for finished orders.
        """

        if escrow_flow.is_onchain(order):
            new_proceeds = int(escrow_flow.proceeds(order))
        elif order.is_swap:
            payout_sats = (
                order.payout_tx.sent_satoshis + order.payout_tx.mining_fee_sats
            )
            new_proceeds = int(order.trade_escrow.num_satoshis - payout_sats)
        else:
            payout_sats = order.payout.num_satoshis + order.payout.fee
            new_proceeds = int(order.trade_escrow.num_satoshis - payout_sats)

        if not escrow_flow.is_onchain(order):
            # rl31-beta21: the seller's unused swap surcharge was returned as rewards
            new_proceeds -= int(order.swap_surcharge_refund_sats or 0)

        order.proceeds += new_proceeds
        order.save(update_fields=["proceeds"])

        order.log(
            f"Order({order.id},{str(order)}) proceedings are incremented by {new_proceeds} Sats, totalling {order.proceeds} Sats"
        )

        send_devfund_donation.delay(order.id, new_proceeds, "successful order")

    @classmethod
    def summarize_trade(cls, order, user):
        """
        Summarizes a finished order. Returns a dict with
        amounts, fees, costs, etc, for buyer and seller.
        """
        if order.status not in [Order.Status.SUC, Order.Status.PAY, Order.Status.FAI]:
            return False, new_error(5000)

        context = {}

        users = {"taker": order.taker, "maker": order.maker}
        for order_user in users:
            summary = {}
            summary["trade_fee_percent"] = (
                FEE * MAKER_FEE_SPLIT
                if order_user == "maker"
                else FEE * (1 - MAKER_FEE_SPLIT)
            )
            summary["bond_size_sats"] = (
                order.maker_bond.num_satoshis
                if order_user == "maker"
                else order.taker_bond.num_satoshis
            )
            summary["bond_size_percent"] = order.bond_size
            summary["is_buyer"] = cls.is_buyer(order, users[order_user])

            if summary["is_buyer"]:
                summary["sent_fiat"] = cls.fiat_of(order)
                if order.is_swap:
                    summary["received_sats"] = order.payout_tx.sent_satoshis
                else:
                    summary["received_sats"] = order.payout.num_satoshis
                    summary["payment_hash"] = order.payout.payment_hash
                    summary["preimage"] = (
                        order.payout.preimage if order.payout.preimage else "processing"
                    )
                summary["trade_fee_sats"] = round(
                    order.last_satoshis
                    - summary["received_sats"]
                    - (order.payout.routing_budget_sats if not order.is_swap else 0)
                )
                # Only add context for swap costs if the user is the swap recipient. Peer should not know whether it was a swap
                if users[order_user] == user and order.is_swap:
                    summary["is_swap"] = order.is_swap
                    summary["received_onchain_sats"] = order.payout_tx.sent_satoshis
                    summary["address"] = order.payout_tx.address
                    summary["txid"] = order.payout_tx.txid
                    summary["mining_fee_sats"] = order.payout_tx.mining_fee_sats
                    summary["swap_fee_sats"] = round(
                        order.payout_tx.num_satoshis
                        - order.payout_tx.mining_fee_sats
                        - order.payout_tx.sent_satoshis
                    )
                    summary["swap_fee_percent"] = order.payout_tx.swap_fee_rate
                    summary["trade_fee_sats"] = round(
                        order.last_satoshis
                        - summary["received_sats"]
                        - summary["mining_fee_sats"]
                        - summary["swap_fee_sats"]
                    )
            else:
                summary["sent_sats"] = order.trade_escrow.num_satoshis
                summary["received_fiat"] = cls.fiat_of(order)
                summary["trade_fee_sats"] = round(
                    summary["sent_sats"] - order.last_satoshis
                )
            context[f"{order_user}_summary"] = summary

        platform_summary = {}
        platform_summary["contract_exchange_rate"] = float(cls.fiat_of(order) or 0) / (
            float(order.last_satoshis) / 100_000_000
        )
        if order.last_satoshis_time is not None:
            platform_summary["contract_timestamp"] = order.last_satoshis_time
            if order.contract_finalization_time is None:
                order.contract_finalization_time = timezone.now()
                order.save(update_fields=["contract_finalization_time"])
            platform_summary["contract_total_time"] = (
                order.contract_finalization_time - order.last_satoshis_time
            ).total_seconds()
        if not order.is_swap:
            platform_summary["routing_budget_sats"] = order.payout.routing_budget_sats
            platform_summary["trade_revenue_sats"] = int(
                order.trade_escrow.num_satoshis - order.payout.num_satoshis
            )
        else:
            platform_summary["routing_fee_sats"] = 0
            platform_summary["trade_revenue_sats"] = int(
                order.trade_escrow.num_satoshis - order.payout_tx.num_satoshis
            )
        context["platform_summary"] = platform_summary

        return True, context
