import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta
from hmac import compare_digest

from decimal import Decimal
from decouple import config
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.http import HttpResponseBadRequest
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.authentication import TokenAuthentication
from rest_framework.generics import CreateAPIView, ListAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from api.errors import new_error
from api import order_summary
from api.escrow import flow as escrow_flow
from api import hybrid_swap
from api.logics import Logics, order_lock, rewards_wait, withdrawable_rewards
from api.tasks import cache_market
from api.models import (
    Currency,
    LNPayment,
    MarketTick,
    OnchainPayment,
    Order,
    Notification,
    Robot,
    TakeOrder,
)
from api.notifications import Notifications
from api.oas_schemas import (
    BookViewSchema,
    FederationViewSchema,
    HistoricalViewSchema,
    InfoViewSchema,
    LimitViewSchema,
    MakerViewSchema,
    OrderViewSchema,
    PriceViewSchema,
    RewardViewSchema,
    RobotViewSchema,
    StealthViewSchema,
    ReviewViewSchema,
    TickViewSchema,
    NotificationSchema,
)
from api.serializers import (
    ClaimRewardSerializer,
    InfoSerializer,
    ListOrderSerializer,
    MakeOrderSerializer,
    OrderPublicSerializer,
    PriceSerializer,
    StealthSerializer,
    TickSerializer,
    ReviewSerializer,
    UpdateOrderSerializer,
    ListNotificationSerializer,
    UpdateRobotSerializer,
)
from api.utils import (
    compute_avg_premium,
    get_cln_version,
    get_lnd_version,
    get_robosats_commit,
    parse_int_param,
    verify_signed_message,
    get_federation_short_alias,
    validate_action_signature,
    validate_signed_action_timestamp,
    warn_unsigned_client,
)
from api.nostr import Nostr
from chat.models import Message
from control.models import AccountingDay, BalanceLog

EXP_MAKER_BOND_INVOICE = int(config("EXP_MAKER_BOND_INVOICE"))
RETRY_TIME = int(config("RETRY_TIME"))

# Redis response cache TTLs (seconds) for the hot public endpoints
BOOK_CACHE_TTL = 10
INFO_CACHE_TTL = 30
PRICE_CACHE_TTL = 30


SPAMCOIN_CURRENCY = 1000
SPAMCOIN_METHODS = ("Spamcoin Lightning", "Spamcoin On-Chain")


def spamcoin_only(payment_method):
    """0.9.7: True when every method of the order is a Spamcoin one."""
    text = payment_method or ""
    if "spamcoin" not in text.lower():
        return False
    for name in SPAMCOIN_METHODS:
        text = text.replace(name, "")
    return text.strip() == ""


class MakerView(CreateAPIView):
    serializer_class = MakeOrderSerializer
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    @extend_schema(**MakerViewSchema.post)
    def post(self, request):
        serializer = self.serializer_class(data=request.data)

        if not request.user.is_authenticated:
            return Response(new_error(1036), status.HTTP_400_BAD_REQUEST)

        if not serializer.is_valid():
            return Response(status=status.HTTP_400_BAD_REQUEST)

        # 0.9.17 signed actions (GHSA-22q8-9ghc-jg3h): the bearer token only reads.
        make_signature = serializer.validated_data.get("signature")
        valid, context = validate_signed_action_timestamp(
            request.user, "make", make_signature
        )
        if not valid:
            return Response(context, status.HTTP_400_BAD_REQUEST)

        # In case it gets overwhelming. Limit the number of public orders.
        if Order.objects.filter(status=Order.Status.PUB).count() >= int(
            config("MAX_PUBLIC_ORDERS")
        ):
            return Response(
                new_error(
                    1037,
                    {
                        "coordinator_alias": config(
                            "COORDINATOR_ALIAS", cast=str, default="NoAlias"
                        ),
                        "max_public_orders": config("MAX_PUBLIC_ORDERS", cast=str),
                    },
                ),
                status.HTTP_400_BAD_REQUEST,
            )
        type = serializer.data.get("type")
        currency = serializer.data.get("currency")
        amount = serializer.data.get("amount")
        has_range = serializer.data.get("has_range")
        min_amount = serializer.data.get("min_amount")
        max_amount = serializer.data.get("max_amount")
        payment_method = serializer.data.get("payment_method")
        premium = serializer.data.get("premium")
        satoshis = serializer.data.get("satoshis")
        is_explicit = serializer.data.get("is_explicit")
        fixed_price = serializer.data.get("fixed_price")
        sats_denominated = bool(serializer.data.get("sats_denominated"))
        public_duration = serializer.data.get("public_duration")
        escrow_duration = serializer.data.get("escrow_duration")
        bond_size = serializer.data.get("bond_size")
        latitude = serializer.data.get("latitude")
        longitude = serializer.data.get("longitude")
        password = serializer.data.get("password")
        description = serializer.data.get("description")
        escrow_type = serializer.data.get("escrow_type") or Order.EscrowTypes.LIGHTNING
        if escrow_type == Order.EscrowTypes.ONCHAIN and not escrow_flow.service.enabled():
            return Response(
                {"bad_request": "This coordinator does not offer onchain escrow"},
                status.HTTP_400_BAD_REQUEST,
            )

        # Optional params
        if public_duration is None:
            public_duration = 60 * 60 * settings.DEFAULT_PUBLIC_ORDER_DURATION
        if escrow_duration is None:
            escrow_duration = 60 * settings.INVOICE_AND_ESCROW_DURATION
        if bond_size is None:
            bond_size = settings.DEFAULT_BOND_SIZE
        if has_range is None:
            has_range = False

        # An order can either have an amount or a range (min_amount and max_amount)
        if has_range:
            amount = None
        else:
            min_amount = None
            max_amount = None

        # Either amount or min_max has to be specified.
        if has_range and (min_amount is None or max_amount is None):
            return Response(new_error(1038), status.HTTP_400_BAD_REQUEST)
        elif not has_range and amount is None:
            return Response(new_error(1039), status.HTTP_400_BAD_REQUEST)

        if len(Currency.objects.all()) == 0:
            cache_market()

        # Roblosats rl31-beta19: "丰 sat" order, the amounts are whole sats
        if sats_denominated:
            sizes = [a for a in (amount, min_amount, max_amount) if a is not None]
            try:
                whole = all(float(a) >= 1 and float(a) == int(float(a)) for a in sizes)
            except (TypeError, ValueError):
                whole = False
            if not whole:
                return Response(
                    {"bad_request": "The amount of a sat order is a whole number of sats"},
                    status.HTTP_400_BAD_REQUEST,
                )
            is_explicit = False
            satoshis = None

        # Roblosats rl31-beta17: fixed price per BTC (in the order's currency). The sats come
        # from it, never from the exchange rate; the premium is only informative.
        try:
            currency_obj = Currency.objects.filter(id=currency).first()
        except (TypeError, ValueError):
            currency_obj = None
        if currency_obj is None:
            return Response(
                new_error(1058, {"currency_id": currency}), status.HTTP_400_BAD_REQUEST
            )

        # Roblosats 0.9.7: a "丰 sat" order whose only methods are Spamcoin is paid in Spamcoin
        # (currency 1000). Kilobot #25: "Spamcoin Lightning" at a 15% premium arrived as EUR
        # from an app whose currency selector had not followed the method. A relative price
        # means the same in any currency, so it is normalized; a fixed price in another
        # currency cannot be converted without guessing, so it is refused.
        if sats_denominated and spamcoin_only(payment_method) and currency_obj.currency != SPAMCOIN_CURRENCY:
            spam_obj = Currency.objects.filter(currency=SPAMCOIN_CURRENCY).first()
            if fixed_price is None and spam_obj is not None:
                currency_obj = spam_obj
                currency = spam_obj.id
            else:
                return Response(
                    {"bad_request": "An order paid only with Spamcoin methods takes its fixed price in Spamsats (Spamcoin, currency 1000)"},
                    status.HTTP_400_BAD_REQUEST,
                )

        if fixed_price is not None:
            try:
                fixed_ok = float(fixed_price) > 0
            except (TypeError, ValueError):
                fixed_ok = False
            if fixed_ok:
                fixed_price = Decimal(str(fixed_price))
            if not fixed_ok:
                return Response(
                    {"bad_request": "The fixed price must be greater than 0"},
                    status.HTTP_400_BAD_REQUEST,
                )
            is_explicit = False
            satoshis = None
        elif not is_explicit and not Logics.market_rate(currency_obj):
            return Response(
                {
                    "bad_request": "There is no market price for this currency right now: use a fixed price"
                },
                status.HTTP_400_BAD_REQUEST,
            )

        # Serialize concurrent make/take attempts from the same robot by locking
        # its row for the duration of the check-then-create. This closes the TOCTOU
        # window between validate_already_maker_or_taker (SELECT) and order.save()
        # (INSERT) that would otherwise allow parallel requests to each observe "no
        # active order" and both succeed.
        with transaction.atomic():
            Robot.objects.select_for_update().get(pk=request.user.robot.pk)

            # Only allow users who are not already engaged in an order
            valid, context, _ = Logics.validate_already_maker_or_taker(request.user)
            if not valid:
                return Response(context, status.HTTP_409_CONFLICT)

            # Creates a new order
            order = Order(
                type=type,
                currency=currency_obj,
                amount=amount,
                has_range=has_range,
                min_amount=min_amount,
                max_amount=max_amount,
                payment_method=payment_method,
                premium=premium,
                satoshis=satoshis,
                is_explicit=is_explicit,
                fixed_price=fixed_price,
                sats_denominated=sats_denominated,
                expires_at=timezone.now() + timedelta(seconds=EXP_MAKER_BOND_INVOICE),
                maker=request.user,
                public_duration=public_duration,
                escrow_duration=escrow_duration,
                bond_size=bond_size,
                latitude=latitude,
                longitude=longitude,
                password=password,
                description=description,
                escrow_type=escrow_type,
            )

            if fixed_price is not None:
                # informative only (and kept inside the field): 0 without a market price
                order.premium = Logics.fixed_price_premium(order) or 0
            order.last_satoshis = order.t0_satoshis = Logics.satoshis_now(order)

            if escrow_type == Order.EscrowTypes.ONCHAIN and not escrow_flow.robot_allowed(request.user):
                return Response(
                    {"bad_request": "Onchain escrow is only open to some robots on this coordinator for now"},
                    status.HTTP_400_BAD_REQUEST,
                )
            if escrow_type == Order.EscrowTypes.ONCHAIN:
                size_error = escrow_flow.onchain_size_error(order)
                if size_error:
                    return Response({"bad_request": size_error}, status.HTTP_400_BAD_REQUEST)
                # The maker's bond is an on-chain deposit: give it the on-chain window, not the
                # Lightning bond invoice's EXP_MAKER_BOND_INVOICE set above (16 nov 2026).
                order.expires_at = timezone.now() + timedelta(seconds=order.t_to_expire(Order.Status.WFB))
            else:
                valid, context = Logics.validate_order_size(order)
                if not valid:
                    return Response(context, status.HTTP_400_BAD_REQUEST)

            valid, context = Logics.validate_location(order)
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

            order.save()

        order.log(
            f"Order({order.id},{order}) created by Robot({request.user.robot.id},{request.user})"
        )
        if not make_signature:
            warn_unsigned_client(request.user, order)
        return Response(ListOrderSerializer(order).data, status=status.HTTP_201_CREATED)


class OrderView(viewsets.ViewSet):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = UpdateOrderSerializer
    lookup_url_kwarg = "order_id"

    @extend_schema(**OrderViewSchema.get)
    @staticmethod
    def _add_lightning_take_swap(order, data):
        """rl31-beta21, hybrid B: a seller taking an onchain BUY with Lightning pays the buyer's
        swap to onchain; the take screen shows the estimate."""
        if (
            order.status in (Order.Status.PUB, Order.Status.TAK)
            and order.type == Order.Types.BUY
            and escrow_flow.is_onchain(order)
            and not data.get("is_maker")
            and escrow_flow.lightning_taker_enabled()
        ):
            quote = hybrid_swap.take_quote(order)
            if quote:
                data["lightning_take_swap"] = quote

    def get(self, request, format=None):
        """
        Full trade pipeline takes place while looking/refreshing the order page.
        """
        order_id = request.GET.get(self.lookup_url_kwarg)

        if not request.user.is_authenticated:
            return Response(new_error(1040), status=status.HTTP_400_BAD_REQUEST)

        if order_id is None:
            return Response(new_error(1041), status=status.HTTP_400_BAD_REQUEST)

        order_id, error = parse_int_param(order_id, 1042)
        if error is not None:
            return Response(error, status=status.HTTP_400_BAD_REQUEST)

        order = Order.objects.filter(id=order_id)

        # check if exactly one order is found in the db
        if len(order) != 1:
            return Response(new_error(1042), status.HTTP_404_NOT_FOUND)

        # This is our order.
        order = order[0]

        data = ListOrderSerializer(order).data
        # rl31-beta19: a "丰 sat" order (amounts in sats): what is paid in exchange, in its currency
        if order.sats_denominated:
            data["sats_denominated"] = True
            for key, sats in (("exchange_amount", order.amount), ("exchange_min_amount", order.min_amount),
                              ("exchange_max_amount", order.max_amount)):
                total = Logics.exchange_total(order, sats) if sats is not None else None
                data[key] = None if total is None else f"{total:.8f}".rstrip("0").rstrip(".")
        take_order = TakeOrder.objects.filter(
            taker=request.user, order=order, expires_at__gt=timezone.now()
        )

        # Add booleans if user is maker, taker, partipant, buyer or seller
        data["is_maker"] = order.maker == request.user
        data["is_taker"] = order.taker == request.user or take_order.exists()
        data["is_participant"] = data["is_maker"] or data["is_taker"]
        if take_order.exists():
            # Roblosats: the taker's deadline to lock its bond (not the order's public expiry)
            data["take_expires_at"] = take_order.first().expires_at
        data["has_password"] = order.password is not None

        # 0.9.8: a robot whose onchain take is over (another taker locked first, or its take
        # expired) still has its bond here: it sees that bond, and only that, to take it back.
        if not data["is_participant"]:
            lost = escrow_flow.lost_take_view(order, request.user)
            if lost is not None:
                return Response(lost, status.HTTP_200_OK)

        # 2) If order has been cancelled
        # (Roblosats: an onchain order still has its bonds, a return or leftovers to settle
        # on chain: its traders keep seeing it. 16 nov 2026 QA: a maker could not get its
        # bond back from a cancelled public order.)
        if (order.status == Order.Status.UCA or order.status == Order.Status.CCA) and not (
            (escrow_flow.is_onchain(order) or escrow_flow.has_any_proxy(order)) and data["is_participant"]
        ):
            return Response(new_error(1043), status.HTTP_400_BAD_REQUEST)

        data["total_secs_exp"] = order.t_to_expire(order.status)

        # if user is under a limit (penalty), inform him.
        is_penalized, time_out = Logics.is_penalized(request.user)
        if is_penalized:
            data["penalty"] = request.user.robot.penalty_expiration

        # 3.a) If not a participant and order is not public, forbid.
        if (
            order.maker != request.user
            and order.taker != request.user
            and order.status != Order.Status.PUB
        ):
            return Response(new_error(1044), status.HTTP_403_FORBIDDEN)

        data["maker_nick"] = str(order.maker)
        data["maker_hash_id"] = str(order.maker.robot.hash_id)
        data["maker_nostr_pubkey"] = str(order.maker.robot.nostr_pubkey)
        data["description"] = order.description

        # Add activity status of participants based on last_seen
        data["maker_status"] = Logics.user_activity_status(order.maker.last_login)
        if order.taker is not None:
            data["taker_status"] = Logics.user_activity_status(order.taker.last_login)

        # 3.b) Non participants can view details (but only if PUB)
        if not data["is_participant"] and order.status == Order.Status.PUB:
            data["price_now"], data["premium_now"] = Logics.price_and_premium_now(order)
            data["satoshis_now"] = Logics.satoshis_now(order)
            # Password-protected orders: redact location and description for non-participants
            # so that the precise meeting point and extra details stay private until the
            # password is provided at take-time.  payment_method is kept visible so that
            # a potential taker can decide whether the trade suits them before committing.
            if order.password is not None:
                data["latitude"] = None
                data["longitude"] = None
                data["description"] = None
            self._add_lightning_take_swap(order, data)
            return Response(data, status=status.HTTP_200_OK)

        # 4) If order is between public and WF2
        if order.status >= Order.Status.PUB and order.status < Order.Status.WF2:
            data["price_now"], data["premium_now"] = Logics.price_and_premium_now(order)
            if take_order.exists():
                data["satoshis_now"] = Logics.satoshis_now(
                    order, take_order.first().amount
                )
            else:
                data["satoshis_now"] = Logics.satoshis_now(order)

        # For participants add positions, nicks and status as a message and hold invoices status
        data["is_buyer"] = Logics.is_buyer(order, request.user)
        data["is_seller"] = Logics.is_seller(order, request.user)
        data["taker_nick"] = str(order.taker)
        if order.taker:
            data["taker_hash_id"] = str(order.taker.robot.hash_id)
            data["taker_nostr_pubkey"] = str(order.taker.robot.nostr_pubkey)
        data["status_message"] = Order.Status(order.status).label
        data["is_fiat_sent"] = order.is_fiat_sent
        data["latitude"] = order.latitude
        data["longitude"] = order.longitude
        data["is_disputed"] = order.is_disputed
        data["ur_nick"] = request.user.username
        # Before the taker's bond locks, a taker of a range order sees what it is taking (step 4:
        # satoshis_now for its take's amount); last_satoshis is the order's own (its maximum).
        if not (take_order.exists() and order.status < Order.Status.WF2):
            data["satoshis_now"] = order.last_satoshis
        if order.spamcoin_sats is not None:
            data["spamcoin_sats"] = order.spamcoin_sats

        # Add whether hold invoices are LOCKED (ACCEPTED)
        # Is there a maker bond? If so, True if locked, False otherwise
        if order.maker_bond:
            data["maker_locked"] = order.maker_bond.status == LNPayment.Status.LOCKED
        else:
            data["maker_locked"] = False

        # Is there a taker bond? If so, True if locked, False otherwise
        if order.taker_bond:
            data["taker_locked"] = order.taker_bond.status == LNPayment.Status.LOCKED
        else:
            data["taker_locked"] = False

        if escrow_flow.is_onchain(order):
            data["maker_locked"], data["taker_locked"] = escrow_flow.bonds_locked(order)

        # Is there an escrow? If so, True if locked, False otherwise
        if order.trade_escrow:
            data["escrow_locked"] = order.trade_escrow.status == LNPayment.Status.LOCKED
        else:
            data["escrow_locked"] = False

        # If both bonds are locked, participants can see the final trade amount in sats.
        if order.status in [
            Order.Status.WF2,
            Order.Status.WFI,
            Order.Status.WFE,
            Order.Status.CCA,
            Order.Status.FSE,
            Order.Status.DIS,
            Order.Status.PAY,
            Order.Status.SUC,
            Order.Status.FAI,
        ]:
            if escrow_flow.is_onchain(order):
                data["trade_satoshis"] = order.last_satoshis
            elif (
                order.maker_bond.status
                == order.taker_bond.status
                == LNPayment.Status.LOCKED
            ):
                # Seller sees the amount he sends
                if data["is_seller"]:
                    data["trade_satoshis"] = Logics.escrow_amount(order, request.user)[
                        1
                    ]["escrow_amount"]
                # Buyer sees the amount he receives
                elif data["is_buyer"]:
                    data["trade_satoshis"] = Logics.payout_amount(order, request.user)[
                        1
                    ]["invoice_amount"]

        # 5) If status is 'waiting for maker bond' and user is MAKER, reply with a MAKER hold invoice.
        if order.status == Order.Status.WFB and data["is_maker"] and escrow_flow.is_onchain(order):
            pass
        elif order.status == Order.Status.WFB and data["is_maker"]:
            valid, context = Logics.gen_maker_hold_invoice(order, request.user)
            if valid:
                data = {**data, **context}
            else:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        # 6)  If status is 'Public' and user is PRETAKER, reply with a TAKER hold invoice.
        elif (
            order.status == Order.Status.PUB
            and take_order.exists()
            and order.taker != request.user
        ):
            data["status"] = Order.Status.TAK
            data["total_secs_exp"] = order.t_to_expire(Order.Status.TAK)
            data["amount"] = str(take_order.first().amount)
            if order.sats_denominated:
                total = Logics.exchange_total(order, take_order.first().amount)
                if total is not None:
                    data["exchange_amount"] = f"{total:.8f}".rstrip("0").rstrip(".")

            if escrow_flow.is_onchain(order) and not take_order.first().lightning:
                # Said out loud (0.9.3): apps that kept take_lightning from an earlier Lightning
                # take of this order showed an empty hold invoice instead of the onchain bond.
                valid, context = True, {"take_lightning": False}
            elif not escrow_flow.is_onchain(order) and take_order.first().onchain:
                # Mixta C/D (26 nov 2026): a Lightning order taken with an onchain bond
                valid, context = True, {"take_lightning": False, "take_onchain": True}
            else:
                valid, context = Logics.gen_taker_hold_invoice(order, request.user)
                if escrow_flow.is_onchain(order):
                    context = {**(context or {}), "take_lightning": True}

            if valid:
                data = {**data, **context}
            else:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        # Onchain escrow (Roblosats): no hold invoice nor buyer invoice, the escrow_* data instead
        elif escrow_flow.is_onchain(order) and data["is_participant"] and order.status in (
            Order.Status.WF2,
            Order.Status.WFE,
        ):
            pass

        # 7 a. ) If seller and status is 'WF2' or 'WFE'
        elif data["is_seller"] and (
            order.status == Order.Status.WF2 or order.status == Order.Status.WFE
        ):
            # If the two bonds are locked, reply with an ESCROW hold invoice.
            if (
                order.maker_bond.status
                == order.taker_bond.status
                == LNPayment.Status.LOCKED
            ):
                valid, context = Logics.gen_escrow_hold_invoice(order, request.user)
                if valid:
                    data = {**data, **context}
                else:
                    return Response(context, status.HTTP_400_BAD_REQUEST)

        # 7.b) If user is Buyer and status is 'WF2' or 'WFI'
        elif data["is_buyer"] and (
            order.status == Order.Status.WF2 or order.status == Order.Status.WFI
        ):
            # If the two bonds are locked, reply with an AMOUNT and onchain swap cost so he can send the buyer invoice/address.
            if (
                order.maker_bond.status
                == order.taker_bond.status
                == LNPayment.Status.LOCKED
            ):
                valid, context = Logics.payout_amount(order, request.user)
                if valid:
                    data = {**data, **context}
                else:
                    return Response(context, status.HTTP_400_BAD_REQUEST)

        # 8) If status is 'CHA' or 'FSE' and all HTLCS are in LOCKED
        elif order.status in [Order.Status.WFI, Order.Status.CHA, Order.Status.FSE]:
            # If all bonds are locked.
            if escrow_flow.is_onchain(order) or (
                order.maker_bond.status
                == order.taker_bond.status
                == order.trade_escrow.status
                == LNPayment.Status.LOCKED
            ):
                # add whether a collaborative cancel is pending or has been asked
                if (data["is_maker"] and order.taker_asked_cancel) or (
                    data["is_taker"] and order.maker_asked_cancel
                ):
                    data["pending_cancel"] = True
                elif (data["is_maker"] and order.maker_asked_cancel) or (
                    data["is_taker"] and order.taker_asked_cancel
                ):
                    data["asked_for_cancel"] = True
                else:
                    data["asked_for_cancel"] = False

            # Add index of last chat message. To be used by client on Chat endpoint to fetch latest messages
            messages = Message.objects.filter(order=order)
            if len(messages) == 0:
                data["chat_last_index"] = 0
            else:
                data["chat_last_index"] = messages.latest().index

        # 9) If status is 'DIS' and all HTLCS are in LOCKED
        elif order.status == Order.Status.DIS:
            # add whether the dispute statement has been received
            if data["is_maker"]:
                data["statement_submitted"] = (
                    order.maker_statement is not None and order.maker_statement != ""
                )
            elif data["is_taker"]:
                data["statement_submitted"] = (
                    order.taker_statement is not None and order.taker_statement != ""
                )
        # 26 nov 2026: whether this party's chat is attached to the dispute (in its statement
        # or afterwards); the waiting screens offer to attach it while it is not
        if order.status in (Order.Status.DIS, Order.Status.WFR) and data.get("is_participant"):
            side = "maker" if data["is_maker"] else "taker"
            data["chat_attached"] = Logics.chat_attached(order, side)

        # 9) If status is 'Failed routing', reply with retry amounts, time of next retry and ask for invoice at third.
        elif (
            order.status == Order.Status.FAI and order.payout.receiver == request.user
        ):  # might not be the buyer if after a dispute where winner wins
            data["retries"] = order.payout.routing_attempts
            data["next_retry_time"] = order.payout.last_routing_time + timedelta(
                minutes=RETRY_TIME
            )
            if order.payout.failure_reason:
                data["failure_reason"] = LNPayment.FailureReason(
                    order.payout.failure_reason
                ).label

            if order.payout.status == LNPayment.Status.EXPIRE:
                data["invoice_expired"] = True
                # Add invoice amount once again if invoice was expired.
                data["trade_satoshis"] = Logics.payout_amount(order, request.user)[1][
                    "invoice_amount"
                ]
            if data["is_buyer"] and order.payout.status in (
                LNPayment.Status.FAILRO,
                LNPayment.Status.EXPIRE,
            ):
                valid, context = Logics.payout_amount(order, request.user)
                if valid and context.get("swap_allowed"):
                    data = {**data, **context, "onchain_rescue": True}

        # 10) If status is 'Expired', "Sending", "Finished" or "failed routing", add info for renewal:
        elif order.status in [
            Order.Status.EXP,
            Order.Status.SUC,
            Order.Status.PAY,
            Order.Status.FAI,
        ]:
            data["public_duration"] = order.public_duration
            data["bond_size"] = str(order.bond_size)

            # Adds trade summary
            # (the trade summary reads the Lightning bonds and payout: an onchain order has none,
            # it gets its escrow_* data below; 16 nov 2026 it crashed the release with a 500)
            if order.status in [
                Order.Status.SUC,
                Order.Status.PAY,
                Order.Status.FAI,
            ] and not escrow_flow.is_onchain(order):
                valid, context = Logics.summarize_trade(order, request.user)
                if valid:
                    data = {**data, **context}

            # If status is 'Expired' add expiry reason
            if order.status == Order.Status.EXP:
                data["expiry_reason"] = order.expiry_reason
                data["expiry_message"] = Order.ExpiryReasons(order.expiry_reason).label

            # If status is 'Succes' add final stats and txid if it is a swap
            if order.status == Order.Status.SUC:
                # If buyer and is a swap, add TXID
                if Logics.is_buyer(order, request.user):
                    if order.is_swap:
                        data["num_satoshis"] = order.payout_tx.num_satoshis
                        data["sent_satoshis"] = order.payout_tx.sent_satoshis
                        data["network"] = str(config("NETWORK"))
                        if order.payout_tx.status in [
                            OnchainPayment.Status.MEMPO,
                            OnchainPayment.Status.CONFI,
                        ]:
                            data["txid"] = order.payout_tx.txid
                        elif order.payout_tx.status == OnchainPayment.Status.QUEUE:
                            data["tx_queued"] = True
                            data["address"] = order.payout_tx.address

        if escrow_flow.is_onchain(order):
            data["escrow_type"] = "onchain"
            # The client merges each reply into the order it keeps (Object.assign) and never drops
            # an old error: an empty one clears it (16 nov 2026: the seller's app stuck on 1029
            # "cannot confirm" after a retried confirm, and could not sign the release).
            data["bad_request"] = ""
            if data["is_participant"] or take_order.exists():
                try:
                    data.update(escrow_flow.order_data(order, request.user))
                except escrow_flow.EscrowError as e:
                    data["escrow_error"] = str(e)
        elif escrow_flow.has_proxy(order):
            # Hybrid B: a Lightning order now, but the maker's bond is onchain: the maker's app
            # follows it (and takes it back when it is free) with the usual bond data.
            data["bad_request"] = ""
            data["hybrid_onchain_maker_bond"] = True
            if data["is_maker"]:
                from api.escrow import bonds as onchain_bonds

                data.update(onchain_bonds.bond_data(escrow_flow.proxied_bond(order.maker_bond)))
                data["bond_role"] = "maker"
        elif escrow_flow.has_taker_proxy(order):
            # Mixta C: a Lightning order whose buyer (the taker) put an onchain bond
            data["bad_request"] = ""
            data["hybrid_onchain_taker_bond"] = True
            if order.taker == request.user:
                from api.escrow import bonds as onchain_bonds

                data.update(onchain_bonds.bond_data(escrow_flow.proxied_bond(order.taker_bond)))
                data["bond_role"] = "taker"
        elif take_order.exists() and take_order.first().onchain:
            # Mixta C/D: the onchain bond of a pending take of a Lightning order
            data["bad_request"] = ""
            try:
                data.update(escrow_flow.order_data(order, request.user))
            except escrow_flow.EscrowError as e:
                data["escrow_error"] = str(e)
        data["taker_lightning"] = bool(order.taker_lightning)
        data["maker_lightning"] = bool(getattr(order, "maker_lightning", False))
        data["hybrid_kind"] = escrow_flow.hybrid_kind(order)
        # 0.9.14 (Kilombino TG 15656, #34): once the buyer has a payout, what it receives exactly
        # (its invoice, i.e. the trade minus the routing budget it chose, or its onchain payout)
        if data.get("is_buyer") and not escrow_flow.is_onchain(order):
            try:
                if order.payout is not None and order.payout.num_satoshis:
                    data["payout_sats"] = int(order.payout.num_satoshis)
                    data["payout_routing_budget_sats"] = int(order.payout.routing_budget_sats or 0)
                    data["payout_layer"] = "lightning"
                elif order.payout_tx is not None and order.payout_tx.sent_satoshis:
                    data["payout_sats"] = int(order.payout_tx.sent_satoshis)
                    data["payout_layer"] = "onchain"
            except Exception as e:
                logger.warning(f"Order {order.id}: payout amount not read: {e}")
        # Kilombino TG 15618: the maker of a public order sees the onchain takes on their way
        # (counts only, never who)
        if data.get("is_maker") and order.status == Order.Status.PUB:
            try:
                data["pending_onchain_takes"] = escrow_flow.pending_onchain_takes(order)
            except Exception as e:
                logger.warning(f"Order {order.id}: pending onchain takes not read: {e}")

        # rl31-beta21, hybrid B: a seller taking an onchain BUY order with Lightning pays the
        # buyer's swap to onchain. The take screen shows the estimate; the traders the amount.
        self._add_lightning_take_swap(order, data)
        if order.swap_surcharge_sats and data.get("is_participant"):
            data["swap_surcharge_sats"] = int(order.swap_surcharge_sats)
            data["swap_surcharge_refund_sats"] = int(order.swap_surcharge_refund_sats or 0)

        # Roblosats rl31-beta14: one final summary for every way an order ends (both escrows,
        # both roles). An onchain release still waiting for signatures is not final yet.
        if data.get("is_participant") and order.status in order_summary.FINISHED:
            show = True
            if order.status == Order.Status.PAY:
                if escrow_flow.is_onchain(order):
                    esc = escrow_flow.escrow_of(order)
                    show = bool(esc and esc.release_txid)
                else:
                    show = not data.get("is_buyer")
            elif escrow_flow.is_onchain(order):
                # 0.9.9-1: a cancel or a dispute decision whose onchain release is not broadcast
                # yet is not final (#26: "Bond: inside the escrow" next to the signing step)
                esc = escrow_flow.escrow_of(order)
                if esc is not None and esc.status == esc.Status.RELEASING and not esc.release_txid:
                    show = False
            if show:
                try:
                    data["final_summary"] = order_summary.final_summary(order, request.user)
                except Exception as e:
                    logger.error(f"final summary of order {order.id}: {e}")

        return Response(data, status.HTTP_200_OK)

    @extend_schema(**OrderViewSchema.take_update_confirm_dispute_cancel)
    def take_update_confirm_dispute_cancel(self, request, format=None):
        """
        Here takes place all of the updates to the order object.
        That is: take, confim, cancel, dispute, update_invoice or rate.

        Every action runs holding the order's lock (Logics.order_lock), so
        concurrent requests on the same order (e.g. several simultaneous
        'cancel' or 'confirm') are serialized: the second one waits and then
        sees the state left by the first one. Requires PostgreSQL.
        """
        # 0.9.19 (RoboSats 9a4d2929): a missing or malformed order id is a bad request (400
        # 1041 / 1042), parsed before the lock; a well-formed id of no order is a 404 below.
        raw_order_id = request.GET.get(self.lookup_url_kwarg)
        if raw_order_id is None:
            return Response(new_error(1041), status=status.HTTP_400_BAD_REQUEST)
        order_id, error = parse_int_param(raw_order_id, 1042)
        if error is not None:
            return Response(error, status=status.HTTP_400_BAD_REQUEST)
        with order_lock(order_id):
            return self._take_update_confirm_dispute_cancel(request)

    def _take_update_confirm_dispute_cancel(self, request):
        order_id = request.GET.get(self.lookup_url_kwarg)

        serializer = UpdateOrderSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(status=status.HTTP_400_BAD_REQUEST)

        if order_id is None:
            return Response(new_error(1041), status=status.HTTP_400_BAD_REQUEST)

        order_id, error = parse_int_param(order_id, 1042)
        if error is not None:
            return Response(error, status=status.HTTP_400_BAD_REQUEST)

        try:
            order = Order.objects.get(id=order_id)
        except (Order.DoesNotExist, ValueError, TypeError):
            return Response(new_error(1042), status.HTTP_404_NOT_FOUND)

        # 0.9.17 signed actions (GHSA-22q8-9ghc-jg3h): every order action (take, cancel,
        # confirm, dispute, statements, invoices/addresses, all escrow_* and bond_* onchain
        # actions, pause, rating...) carries a PGP signature by the robot's key over
        # '{action}:{order_id}:{shortAlias}', checked here before anything changes. The bearer
        # token, which every coordinator of the federation sees, is only a read credential.
        signature = serializer.data.get("signature")
        valid, context = validate_action_signature(
            request.user,
            f"{serializer.data.get('action')}:{order.id}:{get_federation_short_alias()}",
            signature,
        )
        if not valid:
            return Response(context, status.HTTP_400_BAD_REQUEST)
        if not signature:
            warn_unsigned_client(request.user, order)

        # action is either 1)'take', 2)'confirm', 2.b)'undo_confirm', 3)'cancel', 4)'dispute' , 5)'update_invoice'
        # 5.b)'update_address' 6)'submit_statement' (in dispute), 7)'rate_user' , 8)'rate_platform'
        action = serializer.data.get("action")
        pgp_invoice = serializer.data.get("invoice")
        routing_budget_ppm = serializer.data.get("routing_budget_ppm", 0)
        pgp_address = serializer.data.get("address")
        mining_fee_rate = serializer.data.get("mining_fee_rate")
        statement = serializer.data.get("statement")
        rating = serializer.data.get("rating")
        cancel_status = serializer.data.get("cancel_status")
        password = serializer.data.get("password")

        # 1) If action is take, it is a taker request!
        if action == "take":
            if escrow_flow.is_onchain(order) and not escrow_flow.robot_allowed(request.user):
                return Response(
                    {"bad_request": "Onchain escrow is only open to some robots on this coordinator for now"},
                    status.HTTP_400_BAD_REQUEST,
                )
            if order.status == Order.Status.PUB:
                if order.password is not None:
                    if password is None or not compare_digest(order.password, password):
                        return Response(
                            new_error(1045), status=status.HTTP_403_FORBIDDEN
                        )

                # For order with amount range, validate the amount before acquiring the lock.
                if order.has_range:
                    raw_amount = serializer.data.get("amount")
                    if raw_amount is None:
                        return Response(new_error(1039), status.HTTP_400_BAD_REQUEST)
                    amount = float(raw_amount)
                    valid, context = Logics.validate_amount_within_range(order, amount)
                    if not valid:
                        return Response(context, status=status.HTTP_400_BAD_REQUEST)

                # Serialize concurrent take/make attempts from the same robot by locking
                # its row for the duration of the check-then-create. This closes the TOCTOU
                # window between validate_already_maker_or_taker (SELECT) and
                # TakeOrder.objects.create() that would otherwise allow parallel requests to
                # each observe "no active order" and both succeed in taking an order.
                with transaction.atomic():
                    Robot.objects.select_for_update().get(pk=request.user.robot.pk)

                    valid, context, _ = Logics.validate_already_maker_or_taker(
                        request.user
                    )
                    if not valid:
                        return Response(context, status=status.HTTP_409_CONFLICT)

                    take_lightning = bool(serializer.data.get("take_lightning")) and escrow_flow.is_onchain(order)
                    if take_lightning and not escrow_flow.lightning_taker_enabled():
                        return Response(
                            {"bad_request": "Taking onchain orders with Lightning is off on this coordinator"},
                            status.HTTP_400_BAD_REQUEST,
                        )
                    # Mixta C/D (26 nov 2026): a Lightning order taken with an onchain bond
                    take_onchain = bool(serializer.data.get("take_onchain")) and not escrow_flow.is_onchain(order)
                    if take_onchain and not (
                        escrow_flow.onchain_take_enabled() and escrow_flow.robot_allowed(request.user)
                    ):
                        return Response(
                            {"bad_request": "Taking Lightning orders with an onchain bond is off on this coordinator"},
                            status.HTTP_400_BAD_REQUEST,
                        )
                    # mixta D: a seller's onchain take of a Lightning BUY needs time left on the
                    # maker's Lightning bond for the onchain flow (TG 15602)
                    if take_onchain and order.type == Order.Types.BUY:
                        ok, _left, _needed = escrow_flow.mixta_d_window(order)
                        if not ok:
                            return Response(
                                {"bad_request": "This order cannot be taken with an onchain bond any more (the maker's Lightning bond would expire before the onchain trade ends): take it with Lightning"},
                                status.HTTP_400_BAD_REQUEST,
                            )
                    if order.has_range:
                        valid, context = Logics.take(order, request.user, amount, lightning=take_lightning, onchain=take_onchain)
                    else:
                        valid, context = Logics.take(order, request.user, lightning=take_lightning, onchain=take_onchain)
                    if not valid:
                        return Response(context, status=status.HTTP_403_FORBIDDEN)

                return self.get(request)

            else:
                return Response(new_error(1046), status.HTTP_400_BAD_REQUEST)

        # 2) If action is cancel
        elif action == "cancel":
            valid, context = Logics.cancel_order(order, request.user, cancel_status)
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

            order.refresh_from_db()
            if order.status in [Order.Status.UCA, Order.Status.CCA]:
                return Response(
                    {
                        "id": order.id,
                        "status": order.status,
                        "type": order.type,
                        "expires_at": order.expires_at,
                        "bad_request": "This order has been cancelled",
                    },
                    status.HTTP_200_OK,
                )

        # Any other action is only allowed if the user is a participant. An onchain taker is
        # not order.taker until its bond confirms: its pending take (TakeOrder) lets it send
        # its bond_* actions (16 nov 2026: the taker got "not a participant" at its bond).
        elif not (
            order.maker == request.user
            or order.taker == request.user
            or (
                action.startswith("bond_")
                and TakeOrder.objects.filter(
                    taker=request.user, order=order, expires_at__gt=timezone.now()
                ).exists()
            )
            # 0.9.8: a take that is over keeps the actions to take its bond back
            or (
                action.startswith("bond_")
                and action != "bond_key"
                and escrow_flow.lost_take_bond(order, request.user) is not None
            )
        ):
            return Response(new_error(1047), status.HTTP_403_FORBIDDEN)

        # 3) If action is 'update invoice'
        elif action == "update_invoice":
            valid_signature, invoice = verify_signed_message(
                request.user.robot.public_key, pgp_invoice
            )

            if not valid_signature:
                return Response(new_error(1048), status.HTTP_400_BAD_REQUEST)

            valid, context = Logics.update_invoice(
                order, request.user, invoice, routing_budget_ppm
            )
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        # 3.b) If action is 'update address'
        elif action == "update_address":
            valid_signature, address = verify_signed_message(
                request.user.robot.public_key, pgp_address
            )

            if not valid_signature:
                return Response(new_error(1048), status.HTTP_400_BAD_REQUEST)

            valid, context = Logics.update_address(
                order, request.user, address, mining_fee_rate
            )
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        # 5.c) Onchain escrow actions (Roblosats)
        elif action.startswith("escrow_") or action.startswith("bond_"):
            if not escrow_flow.is_onchain(order) and not (
                action.startswith("bond_")
                and (
                    escrow_flow.has_any_proxy(order)
                    # mixta C/D: the onchain bond of a pending (or lost) take of a Lightning order
                    or TakeOrder.objects.filter(taker=request.user, order=order, onchain=True).exists()
                    or escrow_flow.lost_take_bond(order, request.user) is not None
                )
            ):
                return Response({"bad_request": "This order has no onchain escrow"}, status.HTTP_400_BAD_REQUEST)
            escrow_data = dict(serializer.data.get("escrow") or {})
            if action == "escrow_address":
                valid_signature, address = verify_signed_message(
                    request.user.robot.public_key, pgp_address
                )
                if not valid_signature:
                    return Response(new_error(1048), status.HTTP_400_BAD_REQUEST)
                escrow_data["address"] = address
            try:
                escrow_flow.action(order, request.user, action, escrow_data)
            except (escrow_flow.EscrowError, KeyError, ValueError) as e:
                return Response({"bad_request": f"{e}"}, status.HTTP_400_BAD_REQUEST)

        # 5) If action is confirm
        elif action == "confirm":
            valid, context = Logics.confirm_fiat(order, request.user)
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        # 5.b) If action is confirm
        elif action == "undo_confirm":
            valid, context = Logics.undo_confirm_fiat_sent(order, request.user)
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        # 6) If action is dispute
        elif action == "dispute":
            valid, context = Logics.open_dispute(order, request.user)
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        elif action == "submit_statement":
            if signature:
                valid_statement, statement = verify_signed_message(
                    request.user.robot.public_key, statement
                )
                if not valid_statement:
                    return Response(new_error(1048), status.HTTP_400_BAD_REQUEST)
            valid, context = Logics.dispute_statement(order, request.user, statement)
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)
            # 26 nov 2026: the decrypted chat goes with it, kept apart from the statement
            chat_log = serializer.data.get("chat_log")
            if chat_log:
                order.refresh_from_db()
                valid, context = Logics.attach_dispute_chat(order, request.user, chat_log)
                if not valid:
                    return Response(context, status.HTTP_400_BAD_REQUEST)

        # 26 nov 2026 (Kilombino TG 15581/15584): the chat attached after the statement, once
        elif action == "attach_chat":
            valid, context = Logics.attach_dispute_chat(order, request.user, serializer.data.get("chat_log") or "")
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        # 7) If action is rate_user
        elif action == "rate_user" and rating:
            """No user rating"""
            pass

        # 8) If action is rate_platform
        elif action == "rate_platform" and rating:
            valid, context = Logics.rate_platform(request.user, rating)
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        # 9) If action is pause
        elif action == "pause":
            valid, context = Logics.pause_unpause_public_order(order, request.user)
            if not valid:
                return Response(context, status.HTTP_400_BAD_REQUEST)

        # If nothing of the above... something else is going on. Probably not allowed!
        else:
            return Response(new_error(1049), status.HTTP_501_NOT_IMPLEMENTED)

        return self.get(request)


class PastOrdersView(APIView):
    """Roblosats rl31-beta14: the robot's finished orders (successful, cancelled, expired,
    disputes, and orders it took and left losing its bond), each with its final summary."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, format=None):
        return Response(
            {"orders": order_summary.past_orders(request.user)}, status.HTTP_200_OK
        )


class RobotView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    @extend_schema(**RobotViewSchema.get)
    def get(self, request, format=None):
        """
        Respond with Nickname, pubKey, privKey.
        """
        user = request.user
        # 0.9.4: the app says its language, so the step notices (Nostr, Telegram, webhook)
        # come in it. Kept in telegram_lang_code, the robot's notice language.
        lang = str(request.GET.get("lang", ""))[:5].lower()
        if (
            len(lang) >= 2
            and lang[:2].isalpha()
            and lang[:2] != (user.robot.telegram_lang_code or "")[:2].lower()
        ):
            user.robot.telegram_lang_code = lang[:2]
            user.robot.save(update_fields=["telegram_lang_code"])
        context = {}
        context["nickname"] = user.username
        context["hash_id"] = user.robot.hash_id
        context["public_key"] = user.robot.public_key
        context["encrypted_private_key"] = user.robot.encrypted_private_key
        # What can be withdrawn now; while nothing can, the rewards still on their
        # way, so the robot sees them and withdrawing says from when.
        context["earned_rewards"] = withdrawable_rewards(user.robot) or rewards_wait(
            user.robot
        )[0]
        context["wants_stealth"] = user.robot.wants_stealth
        context["nostr_pubkey"] = user.robot.nostr_pubkey

        context["webhook_url"] = user.robot.webhook_url
        context["webhook_enabled"] = user.robot.webhook_enabled
        context["webhook_api_key"] = user.robot.webhook_api_key

        context["last_login"] = user.last_login
        if escrow_flow.service.enabled() and escrow_flow.robot_allowed(user):
            context["onchain_escrow"] = {
                "min_sats": config("ESCROW_MIN_SATS", cast=int, default=config("MIN_ORDER_SIZE", cast=int, default=20000)),
                "max_sats": config("ESCROW_MAX_SATS", cast=int, default=0) or config("MAX_ORDER_SIZE", cast=int, default=250000),
                "min_bond_sats": escrow_flow.min_bond_sats(),
                "min_fee_sats": escrow_flow.min_coordinator_fee(),
                "take_ln_orders": escrow_flow.onchain_take_enabled(),  # mixta C/D (26 nov 2026)
            }

        # Adds/generate telegram token and whether it is enabled
        context = {**context, **Notifications.get_context(user)}

        # return active order or last made order if any
        has_no_active_order, _, order = Logics.validate_already_maker_or_taker(
            request.user
        )
        if not has_no_active_order:
            context["active_order_id"] = order.id
        else:
            last_order = Order.objects.filter(
                Q(maker=request.user) | Q(taker=request.user)
            ).last()
            if last_order:
                context["last_order_id"] = last_order.id

        # Robot was found, only if created +5 mins ago
        if user.date_joined < (timezone.now() - timedelta(minutes=5)):
            context["found"] = True

        return Response(context, status=status.HTTP_200_OK)

    @extend_schema(**RobotViewSchema.put)
    def put(self, request, format=None):
        """
        Update robot's webhook settings.
        """
        # 0.9.17 signed actions: checked first; the robot row is read after it (the check can
        # mark the robot as signing, and serializer.save() writes the whole row).
        valid, context = validate_signed_action_timestamp(
            request.user, "robot", request.data.get("signature")
        )
        if not valid:
            return Response(context, status.HTTP_400_BAD_REQUEST)

        robot = Robot.objects.get(user=request.user)
        old_webhook_url = robot.webhook_url
        old_webhook_enabled = robot.webhook_enabled
        serializer = UpdateRobotSerializer(robot, data=request.data, partial=True)

        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        serializer.validated_data.pop("signature", None)
        serializer.save()

        new_webhook_url = request.data.get("webhook_url")
        new_webhook_enabled = serializer.validated_data.get(
            "webhook_enabled", old_webhook_enabled
        )

        url_changed = new_webhook_url and new_webhook_url != old_webhook_url
        just_enabled = new_webhook_enabled and not old_webhook_enabled

        if url_changed or just_enabled:
            from api.notifications import Notifications

            Notifications().send_webhook_test(robot)

        return Response(serializer.data, status=status.HTTP_200_OK)


class BookView(ListAPIView):
    serializer_class = OrderPublicSerializer
    queryset = Order.objects.filter(status=Order.Status.PUB)

    @extend_schema(**BookViewSchema.get)
    def get(self, request, format=None):
        currency, error = parse_int_param(
            request.GET.get("currency", 0), 1057, {"param": "currency"}
        )
        if error is not None:
            return Response(error, status.HTTP_400_BAD_REQUEST)
        type, error = parse_int_param(
            request.GET.get("type", 2), 1057, {"param": "type"}
        )
        if error is not None:
            return Response(error, status.HTTP_400_BAD_REQUEST)

        # Roblosats: while onchain escrow is open to some robots only, those robots ask for
        # the onchain orders apart (authenticated, never cached); nobody else gets them.
        if request.GET.get("onchain") in ("1", "true"):
            if not (
                escrow_flow.restricted()
                and request.user.is_authenticated
                and escrow_flow.robot_allowed(request.user)
            ):
                return Response(
                    {"not_found": "No orders found, be the first to make one"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            queryset = Order.objects.filter(
                status=Order.Status.PUB,
                password=None,
                escrow_type=Order.EscrowTypes.ONCHAIN,
            )
            book_data = [self._public(order) for order in queryset]
            if not book_data:
                return Response(
                    {"not_found": "No orders found, be the first to make one"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            return Response(book_data, status=status.HTTP_200_OK)

        cache_key = f"book:{currency}:{type}"
        book_data = cache.get(cache_key)
        if book_data is None:
            # Always exclude password-protected orders from the public book.
            queryset = Order.objects.filter(status=Order.Status.PUB, password=None)
            # Onchain escrow orders stay out of the public book while it is open to some robots only.
            if escrow_flow.restricted():
                queryset = queryset.exclude(escrow_type=Order.EscrowTypes.ONCHAIN)

            # Currency 0 and type 2 are special cases treated as "ANY". (These are not really possible choices)
            if type != 2:
                queryset = queryset.filter(type=type)
            if currency != 0:
                queryset = queryset.filter(currency=currency)

            if len(queryset) == 0:
                return Response(
                    {"not_found": "No orders found, be the first to make one"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            book_data = [self._public(order) for order in queryset]

            cache.set(cache_key, book_data, timeout=BOOK_CACHE_TTL)

        return Response(book_data, status=status.HTTP_200_OK)


    @staticmethod
    def _public(order):
        data = ListOrderSerializer(order).data
        data["maker_nick"] = str(order.maker)
        data["maker_hash_id"] = str(order.maker.robot.hash_id)

        data["satoshis_now"] = Logics.satoshis_now(order)
        # Compute current premium for those orders that are explicitly priced.
        price, premium = Logics.price_and_premium_now(order)
        # fixed-price order without a market price: premium unknown, "0" for old clients
        data["price"], data["premium"] = price, str(premium if premium is not None else 0)
        data["maker_status"] = Logics.user_activity_status(order.maker.last_login)
        if order.sats_denominated:
            # rl31-beta19: like the Nostr event, a "丰 sat" order shows in the book with its
            # amounts in the currency paid in exchange (what any client reads in amount) and its
            # size in sats in sats_amount / sats_min_amount / sats_max_amount.
            for field in ("amount", "min_amount", "max_amount"):
                sats = getattr(order, field)
                data[f"sats_{field}"] = None if sats is None else int(sats)
                total = None if sats is None else Logics.exchange_total(order, sats)
                data[field] = None if sats is None else ("0" if total is None else f"{total:.8f}".rstrip("0").rstrip("."))
        for key in (
            "status",
            "taker",
        ):  # Non participants should not see the status or who is the taker
            del data[key]
        return data


class NotificationsView(ListAPIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = ListNotificationSerializer

    @extend_schema(**NotificationSchema.get)
    def get(self, request, format=None):
        robot = request.user.robot
        queryset = Notification.objects.filter(robot=robot).order_by("-created_at")
        created_at = request.GET.get("created_at")

        if created_at:
            created_at = parse_datetime(created_at)
            if not created_at:
                return HttpResponseBadRequest("Invalid date format")
            queryset = queryset.filter(created_at__gte=created_at)

        notification_data = []
        for notification in queryset:
            data = self.serializer_class(notification).data
            data["order_id"] = notification.order.id
            notification_data.append(data)

        return Response(notification_data, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Federation view
# ---------------------------------------------------------------------------

# Key attributes included in the normalized document that drives the vote.
# Cosmetic fields (description, motto, color, policies, contact, badges) are
# deliberately excluded so that a coordinator updating its copy does not create
# a new "version" that splits the vote on irrelevant changes.
_FEDERATION_KEY_ATTRS = (
    "shortAlias",
    "nostrHexPubkey",
    "established",
    "federated",
    "mainnetNodesPubkeys",
    "testnetNodesPubkeys",
)
_FEDERATION_NET_ATTRS = ("onion", "clearnet", "i2p")

# api/federation.json is committed to the repo and kept in sync with
# frontend/static/federation.json by webpack's afterEmit CopyFilesPlugin.
# Operators can override it via FEDERATION_JSON_PATH without a release.
_BUNDLED_FEDERATION_PATH = os.path.join(os.path.dirname(__file__), "federation.json")


logger = logging.getLogger(__name__)


def _normalize_federation(doc: dict) -> dict:
    """Return a copy of *doc* containing only the key attributes used for hashing.

    Net attrs (onion, clearnet, i2p) are coerced to empty string when absent
    *or* explicitly null — some federation.json entries use JSON null for
    missing addresses and both the backend and frontend must agree on this
    normalization so their canonical hashes match.
    """
    out = {}
    for alias, entry in doc.items():
        normalized = {k: entry.get(k) for k in _FEDERATION_KEY_ATTRS}
        for net in ("mainnet", "testnet"):
            normalized[net] = {
                # Use `or ""` so that null values are coerced to "" just as
                # the frontend does with `netObj[k] ?? ''`.
                k: (entry.get(net) or {}).get(k) or ""
                for k in _FEDERATION_NET_ATTRS
            }
        out[alias] = normalized
    return out


def _canonical_hash(obj: dict) -> str:
    """SHA-256 of the canonical (sorted-keys, no-whitespace) JSON representation."""
    canonical = json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load_federation_doc() -> dict:
    """
    Load the federation JSON from FEDERATION_JSON_PATH (env var) if set and
    valid, otherwise fall back to the bundled copy.  Returns the raw document
    (full entries, not normalized) so the response includes all fields.
    """
    cached = cache.get("federation_doc")
    if cached is not None:
        return cached

    path = config("FEDERATION_JSON_PATH", default="", cast=str).strip()
    if not path:
        path = _BUNDLED_FEDERATION_PATH

    doc = None
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                candidate = json.load(fh)
            # Schema validation — aligned with the frontend isValidDoc() rules so
            # that a document passing backend validation cannot be rejected by
            # every client (which would cause a perpetual fetch-and-discard loop).
            _ALIAS_RE = re.compile(r"^[a-z0-9]{1,20}$")
            if isinstance(candidate, dict) and candidate:
                for alias, entry in candidate.items():
                    if not _ALIAS_RE.match(alias):
                        raise ValueError(
                            f"Alias '{alias}' does not match /^[a-z0-9]{{1,20}}$/"
                        )
                    if not isinstance(entry, dict):
                        raise ValueError(f"Entry '{alias}' is not a dict")
                    if entry.get("shortAlias") != alias:
                        raise ValueError(
                            f"Entry '{alias}' shortAlias mismatch: "
                            f"'{entry.get('shortAlias')}'"
                        )
                    onion = (entry.get("mainnet") or {}).get("onion") or ""
                    if ".onion" not in onion:
                        raise ValueError(
                            f"Entry '{alias}' missing valid mainnet onion address"
                        )
                doc = candidate
        except Exception as exc:
            logger.warning(
                "[FederationView] Failed to load %s: %s. Falling back to bundled copy.",
                path,
                exc,
            )

    if doc is None:
        with open(_BUNDLED_FEDERATION_PATH, "r", encoding="utf-8") as fh:
            doc = json.load(fh)

    # Cache for 5 minutes
    cache.set("federation_doc", doc, 300)
    return doc


class FederationView(viewsets.ViewSet):
    @extend_schema(**FederationViewSchema.get)
    def get(self, request):
        doc = _load_federation_doc()
        return Response(doc, status=status.HTTP_200_OK)


class InfoView(viewsets.ViewSet):
    serializer_class = InfoSerializer

    @extend_schema(**InfoViewSchema.get)
    def get(self, request):
        context = cache.get("info")
        if context is not None:
            return Response(context, status.HTTP_200_OK)

        context = {}

        context["num_public_buy_orders"] = len(
            Order.objects.filter(type=Order.Types.BUY, status=Order.Status.PUB)
        )
        context["num_public_sell_orders"] = len(
            Order.objects.filter(type=Order.Types.SELL, status=Order.Status.PUB)
        )
        context["book_liquidity"] = Order.objects.filter(
            status=Order.Status.PUB
        ).aggregate(Sum("last_satoshis"))["last_satoshis__sum"]
        context["book_liquidity"] = (
            0 if context["book_liquidity"] is None else context["book_liquidity"]
        )

        # Number of active users (logged in in last 30 minutes)
        today = datetime.today()
        context["active_robots_today"] = len(
            User.objects.filter(last_login__day=today.day)
        )

        # Compute average premium and volume of today
        last_day = timezone.now() - timedelta(days=1)
        queryset = MarketTick.objects.filter(timestamp__gt=last_day)
        if not len(queryset) == 0:
            avg_premium, total_volume = compute_avg_premium(queryset)
        # If no contracts, fallback to lifetime avg premium
        else:
            queryset = MarketTick.objects.all()
            avg_premium, _ = compute_avg_premium(queryset)
            total_volume = 0

        queryset = MarketTick.objects.all()
        if not len(queryset) == 0:
            volume_contracted = []
            for tick in queryset:
                volume_contracted.append(tick.volume if tick.volume else 0)
            lifetime_volume = sum(volume_contracted)
        else:
            lifetime_volume = 0

        context["last_day_nonkyc_btc_premium"] = round(avg_premium, 2)
        context["last_day_volume"] = round(total_volume, 8)
        context["lifetime_volume"] = round(lifetime_volume, 8)
        context["lnd_version"] = get_lnd_version()
        context["cln_version"] = get_cln_version()
        context["robosats_running_commit_hash"] = get_robosats_commit()
        context["version"] = settings.VERSION
        context["alternative_site"] = config("ALTERNATIVE_SITE")
        context["alternative_name"] = config("ALTERNATIVE_NAME")
        context["node_alias"] = config("NODE_ALIAS")
        context["node_id"] = config("NODE_ID")
        context["network"] = config("NETWORK", cast=str, default="mainnet")
        context["devfund"] = round(
            float(config("DEVFUND", cast=float, default=0.2)) * 100, 2
        )
        context["maker_fee"] = float(config("FEE")) * float(config("MAKER_FEE_SPLIT"))
        context["taker_fee"] = float(config("FEE")) * (
            1 - float(config("MAKER_FEE_SPLIT"))
        )
        context["bond_size"] = settings.DEFAULT_BOND_SIZE
        context["market_price_apis"] = config(
            "MARKET_PRICE_APIS", cast=str, default="none"
        )
        context["notice_severity"] = config("NOTICE_SEVERITY", cast=str, default="none")
        context["notice_message"] = config("NOTICE_MESSAGE", cast=str, default="")
        context["min_order_size"] = config("MIN_ORDER_SIZE", cast=int, default=20000)
        context["max_order_size"] = config("MAX_ORDER_SIZE", cast=int, default=250000)
        context["swap_enabled"] = not config("DISABLE_ONCHAIN", cast=bool, default=True)
        context["max_swap"] = config("MAX_SWAP_AMOUNT", cast=int, default=0)
        context["blossom_enabled"] = config("BLOSSOM_ENABLED", cast=bool, default=False)
        # rl31-beta17: this coordinator understands fixed_price (others would silently make a
        # market order out of it, so clients only offer it where this is true)
        context["fixed_price"] = True
        # rl31-beta19: "丰 sat" orders (amount in sats, sats_denominated); clients offer the
        # option only where this is true
        context["sats_orders"] = True

        try:
            context["current_swap_fee_rate"] = Logics.compute_swap_fee_rate(
                BalanceLog.objects.latest("time")
            )
        except BalanceLog.DoesNotExist:
            context["current_swap_fee_rate"] = 0
        # Announced to everybody only when it is open to everybody; the allowed robots
        # learn it from /api/robot/ while ESCROW_ALLOWED_ROBOTS is set.
        context["onchain_escrow"] = escrow_flow.service.enabled() and not escrow_flow.restricted()
        if context["onchain_escrow"]:
            # rl31-beta13: the onchain coordinator fee is at least this many sats (one output)
            context["onchain_min_fee_sats"] = escrow_flow.min_coordinator_fee()
            # 26 nov 2026, mixta C/D: Lightning orders can be taken with an onchain bond
            context["onchain_take"] = escrow_flow.onchain_take_enabled()

        # federation_hash lets clients vote on the federation list using the hash
        # from each coordinator's /api/info/ response — no separate /api/federation/
        # request needed in the common case where the list hasn't changed.
        context["federation_hash"] = _canonical_hash(
            _normalize_federation(_load_federation_doc())
        )

        cache.set("info", context, timeout=INFO_CACHE_TTL)

        return Response(context, status.HTTP_200_OK)


class RewardView(CreateAPIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    serializer_class = ClaimRewardSerializer

    @extend_schema(**RewardViewSchema.post)
    def post(self, request):
        serializer = self.serializer_class(data=request.data)

        if not serializer.is_valid():
            return Response(status=status.HTTP_400_BAD_REQUEST)

        pgp_invoice = serializer.data.get("invoice")
        routing_budget_ppm = serializer.data.get("routing_budget_ppm", None)

        valid_signature, invoice = verify_signed_message(
            request.user.robot.public_key, pgp_invoice
        )

        if not valid_signature:
            return Response(new_error(1048), status.HTTP_400_BAD_REQUEST)

        valid, context = Logics.withdraw_rewards(
            request.user, invoice, routing_budget_ppm
        )

        if not valid:
            context["successful_withdrawal"] = False
            return Response(context, status.HTTP_400_BAD_REQUEST)

        return Response({"successful_withdrawal": True}, status.HTTP_200_OK)


class PriceView(ListAPIView):
    serializer_class = PriceSerializer

    @extend_schema(**PriceViewSchema.get)
    def get(self, request):
        payload = cache.get("price")
        if payload is not None:
            return Response(payload, status.HTTP_200_OK)

        payload = {}
        queryset = Currency.objects.all().order_by("currency")

        for currency in queryset:
            code = Currency.currency_dict[str(currency.currency)]
            try:
                last_tick = MarketTick.objects.filter(currency=currency).latest(
                    "timestamp"
                )
                payload[code] = {
                    "price": last_tick.price,
                    "volume": last_tick.volume,
                    "premium": last_tick.premium,
                    "timestamp": last_tick.timestamp,
                }
            except Exception:
                payload[code] = None

        cache.set("price", payload, timeout=PRICE_CACHE_TTL)

        return Response(payload, status.HTTP_200_OK)


class TickView(ListAPIView):
    queryset = MarketTick.objects.all()
    serializer_class = TickSerializer

    @extend_schema(**TickViewSchema.get)
    def get(self, request):
        start_date_str = request.query_params.get("start")
        end_date_str = request.query_params.get("end")

        # Perform the query with date range filtering
        try:
            if start_date_str:
                naive_start_date = datetime.strptime(start_date_str, "%d-%m-%Y")
                aware_start_date = timezone.make_aware(
                    naive_start_date, timezone=timezone.get_current_timezone()
                )
                self.queryset = self.queryset.filter(timestamp__gte=aware_start_date)
            if end_date_str:
                naive_end_date = datetime.strptime(end_date_str, "%d-%m-%Y")
                aware_end_date = timezone.make_aware(
                    naive_end_date, timezone=timezone.get_current_timezone()
                )
                self.queryset = self.queryset.filter(timestamp__lte=aware_end_date)
        except ValueError:
            return Response(new_error(1050), status=status.HTTP_400_BAD_REQUEST)

        # Check if the number of ticks exceeds the limit
        if self.queryset.count() > 5000:
            return Response(new_error(1051), status=status.HTTP_400_BAD_REQUEST)

        data = self.serializer_class(self.queryset, many=True, read_only=True).data
        return Response(data, status=status.HTTP_200_OK)


class LimitView(ListAPIView):
    @extend_schema(**LimitViewSchema.get)
    def get(self, request):
        # Trade limits as BTC
        min_trade = config("MIN_ORDER_SIZE", cast=int, default=20_000) / 100_000_000
        max_trade = config("MAX_ORDER_SIZE", cast=int, default=500_000) / 100_000_000

        payload = {}
        queryset = Currency.objects.all().order_by("currency")

        for currency in queryset:
            code = Currency.currency_dict[str(currency.currency)]
            # 0 while the currency has no market price (fixed-price orders still work)
            exchange_rate = float(currency.exchange_rate or 0)
            payload[currency.currency] = {
                "code": code,
                "price": exchange_rate,
                "min_amount": min_trade * exchange_rate,
                "max_amount": max_trade * exchange_rate,
            }

        return Response(payload, status.HTTP_200_OK)


class HistoricalView(ListAPIView):
    @extend_schema(**HistoricalViewSchema.get)
    def get(self, request):
        payload = {}
        queryset = AccountingDay.objects.all().order_by("day")

        for accounting_day in queryset:
            payload[str(accounting_day.day)] = {
                "volume": accounting_day.contracted,
                "num_contracts": accounting_day.num_contracts,
            }

        return Response(payload, status.HTTP_200_OK)


class StealthView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    serializer_class = StealthSerializer

    @extend_schema(**StealthViewSchema.post)
    def post(self, request):
        serializer = self.serializer_class(data=request.data)

        if not serializer.is_valid():
            return Response(status=status.HTTP_400_BAD_REQUEST)

        stealth = serializer.data.get("wantsStealth")

        valid, context = validate_signed_action_timestamp(
            request.user, "stealth", serializer.validated_data.get("signature")
        )
        if not valid:
            return Response(context, status.HTTP_400_BAD_REQUEST)

        request.user.robot.wants_stealth = stealth
        request.user.robot.save(update_fields=["wants_stealth"])

        return Response({"wantsStealth": stealth})


class ReviewView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    serializer_class = ReviewSerializer

    @extend_schema(**ReviewViewSchema.post)
    def post(self, request):
        serializer = self.serializer_class(data=request.data)

        if not serializer.is_valid():
            return Response(status=status.HTTP_400_BAD_REQUEST)

        pubkey = serializer.data.get("pubkey")

        valid, context = validate_action_signature(
            request.user, f"review:{pubkey}", serializer.validated_data.get("signature")
        )
        if not valid:
            return Response(context, status.HTTP_400_BAD_REQUEST)

        last_order = Order.objects.filter(
            Q(maker=request.user) | Q(taker=request.user)
        ).last()

        if not last_order or last_order.status not in [
            Order.Status.SUC,
            Order.Status.MLD,
            Order.Status.TLD,
        ]:
            return Response(new_error(1052), status.HTTP_400_BAD_REQUEST)
        if not request.user.robot.nostr_pubkey:
            request.user.robot.nostr_pubkey = pubkey
            request.user.robot.save(update_fields=["nostr_pubkey"])

        if request.user.robot.nostr_pubkey != pubkey:
            return Response(new_error(1052), status.HTTP_400_BAD_REQUEST)

        token = Nostr.sign_message(f"{pubkey}{last_order.id}")

        return Response({"pubkey": pubkey, "token": token}, status.HTTP_200_OK)
