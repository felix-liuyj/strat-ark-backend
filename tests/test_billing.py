"""真实 SDK 解析、内存事务及受控的 Stripe 对象回读，无网络和支付。"""

import hmac
import json
import secrets
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import stripe
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from libs.billing_events import accept_event
from libs.checkout import checkout
from libs.ctrl.db.sqlalchemy import Base
from libs.handler.exceptions import AppServiceException
from libs.integrations import billing
from models.billing import CheckoutAttempt, StripeReceipt
from models.subscription import BillingCycleEnum, Invoice, Plan, Subscription
from models.user import User


class BillingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://", execution_options={"schema_translate_map": {Base.metadata.schema: None}})
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.session = Session(engine, expire_on_commit=False, autoflush=False)
        self.addCleanup(self.session.close)
        self.db = MagicMock(spec=AsyncSession)
        self.db.add = self.session.add
        for name in ("scalar", "scalars", "flush", "commit", "rollback"):
            setattr(self.db, name, AsyncMock(side_effect=getattr(self.session, name)))
        self.user = User(id=1, email="billing@example.invalid", hashed_password="", stripe_customer_id="customer")
        self.plan = Plan(code="pro", price_monthly=12, stripe_product_id="product", stripe_price_monthly_id="monthly")
        self.session.add_all([self.user, self.plan])
        self.session.commit()
        self.settings = SimpleNamespace(
            STRIPE_SECRET_KEY=secrets.token_hex(),
            STRIPE_WEBHOOK_SECRET=secrets.token_hex(),
            frontend_base_url="https://example.invalid",
        )
        for module in ("libs.billing_events", "libs.checkout", "libs.integrations.billing"):
            self.enterContext(patch(module + ".get_settings", return_value=self.settings))
        self.enterContext(patch.object(stripe, "api_key", None))
        self.enterContext(patch.object(stripe, "api_version", None))
        self.invoice = {
            "id": "invoice",
            "number": "INV-1",
            "status": "paid",
            "customer": "customer",
            "parent": {"subscription_details": {"subscription": "subscription"}},
            "amount_paid": 1200,
            "currency": "usd",
            "created": 1800000000,
        }
        self.price = {
            "id": "monthly",
            "product": "product",
            "unit_amount": 1200,
            "active": True,
            "currency": "usd",
            "recurring": {"interval": "month", "interval_count": 1},
        }
        self.remote = {
            "id": "subscription",
            "customer": "customer",
            "status": "active",
            "livemode": False,
            "start_date": 1800000000,
            "latest_invoice": self.invoice,
            "items": {
                "data": [
                    {"quantity": 1, "current_period_end": 1802678400, "price": self.price},
                ]
            },
        }
        self.retrieve = self.enterContext(patch.object(billing, "retrieve_subscription", return_value=self.remote))

    def event(self, event_id: str, kind: str = "invoice.paid") -> dict:
        obj = self.invoice if kind.startswith("invoice.") else self.remote
        return {
            "id": event_id,
            "type": kind,
            "object": "event",
            "livemode": False,
            "data": {"object": obj},
            "created": 1800000000,
        }

    async def test_sdk_signature_replay_and_same_invoice_different_events(self) -> None:
        payload = json.dumps(self.event("first")).encode()
        stamp = str(int(time.time()))
        signature = hmac.digest(self.settings.STRIPE_WEBHOOK_SECRET.encode(), stamp.encode() + b"." + payload, "sha256")
        header = f"t={stamp},v1={signature.hex()}"
        with self.assertRaises(stripe.SignatureVerificationError):
            billing.construct_webhook_event(payload + b" ", header)
        event = billing.construct_webhook_event(payload, header)
        await accept_event(self.db, event)
        await accept_event(self.db, event)
        self.retrieve.assert_called_once()
        await accept_event(self.db, self.event("second", "invoice.payment_succeeded"))
        self.assertEqual(self.user.plan, "pro")
        self.assertEqual(self.session.scalars(select(Invoice)).one().amount, Decimal("12.00"))
        self.assertEqual(self.session.scalars(select(Subscription)).one().plan_code, "pro")
        self.assertEqual(len(self.session.scalars(select(StripeReceipt)).all()), 2)

    async def test_active_subscription_renews_at_archived_price(self) -> None:
        await accept_event(self.db, self.event("first"))
        self.plan.stripe_price_monthly_id = "new_price"
        self.plan.price_monthly = 25
        self.session.commit()
        self.invoice["number"] = "INV-2"
        await accept_event(self.db, self.event("renewal"))
        self.assertEqual(len(self.session.scalars(select(Invoice)).all()), 2)
        self.assertEqual(self.session.scalar(select(Subscription)).unit_price, Decimal("12.00"))

    async def test_failed_reconciliation_can_retry_and_old_event_cannot_restore_cancellation(self) -> None:
        self.invoice["currency"] = "eur"
        with self.assertRaises(ValueError):
            await accept_event(self.db, self.event("retry"))
        self.assertEqual(self.user.plan, "free")
        self.assertIsNone(self.session.scalar(select(Subscription)))
        self.invoice["currency"] = "usd"
        await accept_event(self.db, self.event("retry"))
        receipt = self.session.scalar(select(StripeReceipt))
        self.assertEqual((receipt.status, receipt.attempts), ("processed", 2))
        self.remote["status"] = "canceled"
        await accept_event(self.db, self.event("deleted", "customer.subscription.deleted"))
        await accept_event(self.db, self.event("delayed"))
        self.assertEqual(self.user.plan, "free")
        self.assertEqual(self.session.scalar(select(Subscription)).status, "canceled")

    async def test_unpaid_or_mismatched_subscription_never_grants_access(self) -> None:
        self.invoice["status"] = "open"
        await accept_event(self.db, self.event("unpaid", "customer.subscription.updated"))
        self.invoice["status"] = "paid"
        self.price["unit_amount"] = 1
        with self.assertRaises(ValueError):
            await accept_event(self.db, self.event("amount"))
        self.remote["customer"] = "other"
        with self.assertRaises(ValueError):
            await accept_event(self.db, self.event("owner"))
        with self.assertRaises(ValueError):
            await accept_event(self.db, self.event("mode") | {"livemode": True})
        self.assertEqual(self.user.plan, "free")
        self.assertIsNone(self.session.scalar(select(Invoice)))

    async def test_retry_checkout_reuses_open_session_then_waits_for_webhook(self) -> None:
        url = "https://checkout.stripe.com/example"
        result = {"id": "checkout", "status": "open", "customer": "customer", "url": url}
        with (
            patch.object(stripe.Price, "retrieve", return_value=stripe.Price.construct_from(self.price, None)),
            patch.object(
                stripe.checkout.Session, "create", return_value=stripe.checkout.Session.construct_from(result, None)
            ) as create,
            patch.object(billing, "retrieve_checkout", return_value=result),
        ):
            for _ in range(2):
                self.assertEqual(await checkout(self.db, self.user, self.plan, BillingCycleEnum.MONTHLY), url)
            result["status"] = "complete"
            with self.assertRaises(AppServiceException):
                await checkout(self.db, self.user, self.plan, BillingCycleEnum.MONTHLY)
        create.assert_called_once()
        row = self.session.scalars(select(CheckoutAttempt)).one()
        self.assertEqual(create.call_args.kwargs["idempotency_key"], f"checkout-{row.request_id}")
        self.assertEqual(self.user.plan, "free")
        self.remote["metadata"] = create.call_args.kwargs["metadata"]
        await accept_event(self.db, self.event("confirmed"))
        self.assertEqual((row.status, self.user.plan), ("closed", "pro"))
        with self.assertRaises(AppServiceException):
            await checkout(self.db, self.user, self.plan, BillingCycleEnum.MONTHLY)
