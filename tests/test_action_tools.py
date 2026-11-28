"""Integration tests for explicit ERP business actions."""

import threading
import time
from datetime import date, datetime, timedelta, timezone
from itertools import product as pairs
from typing import get_args

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from database import engine
from models import Invoice, Order, Product, PurchaseOrder
from seed import create_admin_engine
from tools.action_tools import (
    ORDER_TRANSITIONS,
    BusinessActionError,
    OrderStatus,
    cancel_order,
    create_purchase_order,
    mark_invoice_reminder_sent,
    update_order_status,
)

admin_engine = create_admin_engine()


MISSING_ID = 2_000_000_000


def test_create_purchase_order() -> None:
    with Session(engine) as session:
        product = session.scalar(select(Product).order_by(Product.id))
    assert product is not None
    product_id = product.id

    result = create_purchase_order(product_id, 25, "Replenish warehouse stock")
    try:
        with Session(engine) as session:
            purchase_order = session.get(PurchaseOrder, result["id"])
            assert purchase_order is not None
            assert purchase_order.product_id == product_id
            assert purchase_order.quantity == 25
            assert purchase_order.status == "draft"
            assert purchase_order.reason == "Replenish warehouse stock"
            assert purchase_order.unit_cost == product.unit_cost
    finally:
        with Session(admin_engine) as session, session.begin():
            purchase_order = session.get(PurchaseOrder, result["id"])
            if purchase_order is not None:
                session.delete(purchase_order)


def test_create_purchase_order_rejects_quantity_above_the_ceiling() -> None:
    with pytest.raises(ValidationError, match="less than or equal to 100000"):
        create_purchase_order(1, 100_001, "Far too many units")


def test_concurrent_restocks_of_one_product_do_not_over_order() -> None:
    with Session(admin_engine) as session, session.begin():
        product = session.scalar(select(Product).order_by(Product.id))
        product.stock_quantity, product.reorder_threshold = 2, 10
        product_id = product.id
        for purchase_order in session.scalars(
            select(PurchaseOrder).where(PurchaseOrder.product_id == product_id)
        ):
            purchase_order.status = "received"

    outcome: dict[str, str] = {}

    def second_restock() -> None:
        try:
            create_purchase_order(product_id, 18, "Second restock", restock=True)
            outcome["result"] = "created"
        except BusinessActionError as error:
            outcome["result"] = str(error)

    with Session(engine) as first, first.begin():
        create_purchase_order(product_id, 18, "First restock", _session=first, restock=True)
        racer = threading.Thread(target=second_restock)
        racer.start()
        _wait_for_a_blocked_advisory_lock()
    racer.join(timeout=10)

    assert "needs 0 more units" in outcome["result"]
    with Session(engine) as session:
        open_units = session.scalar(
            select(func.sum(PurchaseOrder.quantity)).where(
                PurchaseOrder.product_id == product_id,
                PurchaseOrder.status.in_(["draft", "ordered"]),
            )
        )
    assert open_units == 18


def _wait_for_a_blocked_advisory_lock(timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    with admin_engine.connect() as connection:
        while time.monotonic() < deadline:
            waiting = connection.scalar(
                text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
            )
            connection.rollback()
            if waiting:
                return
            time.sleep(0.02)
    raise AssertionError("The second restock never waited for the first one's lock.")


def test_create_purchase_order_rejects_nonpositive_quantity() -> None:
    with pytest.raises(ValidationError):
        create_purchase_order(1, 0, "Invalid quantity")


def test_create_purchase_order_requires_existing_product() -> None:
    with pytest.raises(BusinessActionError, match="does not exist"):
        create_purchase_order(MISSING_ID, 10, "Product does not exist")


def _pending_order_id(with_invoice: bool) -> int:
    with Session(engine) as session:
        invoiced = select(Invoice.order_id)
        condition = Order.id.in_(invoiced) if with_invoice else Order.id.not_in(invoiced)
        order_id = session.scalar(
            select(Order.id).where(Order.status == "pending", condition).order_by(Order.id)
        )
    assert order_id is not None
    return order_id


def _set_invoice_status(order_id: int, status: str) -> int:
    with Session(admin_engine) as session, session.begin():
        invoice = session.scalar(select(Invoice).where(Invoice.order_id == order_id))
        invoice.status = status
        return invoice.id


def test_cancel_order_without_an_invoice() -> None:
    order_id = _pending_order_id(with_invoice=False)

    result = cancel_order(order_id, "Customer requested cancellation")

    assert result["cancelled_invoice_id"] is None
    with Session(engine) as session:
        order = session.get(Order, order_id)
        assert (order.status, order.cancellation_reason) == (
            "cancelled",
            "Customer requested cancellation",
        )


@pytest.mark.parametrize("invoice_status", ["draft", "sent", "overdue", "cancelled"])
def test_cancelling_an_order_cancels_its_unpaid_invoice(invoice_status: str) -> None:
    order_id = _pending_order_id(with_invoice=True)
    invoice_id = _set_invoice_status(order_id, invoice_status)

    result = cancel_order(order_id, "Customer requested cancellation")

    already_cancelled = invoice_status == "cancelled"
    assert result["cancelled_invoice_id"] == (None if already_cancelled else invoice_id)
    with Session(engine) as session:
        assert session.get(Order, order_id).status == "cancelled"
        assert session.get(Invoice, invoice_id).status == "cancelled"


def test_an_order_with_a_paid_invoice_is_not_cancelled() -> None:
    order_id = _pending_order_id(with_invoice=True)
    invoice_id = _set_invoice_status(order_id, "paid")

    with pytest.raises(BusinessActionError, match="paid invoice"):
        cancel_order(order_id, "Customer requested cancellation")

    with Session(engine) as session:
        assert session.get(Order, order_id).status == "pending"
        assert session.get(Invoice, invoice_id).status == "paid"


def test_cancel_order_requires_existing_order() -> None:
    with pytest.raises(BusinessActionError, match="does not exist"):
        cancel_order(MISSING_ID, "Order does not exist")


def test_cancel_order_rejects_already_cancelled_order() -> None:
    with Session(engine) as session:
        order_id = session.scalar(
            select(Order.id).where(Order.status == "cancelled")
        )
    assert order_id is not None

    with pytest.raises(BusinessActionError, match="already cancelled"):
        cancel_order(order_id, "Duplicate cancellation")


@pytest.mark.parametrize("status", ["shipped", "completed"])
def test_cancel_order_rejects_fulfilled_order(status: str) -> None:
    with Session(engine) as session:
        order_id = session.scalar(select(Order.id).where(Order.status == status))
    assert order_id is not None

    with pytest.raises(BusinessActionError, match=status):
        cancel_order(order_id, "Too late to cancel")
    with Session(engine) as session:
        assert session.get(Order, order_id).status == status


def test_update_order_status() -> None:
    with Session(engine) as session:
        order = session.scalar(select(Order).where(Order.status == "pending"))
        assert order is not None
        order_id = order.id
        original_status = order.status

    try:
        result = update_order_status(order_id, "processing")
        assert result == {"id": order_id, "status": "processing"}

        with Session(engine) as session:
            updated_order = session.get(Order, order_id)
            assert updated_order is not None
            assert updated_order.status == "processing"
    finally:
        with Session(admin_engine) as session, session.begin():
            order = session.get(Order, order_id)
            assert order is not None
            order.status = original_status


def test_update_order_status_rejects_invalid_status() -> None:
    with pytest.raises(ValidationError):
        update_order_status(1, "not-a-real-status")  # type: ignore[arg-type]


def test_update_order_status_requires_existing_order() -> None:
    with pytest.raises(BusinessActionError, match="does not exist"):
        update_order_status(MISSING_ID, "processing")


def test_update_order_status_cannot_bypass_cancel_action() -> None:
    with pytest.raises(BusinessActionError, match="Use cancel_order"):
        update_order_status(1, "cancelled")


def test_mark_invoice_reminder_sent() -> None:
    with Session(engine) as session:
        invoice = session.scalar(select(Invoice).order_by(Invoice.id))
        assert invoice is not None
        invoice_id = invoice.id
        original_sent_at = invoice.reminder_sent_at

    try:
        result = mark_invoice_reminder_sent(invoice_id)
        assert result["id"] == invoice_id
        assert isinstance(result["reminder_sent_at"], datetime)

        with Session(engine) as session:
            updated_invoice = session.get(Invoice, invoice_id)
            assert updated_invoice is not None
            assert updated_invoice.reminder_sent_at is not None
    finally:
        with Session(admin_engine) as session, session.begin():
            invoice = session.get(Invoice, invoice_id)
            assert invoice is not None
            invoice.reminder_sent_at = original_sent_at


@pytest.mark.parametrize(
    "status, due_in_days, reminded, order_status, refusal",
    [
        ("overdue", -10, False, "pending", None),
        ("sent", -1, False, "pending", None),
        ("sent", 0, False, "pending", "isn't due"),
        ("sent", 5, False, "pending", "isn't due"),
        ("paid", -10, False, "completed", "is paid"),
        ("cancelled", -10, False, "pending", "is cancelled"),
        ("draft", -10, False, "pending", "is a draft"),
        ("overdue", -10, False, "cancelled", "cancelled order"),
        ("overdue", -10, True, "pending", "already on record"),
    ],
)
def test_reminders_only_go_to_invoices_that_are_owed_and_past_due(
    status: str, due_in_days: int, reminded: bool, order_status: str, refusal: str | None
) -> None:
    earlier = datetime(2026, 1, 5, tzinfo=timezone.utc)
    with Session(admin_engine) as session, session.begin():
        invoice = session.scalar(select(Invoice).order_by(Invoice.id))
        invoice.status = status
        invoice.due_date = date.today() + timedelta(days=due_in_days)
        invoice.reminder_sent_at = earlier if reminded else None
        invoice.order.status = order_status
        session.flush()
        try:
            if refusal is None:
                mark_invoice_reminder_sent(invoice.id, _session=session)
                assert invoice.reminder_sent_at is not None
            else:
                with pytest.raises(BusinessActionError, match=refusal):
                    mark_invoice_reminder_sent(invoice.id, _session=session)
                assert invoice.reminder_sent_at == (earlier if reminded else None)
        finally:
            session.rollback()


def test_mark_invoice_reminder_requires_existing_invoice() -> None:
    with pytest.raises(BusinessActionError, match="does not exist"):
        mark_invoice_reminder_sent(MISSING_ID)


FULFILMENT_STEPS = {
    ("pending", "processing"),
    ("processing", "shipped"),
    ("shipped", "completed"),
}


@pytest.mark.parametrize(
    "current, new",
    [p for p in pairs(get_args(OrderStatus), repeat=2) if p[1] != "cancelled"],
)
def test_order_status_only_moves_forward_one_step(current: str, new: str) -> None:
    with Session(engine) as session, session.begin():
        order = session.scalar(select(Order).order_by(Order.id))
        assert order is not None
        order.status = current
        session.flush()
        try:
            if (current, new) in FULFILMENT_STEPS:
                assert update_order_status(order.id, new, _session=session)["status"] == new
            else:
                with pytest.raises(BusinessActionError):
                    update_order_status(order.id, new, _session=session)
        finally:
            session.rollback()


def test_shipped_and_completed_orders_can_never_return_to_pending_or_processing() -> None:
    reachable = {"shipped", "completed"}
    frontier = list(reachable)
    while frontier:
        for status in ORDER_TRANSITIONS[frontier.pop()]:
            if status not in reachable:
                reachable.add(status)
                frontier.append(status)
    assert reachable.isdisjoint({"pending", "processing"})
