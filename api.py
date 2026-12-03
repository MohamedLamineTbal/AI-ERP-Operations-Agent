"""HTTP API and web frontend for the ERP operations agent."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator, Optional

from fastapi import APIRouter, Cookie, Depends, FastAPI, HTTPException, Response
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from config import ACCESS_KEY, BASE_DIR
from database import check_app_login, create_checkpointer, engine
from graph import (
    build_erp_graph,
    configure_outcome_log,
    create_thread_config,
    initial_state,
    resume_erp_graph,
)
from models import (
    AppliedChange,
    Customer,
    Invoice,
    Order,
    PendingApproval,
    Product,
    PurchaseOrder,
)
from tools.action_tools import (
    cancel_blocker,
    is_low_stock,
    next_order_statuses,
    on_order_quantities,
    reminder_blocker,
    restock_quantity,
)


logger = logging.getLogger("erp_agent")

STEP_LABELS = {
    "understand_request": "Understanding the request",
    "generate_sql": "Looking up the data",
    "check_sql": "Looking up the data",
    "execute_sql": "Looking up the data",
    "answer_query": "Writing the answer",
    "verify_answer": "Checking the answer",
    "prepare_action": "Preparing the change",
    "validate_action": "Checking the change and its cost",
}
QUERY_FAILED = "I couldn't answer that."
DECISION_UNCONFIRMED = (
    "I couldn't confirm whether this went through. Try again: it can't be applied twice."
)
CHANGE_FAILED = "Something went wrong while applying the change, so nothing was changed."
ACTION_FAILED = "I couldn't prepare that change."


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)


class Decision(BaseModel):
    approved: bool


class SessionRequest(BaseModel):
    key: str = Field(min_length=1, max_length=500)


SESSION_COOKIE = "erp_session"
LOCAL_HOSTS = ("127.0.0.1", "localhost")


def _line(event: dict[str, Any]) -> str:
    return json.dumps(event, default=str) + "\n"


def _final_answer(values: dict[str, Any]) -> dict[str, Any]:
    """Describe a finished run without exposing internal errors."""
    if values.get("error"):
        changing = values.get("request_type") in {"action", "query_action"}
        failed = values.get("refusal_reason") or (ACTION_FAILED if changing else QUERY_FAILED)
        return {"type": "answer", "answer": failed, "verified": False, "rows": None}
    rows = values.get("sql_result") if values.get("request_type") == "query" else None
    return {
        "type": "answer",
        "answer": values.get("answer"),
        "verified": values.get("verification") == "passed",
        "rows": rows,
        "truncated": bool(rows) and bool(values.get("sql_truncated")),
    }


def _records(session: Session) -> dict[str, list[dict[str, Any]]]:
    today = date.today()
    products = list(session.scalars(select(Product).order_by(Product.id)))
    on_order = on_order_quantities(session, [p.id for p in products])
    orders = session.scalars(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.invoice))
        .order_by(Order.id)
    )
    return {
        "customers": [
            {
                "id": c.id,
                "name": c.name,
                "company": c.company,
                "email": c.email,
                "createdAt": c.created_at.isoformat(),
            }
            for c in session.scalars(select(Customer).order_by(Customer.id))
        ],
        "products": [
            {
                "id": p.id,
                "name": p.name,
                "sku": p.sku,
                "price": float(p.price),
                "cost": float(p.unit_cost),
                "stock": p.stock_quantity,
                "thr": p.reorder_threshold,
                "low": is_low_stock(p.stock_quantity, p.reorder_threshold),
                "restockQty": restock_quantity(
                    p.stock_quantity, p.reorder_threshold, on_order.get(p.id, 0)
                ),
            }
            for p in products
        ],
        "orders": [
            {
                "id": o.id,
                "customerId": o.customer_id,
                "status": o.status,
                "nextStatuses": next_order_statuses(o.status),
                "cancelBlocker": cancel_blocker(
                    o.status, o.invoice.status if o.invoice else None
                ),
                "total": float(o.total_amount),
                "createdAt": o.created_at.isoformat(),
                "reason": o.cancellation_reason,
                "items": [
                    {
                        "productId": item.product_id,
                        "qty": item.quantity,
                        "unitPrice": float(item.unit_price),
                    }
                    for item in o.items
                ],
            }
            for o in orders
        ],
        "invoices": [
            {
                "id": i.id,
                "customerId": i.customer_id,
                "orderId": i.order_id,
                "amount": float(i.amount),
                "status": i.status,
                "dueDate": i.due_date.isoformat(),
                "reminder": i.reminder_sent_at.isoformat() if i.reminder_sent_at else None,
                "reminderBlocker": reminder_blocker(
                    i.status, i.due_date, i.reminder_sent_at, i.order.status, today
                ),
            }
            for i in session.scalars(
                select(Invoice).options(selectinload(Invoice.order)).order_by(Invoice.id)
            )
        ],
        "purchaseOrders": [
            {
                "id": po.id,
                "productId": po.product_id,
                "qty": po.quantity,
                "unitCost": float(po.unit_cost),
                "status": po.status,
                "reason": po.reason,
                "createdAt": po.created_at.isoformat(),
            }
            for po in session.scalars(select(PurchaseOrder).order_by(PurchaseOrder.id))
        ],
    }


# Long enough to read a slip; short enough that its numbers are still current.
APPROVAL_TTL = timedelta(minutes=30)


def _expired(created_at: datetime) -> bool:
    return datetime.now(timezone.utc) >= created_at + APPROVAL_TTL


def _approval_view(row: PendingApproval, applied: bool = False) -> dict[str, Any]:
    # A change that ran but was never confirmed must not be shown as expired.
    return {
        "id": row.id,
        "question": row.question,
        "approval": row.payload,
        "expiresAt": None if applied else (row.created_at + APPROVAL_TTL).isoformat(),
        "expired": not applied and _expired(row.created_at),
    }


def _applied_outcome(thread_id: str) -> Optional[dict[str, Any]]:
    """What to answer when the database shows the change was applied."""
    with Session(engine) as session:
        change = session.get(AppliedChange, thread_id)
        if change is None:
            return None
        return {"status": "approved", "applied": True, "results": change.results}


def _unapplied_outcome(values: dict[str, Any]) -> dict[str, Any]:
    status = values["approval_status"]
    outcome = {"status": status, "applied": False, "results": []}
    if status == "approved":
        logger.warning("Change not applied: %s", values.get("error"))
        outcome["reason"] = values.get("refusal_reason") or CHANGE_FAILED
    return outcome


def _settle_thread(application: Any, thread_id: str, approved: bool) -> dict[str, Any]:
    """Finish a thread, which an earlier attempt may have left at any step."""
    config = create_thread_config(thread_id)
    state = application.get_state(config)
    if state.interrupts:
        return resume_erp_graph(application, config, approved)
    if not approved:
        # An approval is already recorded but its change never ran: drop the thread.
        return {**state.values, "approval_status": "rejected"}
    return application.invoke(None, config=config)


def create_app(
    graph: Optional[Any] = None,
    *,
    access_key: Optional[str] = None,
    allowed_hosts: Sequence[str] = LOCAL_HOSTS,
) -> FastAPI:
    """Build the API. The graph is created on first use unless one is injected.

    Every /api route needs a session cookie, opened by posting the access key
    to /api/session. Requests for any host other than allowed_hosts are
    refused, so a page that rebinds its domain to this machine cannot reach it.
    Refuses to start when DATABASE_URL is an admin login.
    """
    key = ACCESS_KEY if access_key is None else access_key
    if not key:
        raise RuntimeError(
            "ERP_ACCESS_KEY is not set. Add a long random access key to .env."
        )
    check_app_login()
    session_token = hashlib.sha256(f"erp-session:{key}".encode()).hexdigest()

    def require_session(erp_session: Optional[str] = Cookie(None)) -> None:
        if not erp_session or not secrets.compare_digest(erp_session, session_token):
            raise HTTPException(401, "Enter the access key to continue.")

    app = FastAPI(title="ERP Operations Agent")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    api = APIRouter(prefix="/api", dependencies=[Depends(require_session)])
    compiled = {"graph": graph}

    def agent() -> Any:
        if compiled["graph"] is None:
            try:
                compiled["graph"] = build_erp_graph(checkpointer=create_checkpointer())
            except RuntimeError as error:
                logger.error("Agent unavailable: %s", error)
                raise HTTPException(503, "The assistant is not available right now.")
        return compiled["graph"]

    def forget(application: Any, thread_id: str) -> None:
        # A finished run's state is never read again; keeping it only grows storage.
        try:
            application.checkpointer.delete_thread(thread_id)
        except Exception:
            logger.exception("Could not delete the state of thread %s", thread_id)

    @app.post("/api/session")
    def open_session(request: SessionRequest, response: Response) -> dict[str, bool]:
        if not secrets.compare_digest(request.key.encode(), key.encode()):
            raise HTTPException(401, "That access key is wrong.")
        response.set_cookie(
            SESSION_COOKIE, session_token, httponly=True, samesite="strict"
        )
        return {"ok": True}

    @api.get("/session")
    def session() -> dict[str, bool]:
        return {"ok": True}

    @api.get("/records")
    def records() -> dict[str, list[dict[str, Any]]]:
        with Session(engine) as session:
            return _records(session)

    @api.get("/approvals")
    def approvals() -> list[dict[str, Any]]:
        with Session(engine) as session:
            rows = session.execute(
                select(PendingApproval, AppliedChange.id.is_not(None))
                .outerjoin(AppliedChange, AppliedChange.id == PendingApproval.id)
                .order_by(PendingApproval.created_at)
            )
            return [_approval_view(row, applied) for row, applied in rows]

    @api.post("/ask")
    def ask(request: AskRequest) -> StreamingResponse:
        try:
            start = initial_state(request.question)
        except ValueError as error:
            raise HTTPException(422, str(error))
        application = agent()
        config = create_thread_config()
        thread_id = config["configurable"]["thread_id"]

        def events() -> Iterator[str]:
            last_label = None
            approval = None
            try:
                for chunk in application.stream(start, config=config, stream_mode="updates"):
                    for node, update in chunk.items():
                        if node == "__interrupt__":
                            approval = update[0].value
                            continue
                        label = STEP_LABELS.get(node)
                        if label and label != last_label:
                            last_label = label
                            yield _line({"type": "step", "label": label})
                if approval is not None:
                    with Session(engine) as session, session.begin():
                        row = PendingApproval(
                            id=thread_id,
                            question=request.question.strip(),
                            payload=approval,
                        )
                        session.add(row)
                        session.flush()
                        view = _approval_view(row)
                    yield _line({"type": "approval", **view})
                else:
                    values = application.get_state(config).values
                    forget(application, thread_id)
                    yield _line(_final_answer(values))
            except Exception:
                logger.exception("Request failed: %s", request.question)
                yield _line({"type": "error", "message": "Something went wrong. Nothing was changed."})

        return StreamingResponse(events(), media_type="application/x-ndjson")

    @api.post("/approvals/{approval_id}")
    def decide(approval_id: str, decision: Decision) -> dict[str, Any]:
        application = agent()
        with Session(engine) as session, session.begin():
            # The lock is the claim: it lasts until the decision is recorded, and a
            # crash or an error releases it with the slip still waiting.
            slip = session.scalar(
                select(PendingApproval)
                .where(PendingApproval.id == approval_id)
                .with_for_update(skip_locked=True)
            )
            if slip is None:
                raise HTTPException(
                    404, "This change is no longer waiting. Check Records for its result."
                )
            outcome = _applied_outcome(approval_id)
            if outcome is None and not _expired(slip.created_at):
                try:
                    values = _settle_thread(application, approval_id, decision.approved)
                    # Read even after an error: the change may have been saved.
                    outcome = _applied_outcome(approval_id) or _unapplied_outcome(values)
                except Exception:
                    logger.exception("Approval %s could not be decided", approval_id)
                    raise HTTPException(503, DECISION_UNCONFIRMED)
            session.delete(slip)
        forget(application, approval_id)
        if outcome is None:
            raise HTTPException(410, "This change expired. Ask again for an up-to-date one.")
        return outcome

    app.include_router(api)
    app.mount("/", StaticFiles(directory=BASE_DIR / "web", html=True), name="web")
    return app


configure_outcome_log()
app = create_app()
