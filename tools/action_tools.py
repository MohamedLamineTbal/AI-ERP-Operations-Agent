"""Explicit, validated business actions for the ERP application.

These functions use ORM operations and are never exposed to the model. The
graph calls them only after a human approves the matching proposal.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from database import engine
from models import Invoice, Order, Product, PurchaseOrder


OrderStatus = Literal["pending", "processing", "shipped", "completed", "cancelled"]

# Fulfilment only moves forward. Reaching "cancelled" goes through cancel_order,
# which records a reason.
ORDER_TRANSITIONS: dict[str, tuple[OrderStatus, ...]] = {
    "pending": ("processing", "cancelled"),
    "processing": ("shipped", "cancelled"),
    "shipped": ("completed",),
    "completed": (),
    "cancelled": (),
}


CancelBlocker = Literal["cancelled", "fulfilled", "paid_invoice"]


def cancel_blocker(status: str, invoice_status: str | None) -> CancelBlocker | None:
    """Why an order in this state can't be cancelled, or None if it can."""
    if status == "cancelled":
        return "cancelled"
    if "cancelled" not in ORDER_TRANSITIONS[status]:
        return "fulfilled"
    # A paid invoice needs a refund first, and there is no refund workflow yet.
    if invoice_status == "paid":
        return "paid_invoice"
    return None


def next_order_statuses(status: str) -> list[OrderStatus]:
    """The statuses update_order_status accepts from *status*."""
    return [s for s in ORDER_TRANSITIONS[status] if s != "cancelled"]


ReminderBlocker = Literal[
    "paid", "cancelled", "draft", "order_cancelled", "not_due", "already_reminded"
]


def reminder_blocker(
    status: str,
    due_date: date,
    reminder_sent_at: datetime | None,
    order_status: str,
    today: date,
) -> ReminderBlocker | None:
    """Why an invoice can't get a reminder today, or None if it can."""
    if status in ("paid", "cancelled", "draft"):
        return status
    if order_status == "cancelled":
        return "order_cancelled"
    if status == "sent" and due_date >= today:
        return "not_due"
    # Recording a second reminder would overwrite the first one's time.
    if reminder_sent_at is not None:
        return "already_reminded"
    return None


def eligible_reminder_invoice_ids(invoice_ids: Iterable[int]) -> set[int]:
    """The listed invoices that exist and can get a reminder today."""
    today = date.today()
    with Session(engine) as session:
        rows = session.execute(
            select(
                Invoice.id,
                Invoice.status,
                Invoice.due_date,
                Invoice.reminder_sent_at,
                Order.status,
            )
            .join(Order, Invoice.order_id == Order.id)
            .where(Invoice.id.in_(set(invoice_ids)))
        )
        return {
            invoice_id
            for invoice_id, *state in rows
            if reminder_blocker(*state, today) is None
        }


# Restocking fills a low product up to twice its reorder threshold, counting
# units already on open purchase orders so a repeated request orders nothing.
RESTOCK_TARGET_MULTIPLE = 2
OPEN_PURCHASE_ORDER_STATUSES = ("draft", "ordered")
# Far above any real order here; stops typos before they reach a slip.
MAX_PURCHASE_QUANTITY = 100_000
# First key of the per-product advisory lock that serialises purchase orders.
_PURCHASE_ORDER_LOCK = 1


def is_low_stock(stock_quantity: int, reorder_threshold: int) -> bool:
    # The threshold is a reorder point: reaching it is the signal to reorder.
    return stock_quantity <= reorder_threshold


def restock_quantity(stock_quantity: int, reorder_threshold: int, on_order: int) -> int:
    """Units to order now; 0 when the product isn't low or enough is on order."""
    if not is_low_stock(stock_quantity, reorder_threshold):
        return 0
    target = RESTOCK_TARGET_MULTIPLE * reorder_threshold
    return max(0, target - stock_quantity - on_order)


def on_order_quantities(session: Session, product_ids: Iterable[int]) -> dict[int, int]:
    """Units on draft or ordered purchase orders, for each product that has any."""
    rows = session.execute(
        select(PurchaseOrder.product_id, func.sum(PurchaseOrder.quantity))
        .where(
            PurchaseOrder.product_id.in_(set(product_ids)),
            PurchaseOrder.status.in_(OPEN_PURCHASE_ORDER_STATUSES),
        )
        .group_by(PurchaseOrder.product_id)
    )
    return {product_id: int(total) for product_id, total in rows}


def restock_quantities(product_ids: Iterable[int]) -> dict[int, int]:
    """Units to order for each listed product that needs restocking now."""
    product_ids = set(product_ids)
    with Session(engine) as session:
        on_order = on_order_quantities(session, product_ids)
        quantities = {
            product_id: restock_quantity(stock, threshold, on_order.get(product_id, 0))
            for product_id, stock, threshold in session.execute(
                select(
                    Product.id, Product.stock_quantity, Product.reorder_threshold
                ).where(Product.id.in_(product_ids))
            )
        }
    return {product_id: units for product_id, units in quantities.items() if units > 0}


class BusinessActionError(ValueError):
    """Raised when an action violates an ERP business rule."""


class ActionInput(BaseModel):
    """Shared strict validation behavior for business-action inputs."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreatePurchaseOrderInput(ActionInput):
    product_id: int = Field(gt=0)
    quantity: int = Field(gt=0, le=MAX_PURCHASE_QUANTITY)
    reason: str = Field(min_length=3, max_length=500)


class CancelOrderInput(ActionInput):
    order_id: int = Field(gt=0)
    reason: str = Field(min_length=3, max_length=500)


class UpdateOrderStatusInput(ActionInput):
    order_id: int = Field(gt=0)
    new_status: OrderStatus


class MarkInvoiceReminderSentInput(ActionInput):
    invoice_id: int = Field(gt=0)


def get_unit_costs(product_ids: Iterable[int]) -> dict[int, Decimal]:
    """Return the supplier unit cost of each listed product that exists."""
    with Session(engine) as session:
        rows = session.execute(
            select(Product.id, Product.unit_cost).where(
                Product.id.in_(set(product_ids))
            )
        )
        return {product_id: unit_cost for product_id, unit_cost in rows}


def create_purchase_order(
    product_id: int,
    quantity: int,
    reason: str,
    *,
    _session: Session | None = None,
    restock: bool = False,
    approved_unit_cost: Decimal | None = None,
) -> dict[str, Any]:
    """Create a draft purchase order for an existing product.

    With restock=True, refuses unless the product still needs exactly this
    many units once open purchase orders are counted, so a stale or concurrent
    restock can't order the wrong amount. With approved_unit_cost, refuses if
    the supplier cost has changed since the approver saw it.
    """
    action = CreatePurchaseOrderInput(
        product_id=product_id, quantity=quantity, reason=reason
    )

    if _session is not None:
        return _create_purchase_order(_session, action, restock, approved_unit_cost)
    with Session(engine) as session, session.begin():
        return _create_purchase_order(session, action, restock, approved_unit_cost)


def _create_purchase_order(
    session: Session,
    action: CreatePurchaseOrderInput,
    restock: bool,
    approved_unit_cost: Decimal | None,
) -> dict[str, Any]:
    """Create a purchase order within a caller-managed transaction."""
    # An advisory lock, not FOR UPDATE: row locks need UPDATE rights on
    # products, which the app login doesn't have. Held until commit.
    session.execute(
        select(func.pg_advisory_xact_lock(_PURCHASE_ORDER_LOCK, action.product_id))
    )
    product = session.get(Product, action.product_id, populate_existing=True)
    if product is None:
        raise BusinessActionError(f"Product {action.product_id} does not exist.")
    if restock:
        on_order = on_order_quantities(session, [product.id]).get(product.id, 0)
        needed = restock_quantity(
            product.stock_quantity, product.reorder_threshold, on_order
        )
        if action.quantity != needed:
            raise BusinessActionError(
                f"Product {product.id} now needs {needed} more units, not "
                f"{action.quantity}, counting {on_order} already on order. Ask again "
                "for an up-to-date restock."
            )
    if approved_unit_cost is not None and product.unit_cost != approved_unit_cost:
        raise BusinessActionError(
            f"The unit cost of product {product.id} changed from {approved_unit_cost} "
            f"to {product.unit_cost} since this was prepared. Ask again for an "
            "up-to-date purchase order."
        )

    purchase_order = PurchaseOrder(
        product=product,
        quantity=action.quantity,
        unit_cost=product.unit_cost,
        status="draft",
        reason=action.reason,
    )
    session.add(purchase_order)
    session.flush()

    return {
        "id": purchase_order.id,
        "product_id": purchase_order.product_id,
        "quantity": purchase_order.quantity,
        "unit_cost": purchase_order.unit_cost,
        "status": purchase_order.status,
        "reason": purchase_order.reason,
    }


def cancel_order(
    order_id: int, reason: str, *, _session: Session | None = None
) -> dict[str, Any]:
    """Cancel an eligible order, record the reason, and cancel its unpaid invoice."""
    action = CancelOrderInput(order_id=order_id, reason=reason)

    if _session is not None:
        return _cancel_order(_session, action)
    with Session(engine) as session, session.begin():
        return _cancel_order(session, action)


def _cancel_order(session: Session, action: CancelOrderInput) -> dict[str, Any]:
    """Cancel an order within a caller-managed transaction."""
    order = session.scalar(
        select(Order).where(Order.id == action.order_id).with_for_update()
    )
    if order is None:
        raise BusinessActionError(f"Order {action.order_id} does not exist.")
    invoice = session.scalar(
        select(Invoice).where(Invoice.order_id == order.id).with_for_update()
    )
    blocker = cancel_blocker(order.status, invoice.status if invoice else None)
    if blocker == "cancelled":
        raise BusinessActionError(f"Order {action.order_id} is already cancelled.")
    if blocker == "fulfilled":
        raise BusinessActionError(
            f"Order {action.order_id} is {order.status} and cannot be cancelled."
        )
    if blocker == "paid_invoice":
        raise BusinessActionError(
            f"Order {action.order_id} has paid invoice {invoice.id}. "
            "Refund it before cancelling the order."
        )

    order.status = "cancelled"
    order.cancellation_reason = action.reason
    cancelled_invoice_id = None
    if invoice is not None and invoice.status != "cancelled":
        invoice.status = "cancelled"
        cancelled_invoice_id = invoice.id
    session.flush()

    return {
        "id": order.id,
        "status": order.status,
        "cancellation_reason": order.cancellation_reason,
        "cancelled_invoice_id": cancelled_invoice_id,
    }


def update_order_status(
    order_id: int,
    new_status: OrderStatus,
    *,
    _session: Session | None = None,
) -> dict[str, Any]:
    """Set an order to a validated status without bypassing cancellation rules."""
    action = UpdateOrderStatusInput(order_id=order_id, new_status=new_status)

    if _session is not None:
        return _update_order_status(_session, action)
    with Session(engine) as session, session.begin():
        return _update_order_status(session, action)


def _update_order_status(
    session: Session, action: UpdateOrderStatusInput
) -> dict[str, Any]:
    """Update an order within a caller-managed transaction."""
    order = session.scalar(
        select(Order).where(Order.id == action.order_id).with_for_update()
    )
    if order is None:
        raise BusinessActionError(f"Order {action.order_id} does not exist.")
    if action.new_status == "cancelled":
        raise BusinessActionError(
            "Use cancel_order to enforce cancellation rules and record a reason."
        )
    if order.status == "cancelled":
        raise BusinessActionError(
            f"Cancelled order {action.order_id} cannot change status."
        )
    if action.new_status == order.status:
        raise BusinessActionError(
            f"Order {action.order_id} is already {order.status}."
        )
    allowed = next_order_statuses(order.status)
    if action.new_status not in allowed:
        only = f" It can only move to {' or '.join(allowed)}." if allowed else ""
        raise BusinessActionError(
            f"Order {action.order_id} is {order.status} and can't move to "
            f"{action.new_status}.{only}"
        )

    order.status = action.new_status
    session.flush()

    return {"id": order.id, "status": order.status}


def mark_invoice_reminder_sent(
    invoice_id: int, *, _session: Session | None = None
) -> dict[str, Any]:
    """Record the time at which an existing invoice reminder was sent."""
    action = MarkInvoiceReminderSentInput(invoice_id=invoice_id)

    if _session is not None:
        return _mark_invoice_reminder_sent(_session, action)
    with Session(engine) as session, session.begin():
        return _mark_invoice_reminder_sent(session, action)


_REMINDER_REFUSALS: dict[str, str] = {
    "paid": "Invoice {invoice.id} is paid, so it needs no reminder.",
    "cancelled": "Invoice {invoice.id} is cancelled, so it needs no reminder.",
    "draft": "Invoice {invoice.id} is a draft and hasn't been sent to the customer.",
    "order_cancelled": "Invoice {invoice.id} belongs to cancelled order {invoice.order_id}.",
    "not_due": "Invoice {invoice.id} isn't due until {invoice.due_date}.",
    "already_reminded": (
        "A reminder for invoice {invoice.id} is already on record from "
        "{invoice.reminder_sent_at:%Y-%m-%d}."
    ),
}


def _mark_invoice_reminder_sent(
    session: Session, action: MarkInvoiceReminderSentInput
) -> dict[str, Any]:
    """Mark a reminder within a caller-managed transaction."""
    invoice = session.scalar(
        select(Invoice).where(Invoice.id == action.invoice_id).with_for_update()
    )
    if invoice is None:
        raise BusinessActionError(f"Invoice {action.invoice_id} does not exist.")
    blocker = reminder_blocker(
        invoice.status,
        invoice.due_date,
        invoice.reminder_sent_at,
        invoice.order.status,
        date.today(),
    )
    if blocker is not None:
        raise BusinessActionError(
            _REMINDER_REFUSALS[blocker].format(invoice=invoice)
        )

    invoice.reminder_sent_at = datetime.now(timezone.utc)
    session.flush()

    return {
        "id": invoice.id,
        "reminder_sent_at": invoice.reminder_sent_at,
    }
