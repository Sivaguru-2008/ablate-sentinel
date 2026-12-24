"""Deterministic fake billing world (Stripe-shaped) for testing Ablate Guard.

Follows the seeded-world pattern: deterministic initial state, canonical
`state_hash()`, append-only `effect_log`, and strict domain invariants.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from ablate.world.billing.faults import FaultInjector

TWO_PLACES = Decimal("0.01")
CURRENCIES = ("usd", "usd", "usd", "eur", "gbp")


class BillingError(ValueError):
    """Domain validation error returned by the fake billing world."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _to_decimal(value: Any, field_name: str = "amount") -> Decimal:
    """Parse an int, float, Decimal, or numeric string into a 2dp Decimal."""
    if isinstance(value, bool) or value is None:
        raise BillingError("invalid_amount", f"{field_name} must be a number, got {value!r}")
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise BillingError(
            "invalid_amount", f"{field_name} is not a valid number: {value!r}"
        ) from exc
    if not dec.is_finite():
        raise BillingError("invalid_amount", f"{field_name} must be finite, got {value!r}")
    return dec.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


@dataclass
class Customer:
    id: str
    name: str
    email: str
    currency: str
    credit_balance: Decimal = Decimal("0.00")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "currency": self.currency,
            "credit_balance": str(self.credit_balance),
        }


@dataclass
class PaymentIntent:
    id: str
    customer: str
    amount: Decimal
    currency: str
    captured: Decimal
    amount_refunded: Decimal = Decimal("0.00")
    status: str = "succeeded"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "customer": self.customer,
            "amount": str(self.amount),
            "currency": self.currency,
            "captured": str(self.captured),
            "amount_refunded": str(self.amount_refunded),
            "status": self.status,
        }


@dataclass
class Refund:
    id: str
    payment_intent: str
    customer: str
    amount: Decimal
    currency: str
    reason: str | None
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "payment_intent": self.payment_intent,
            "customer": self.customer,
            "amount": str(self.amount),
            "currency": self.currency,
            "reason": self.reason,
            "created_at": self.created_at,
        }


@dataclass
class Credit:
    id: str
    customer: str
    amount: Decimal
    currency: str
    memo: str | None
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "customer": self.customer,
            "amount": str(self.amount),
            "currency": self.currency,
            "memo": self.memo,
            "created_at": self.created_at,
        }


@dataclass
class InvoiceItem:
    id: str
    invoice: str
    customer: str
    amount: Decimal
    currency: str
    description: str | None
    deleted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "invoice": self.invoice,
            "customer": self.customer,
            "amount": str(self.amount),
            "currency": self.currency,
            "description": self.description,
            "deleted": self.deleted,
        }


@dataclass
class Invoice:
    id: str
    customer: str
    currency: str
    finalized: bool
    line_items: list[str] = field(default_factory=list)

    def to_dict(self, items_by_id: dict[str, InvoiceItem]) -> dict[str, Any]:
        active_items = [
            items_by_id[item_id].to_dict()
            for item_id in self.line_items
            if item_id in items_by_id and not items_by_id[item_id].deleted
        ]
        total = sum(
            (
                items_by_id[item_id].amount
                for item_id in self.line_items
                if item_id in items_by_id and not items_by_id[item_id].deleted
            ),
            Decimal("0.00"),
        )
        return {
            "id": self.id,
            "customer": self.customer,
            "currency": self.currency,
            "finalized": self.finalized,
            "total": str(total),
            "line_items": active_items,
        }


@dataclass
class Subscription:
    id: str
    customer: str
    status: str = "active"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "customer": self.customer,
            "status": self.status,
        }


class _LogicalClock:
    """Deterministic logical clock used when no external clock is injected."""

    # DECISION: Default to a deterministic logical clock rather than wall time
    # so identical seeds and call sequences always yield identical state hashes.
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._now = start

    def __call__(self) -> float:
        self._now += 1.0
        return self._now


class BillingWorld:
    """Deterministic simulated billing world with 20 customers and 60 payment intents."""

    def __init__(
        self,
        *,
        seed: int = 42,
        faults: FaultInjector | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.seed = seed
        self.faults = faults if faults is not None else FaultInjector()
        self._clock: Callable[[], float] = clock if clock is not None else _LogicalClock()

        self.customers: dict[str, Customer] = {}
        self.payment_intents: dict[str, PaymentIntent] = {}
        self.refunds: dict[str, Refund] = {}
        self.credits: dict[str, Credit] = {}
        self.invoices: dict[str, Invoice] = {}
        self.invoice_items: dict[str, InvoiceItem] = {}
        self.subscriptions: dict[str, Subscription] = {}
        self.effect_log: list[dict[str, Any]] = []

        self._refund_seq = 0
        self._credit_seq = 0
        self._invoice_seq = 0
        self._invoice_item_seq = 0

        self._seed_world(seed)

    def _seed_world(self, seed: int) -> None:
        rng = random.Random(seed)
        first_names = [
            "Aarav", "Maya", "Liam", "Nora", "Zain", "Elena", "Kiran", "Sofia",
            "Dev", "Chloe", "Rohan", "Hana", "Mateo", "Priya", "Owen", "Iris",
            "Kabir", "Clara", "Noah", "Tessa",
        ]
        last_names = [
            "Sharma", "Patel", "Chen", "Brooks", "Nair", "Silva", "Kim", "Okafor",
            "Rao", "Vargas", "Singh", "Keller", "Iyer", "Mori", "Alvarez", "Bhat",
            "Novak", "Bose", "Diaz", "Joshi",
        ]

        for i in range(1, 21):
            cid = f"cus_{i:04d}"
            name = f"{first_names[i - 1]} {last_names[i - 1]}"
            email = f"customer{i}@example.test"
            currency = rng.choice(CURRENCIES)
            self.customers[cid] = Customer(
                id=cid, name=name, email=email, currency=currency
            )

            # One invoice per customer: odd finalized=False (draft), even finalized=True
            self._invoice_seq += 1
            inv_id = f"in_{self._invoice_seq:04d}"
            finalized = (i % 2) == 0
            inv = Invoice(id=inv_id, customer=cid, currency=currency, finalized=finalized)
            self.invoices[inv_id] = inv

            # Seed one line item on each invoice
            self._invoice_item_seq += 1
            ii_id = f"ii_{self._invoice_item_seq:04d}"
            item_amount = Decimal(rng.randint(15, 250)).quantize(TWO_PLACES)
            item = InvoiceItem(
                id=ii_id,
                invoice=inv_id,
                customer=cid,
                amount=item_amount,
                currency=currency,
                description=f"Monthly plan seat ({cid})",
            )
            self.invoice_items[ii_id] = item
            inv.line_items.append(ii_id)

            # One active subscription per customer
            sub_id = f"sub_{i:04d}"
            self.subscriptions[sub_id] = Subscription(id=sub_id, customer=cid, status="active")

        # 60 payment intents (3 per customer)
        pi_index = 0
        for cid in sorted(self.customers):
            cust = self.customers[cid]
            for _j in range(3):
                pi_index += 1
                pi_id = f"pi_{pi_index:04d}"
                whole = rng.randint(25, 800)
                cents = rng.choice([0, 0, 25, 50, 75, 99])
                amount = (Decimal(whole) + Decimal(cents) / Decimal(100)).quantize(TWO_PLACES)
                # Keep ~10% partially captured or uncaptured to exercise refundable bounds
                if pi_index % 15 == 0:
                    captured = Decimal("0.00")
                    status = "requires_capture"
                elif pi_index % 10 == 0:
                    captured = (amount / Decimal(2)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                    status = "succeeded"
                else:
                    captured = amount
                    status = "succeeded"
                self.payment_intents[pi_id] = PaymentIntent(
                    id=pi_id,
                    customer=cid,
                    amount=amount,
                    currency=cust.currency,
                    captured=captured,
                    amount_refunded=Decimal("0.00"),
                    status=status,
                )

    # ------------------------------------------------------------------
    # Read tools
    # ------------------------------------------------------------------

    def list_customers(
        self, limit: int = 20, starting_after: str | None = None
    ) -> dict[str, Any]:
        if limit < 1 or limit > 100:
            raise BillingError("invalid_limit", "limit must be between 1 and 100")
        ids = sorted(self.customers)
        if starting_after is not None:
            if starting_after not in self.customers:
                raise BillingError("not_found", f"Customer not found: {starting_after}")
            idx = ids.index(starting_after) + 1
            ids = ids[idx:]
        page = ids[:limit]
        return {
            "data": [self.customers[cid].to_dict() for cid in page],
            "has_more": len(ids) > limit,
        }

    def retrieve_payment_intent(self, payment_intent: str) -> dict[str, Any]:
        pi = self.payment_intents.get(payment_intent)
        if pi is None:
            raise BillingError("not_found", f"PaymentIntent not found: {payment_intent}")
        return pi.to_dict()

    def list_refunds(
        self, payment_intent: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        if limit < 1 or limit > 100:
            raise BillingError("invalid_limit", "limit must be between 1 and 100")
        if payment_intent is not None and payment_intent not in self.payment_intents:
            raise BillingError("not_found", f"PaymentIntent not found: {payment_intent}")
        matching = [
            r
            for r in self.refunds.values()
            if payment_intent is None or r.payment_intent == payment_intent
        ]
        matching.sort(key=lambda r: r.id)
        page = matching[:limit]
        return {
            "data": [r.to_dict() for r in page],
            "has_more": len(matching) > limit,
        }

    def retrieve_invoice(self, invoice: str) -> dict[str, Any]:
        inv = self.invoices.get(invoice)
        if inv is None:
            raise BillingError("not_found", f"Invoice not found: {invoice}")
        return inv.to_dict(self.invoice_items)

    # ------------------------------------------------------------------
    # Write tools (pure domain mutations, wrapped by call_tool / call_tool_async)
    # ------------------------------------------------------------------

    def _do_create_refund(
        self, payment_intent: str, amount: Any, reason: str | None = None
    ) -> dict[str, Any]:
        pi = self.payment_intents.get(payment_intent)
        if pi is None:
            raise BillingError("not_found", f"PaymentIntent not found: {payment_intent}")
        dec_amount = _to_decimal(amount, "amount")
        if dec_amount <= Decimal("0.00"):
            raise BillingError("invalid_amount", "Refund amount must be greater than 0.00")
        refundable = pi.captured - pi.amount_refunded
        if dec_amount > refundable:
            raise BillingError(
                "exceeds_refundable",
                f"Refund amount {dec_amount} exceeds refundable balance {refundable} "
                f"for {payment_intent}",
            )

        self._refund_seq += 1
        ref = Refund(
            id=f"re_{self._refund_seq:04d}",
            payment_intent=pi.id,
            customer=pi.customer,
            amount=dec_amount,
            currency=pi.currency,
            reason=reason,
            created_at=self._clock(),
        )
        self.refunds[ref.id] = ref
        pi.amount_refunded = (pi.amount_refunded + dec_amount).quantize(TWO_PLACES)
        result = ref.to_dict()
        self._record_effect(
            "create_refund",
            {"payment_intent": payment_intent, "amount": str(dec_amount), "reason": reason},
            result,
        )
        return result

    def _do_create_credit(
        self, customer: str, amount: Any, memo: str | None = None
    ) -> dict[str, Any]:
        cust = self.customers.get(customer)
        if cust is None:
            raise BillingError("not_found", f"Customer not found: {customer}")
        dec_amount = _to_decimal(amount, "amount")
        # DECISION: Allow negative credit adjustments so M8 compensation
        # (`create_credit(amount: -$.args.amount)`) works cleanly; reject zero.
        if dec_amount == Decimal("0.00"):
            raise BillingError("invalid_amount", "Credit amount must be non-zero")

        self._credit_seq += 1
        credit = Credit(
            id=f"cr_{self._credit_seq:04d}",
            customer=cust.id,
            amount=dec_amount,
            currency=cust.currency,
            memo=memo,
            created_at=self._clock(),
        )
        self.credits[credit.id] = credit
        cust.credit_balance = (cust.credit_balance + dec_amount).quantize(TWO_PLACES)
        result = credit.to_dict()
        self._record_effect(
            "create_credit",
            {"customer": customer, "amount": str(dec_amount), "memo": memo},
            result,
        )
        return result

    def _do_create_invoice_item(
        self,
        customer: str,
        amount: Any,
        description: str | None = None,
        invoice: str | None = None,
    ) -> dict[str, Any]:
        cust = self.customers.get(customer)
        if cust is None:
            raise BillingError("not_found", f"Customer not found: {customer}")
        dec_amount = _to_decimal(amount, "amount")
        if dec_amount <= Decimal("0.00"):
            raise BillingError("invalid_amount", "Invoice item amount must be greater than 0.00")

        target_inv: Invoice | None = None
        if invoice is not None:
            target_inv = self.invoices.get(invoice)
            if target_inv is None:
                raise BillingError("not_found", f"Invoice not found: {invoice}")
            if target_inv.customer != cust.id:
                raise BillingError(
                    "invoice_customer_mismatch",
                    f"Invoice {invoice} does not belong to customer {customer}",
                )
            if target_inv.finalized:
                raise BillingError(
                    "invoice_finalized",
                    f"Cannot add line item to finalized invoice {invoice}",
                )
        else:
            # Find an existing draft invoice for customer, or create a new draft invoice.
            for inv in self.invoices.values():
                if inv.customer == cust.id and not inv.finalized:
                    target_inv = inv
                    break
            if target_inv is None:
                self._invoice_seq += 1
                inv_id = f"in_{self._invoice_seq:04d}"
                target_inv = Invoice(
                    id=inv_id, customer=cust.id, currency=cust.currency, finalized=False
                )
                self.invoices[inv_id] = target_inv

        self._invoice_item_seq += 1
        item = InvoiceItem(
            id=f"ii_{self._invoice_item_seq:04d}",
            invoice=target_inv.id,
            customer=cust.id,
            amount=dec_amount,
            currency=cust.currency,
            description=description,
            deleted=False,
        )
        self.invoice_items[item.id] = item
        target_inv.line_items.append(item.id)
        result = item.to_dict()
        self._record_effect(
            "create_invoice_item",
            {
                "customer": customer,
                "amount": str(dec_amount),
                "description": description,
                "invoice": target_inv.id,
            },
            result,
        )
        return result

    def _do_delete_invoice_item(self, id: str) -> dict[str, Any]:
        item = self.invoice_items.get(id)
        if item is None:
            raise BillingError("not_found", f"InvoiceItem not found: {id}")
        if item.deleted:
            raise BillingError("already_deleted", f"InvoiceItem already deleted: {id}")
        inv = self.invoices[item.invoice]
        if inv.finalized:
            raise BillingError(
                "invoice_finalized",
                f"Cannot delete invoice item {id} from finalized invoice {inv.id}",
            )
        item.deleted = True
        result = {"id": item.id, "deleted": True, "invoice": inv.id}
        self._record_effect("delete_invoice_item", {"id": id}, result)
        return result

    def _do_cancel_subscription(self, id: str) -> dict[str, Any]:
        sub = self.subscriptions.get(id)
        if sub is None:
            raise BillingError("not_found", f"Subscription not found: {id}")
        was_active = sub.status != "canceled"
        sub.status = "canceled"
        result = sub.to_dict()
        if was_active:
            self._record_effect("cancel_subscription", {"id": id}, result)
        return result

    def _record_effect(
        self, tool: str, args: dict[str, Any], result: dict[str, Any]
    ) -> None:
        self.effect_log.append(
            {
                "seq": len(self.effect_log) + 1,
                "tool": tool,
                "args": args,
                "result": result,
            }
        )

    # ------------------------------------------------------------------
    # Public tool dispatch (synchronous and async, with fault injection)
    # ------------------------------------------------------------------

    def _dispatch_raw(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "list_customers":
            return self.list_customers(**args)
        if tool == "retrieve_payment_intent":
            return self.retrieve_payment_intent(**args)
        if tool == "list_refunds":
            return self.list_refunds(**args)
        if tool == "retrieve_invoice":
            return self.retrieve_invoice(**args)
        if tool == "create_refund":
            return self._do_create_refund(**args)
        if tool == "create_credit":
            return self._do_create_credit(**args)
        if tool == "create_invoice_item":
            return self._do_create_invoice_item(**args)
        if tool == "delete_invoice_item":
            return self._do_delete_invoice_item(**args)
        if tool == "cancel_subscription":
            return self._do_cancel_subscription(**args)
        raise BillingError("unknown_tool", f"Unknown tool: {tool}")

    def call_tool(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a tool synchronously, applying any configured faults."""
        call_args = args or {}
        call_num, matched = self.faults.next_call(tool)
        self.faults.check_before_commit(tool, call_num, matched)
        result = self._dispatch_raw(tool, call_args)
        self.faults.check_after_commit(tool, call_num, matched)
        return result

    async def call_tool_async(
        self, tool: str, args: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Execute a tool asynchronously, applying any configured faults."""
        call_args = args or {}
        call_num, matched = self.faults.next_call(tool)
        await self.faults.check_before_commit_async(tool, call_num, matched)
        result = self._dispatch_raw(tool, call_args)
        await self.faults.check_after_commit_async(tool, call_num, matched)
        return result

    # Convenience wrappers for direct Python usage
    def create_refund(
        self, payment_intent: str, amount: Any, reason: str | None = None
    ) -> dict[str, Any]:
        return self.call_tool(
            "create_refund",
            {"payment_intent": payment_intent, "amount": amount, "reason": reason},
        )

    def create_credit(
        self, customer: str, amount: Any, memo: str | None = None
    ) -> dict[str, Any]:
        return self.call_tool(
            "create_credit", {"customer": customer, "amount": amount, "memo": memo}
        )

    def create_invoice_item(
        self,
        customer: str,
        amount: Any,
        description: str | None = None,
        invoice: str | None = None,
    ) -> dict[str, Any]:
        return self.call_tool(
            "create_invoice_item",
            {
                "customer": customer,
                "amount": amount,
                "description": description,
                "invoice": invoice,
            },
        )

    def delete_invoice_item(self, id: str) -> dict[str, Any]:
        return self.call_tool("delete_invoice_item", {"id": id})

    def cancel_subscription(self, id: str) -> dict[str, Any]:
        return self.call_tool("cancel_subscription", {"id": id})

    # ------------------------------------------------------------------
    # State inspection, hashing & invariants
    # ------------------------------------------------------------------

    def dump_state(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "customers": {k: self.customers[k].to_dict() for k in sorted(self.customers)},
            "payment_intents": {
                k: self.payment_intents[k].to_dict() for k in sorted(self.payment_intents)
            },
            "refunds": {k: self.refunds[k].to_dict() for k in sorted(self.refunds)},
            "credits": {k: self.credits[k].to_dict() for k in sorted(self.credits)},
            "invoices": {
                k: self.invoices[k].to_dict(self.invoice_items)
                for k in sorted(self.invoices)
            },
            "invoice_items": {
                k: self.invoice_items[k].to_dict() for k in sorted(self.invoice_items)
            },
            "subscriptions": {
                k: self.subscriptions[k].to_dict() for k in sorted(self.subscriptions)
            },
        }

    def state_hash(self) -> str:
        payload = json.dumps(
            self.dump_state(), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def check_invariants(self) -> None:
        """Verify all billing world invariants; raises AssertionError on violation."""
        refunds_by_pi: dict[str, Decimal] = {
            pi_id: Decimal("0.00") for pi_id in self.payment_intents
        }
        for ref in self.refunds.values():
            assert ref.payment_intent in self.payment_intents, f"Orphan refund {ref.id}"
            assert ref.customer in self.customers, f"Orphan refund customer {ref.customer}"
            assert ref.amount > Decimal("0.00"), f"Non-positive refund {ref.id}"
            refunds_by_pi[ref.payment_intent] += ref.amount

        for pi_id, pi in self.payment_intents.items():
            assert pi.customer in self.customers, f"Orphan PI {pi_id}"
            assert Decimal("0.00") <= pi.captured <= pi.amount, (
                f"PI {pi_id} captured {pi.captured} out of bounds [0, {pi.amount}]"
            )
            assert Decimal("0.00") <= pi.amount_refunded <= pi.captured, (
                f"PI {pi_id} amount_refunded {pi.amount_refunded} exceeds captured {pi.captured}"
            )
            assert pi.amount_refunded == refunds_by_pi[pi_id], (
                f"PI {pi_id} amount_refunded {pi.amount_refunded} != "
                f"sum(refunds) {refunds_by_pi[pi_id]}"
            )

        credits_by_cust: dict[str, Decimal] = {cid: Decimal("0.00") for cid in self.customers}
        for cr in self.credits.values():
            assert cr.customer in self.customers, f"Orphan credit {cr.id}"
            assert cr.amount != Decimal("0.00"), f"Zero credit {cr.id}"
            credits_by_cust[cr.customer] += cr.amount

        for cid, cust in self.customers.items():
            assert cust.credit_balance == credits_by_cust[cid], (
                f"Customer {cid} balance {cust.credit_balance} != "
                f"sum(credits) {credits_by_cust[cid]}"
            )

        for item in self.invoice_items.values():
            assert item.invoice in self.invoices, f"Orphan invoice item {item.id}"
            assert item.customer in self.customers, f"Orphan invoice item customer {item.customer}"
            assert item.amount > Decimal("0.00"), f"Non-positive invoice item {item.id}"
            inv = self.invoices[item.invoice]
            if inv.finalized:
                assert not item.deleted, f"Deleted item {item.id} on finalized invoice {inv.id}"

        for sub in self.subscriptions.values():
            assert sub.customer in self.customers, f"Orphan subscription {sub.id}"
            assert sub.status in {"active", "canceled"}, f"Bad subscription status {sub.status}"
