"""Human approval tests for state-changing LangGraph actions."""

from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from database import engine
from graph import (
    AgentState,
    ERPGraphNodes,
    build_erp_graph,
    create_thread_config,
    get_interrupt_payload,
    resume_erp_graph,
    run_erp_graph,
)
from models import Invoice, Order, PurchaseOrder
from seed import create_admin_engine
from tools.proposal_tools import PendingAction, validate_pending_action

admin_engine = create_admin_engine()


class ApprovalNodes:
    """Deterministic preparation with production approval and execution nodes."""

    def __init__(self, proposal: PendingAction) -> None:
        self.proposal = proposal
        self.execute_calls = 0

    def understand_request(self, state: AgentState) -> dict[str, Any]:
        return {"request_type": "action", "error": None}

    def generate_sql(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Action requests must not enter the SQL branch")

    def check_sql(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Action requests must not enter the SQL branch")

    def execute_sql(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Action requests must not enter the SQL branch")

    def answer_query(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Action requests must not enter the query answer node")

    def verify_answer(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Action requests must not enter answer verification")

    def prepare_action(self, state: AgentState) -> dict[str, Any]:
        return {"pending_actions": [self.proposal], "error": None}

    def validate_action(self, state: AgentState) -> dict[str, Any]:
        proposal = validate_pending_action(state["pending_actions"][0])
        return {"pending_actions": [proposal], "error": None}

    def request_approval(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.request_approval(self, state)

    def execute_action(self, state: AgentState) -> dict[str, Any]:
        self.execute_calls += 1
        return ERPGraphNodes.execute_action(self, state)

    def finish_action(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.finish_action(self, state)


class BatchApprovalNodes(ApprovalNodes):
    def __init__(self, proposals: list[PendingAction]) -> None:
        self.proposals = proposals
        self.execute_calls = 0

    def prepare_action(self, state: AgentState) -> dict[str, Any]:
        return {"pending_actions": self.proposals, "error": None}

    def validate_action(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.validate_action(self, state)


def _start_action(proposal: PendingAction, thread_id: str) -> tuple[Any, Any, Any]:
    nodes = ApprovalNodes(proposal)
    graph = build_erp_graph(nodes)
    config = create_thread_config(thread_id)
    interrupted = run_erp_graph("Perform the requested action.", graph, config)
    assert get_interrupt_payload(interrupted)["tool_name"] == proposal.tool_name
    return nodes, graph, config


def _cancellation_proposal(order_id: int) -> PendingAction:
    return PendingAction(
        tool_name="cancel_order",
        arguments={"order_id": order_id},
        reason="Customer requested cancellation",
        what_will_change=f"Order {order_id} would be cancelled.",
    )


def _purchase_order_proposal(product_id: int) -> PendingAction:
    return PendingAction(
        tool_name="create_purchase_order",
        arguments={"product_id": product_id, "quantity": 20},
        reason="Inventory below threshold",
        what_will_change="A draft purchase order would be created.",
    )


def test_cancellation_approved() -> None:
    with Session(engine) as session:
        order = session.scalar(select(Order).where(Order.status == "pending"))
        assert order is not None
        order_id = order.id
        original_status = order.status
        original_reason = order.cancellation_reason

    nodes, graph, config = _start_action(
        _cancellation_proposal(order_id), "cancel-approved"
    )
    try:
        with Session(engine) as session:
            assert session.get(Order, order_id).status == original_status

        result = resume_erp_graph(graph, config, approved=True)

        with Session(engine) as session:
            cancelled = session.get(Order, order_id)
            assert cancelled is not None
            assert cancelled.status == "cancelled"
            assert cancelled.cancellation_reason == "Customer requested cancellation"
        assert nodes.execute_calls == 1
        assert result["approval_status"] == "approved"
        assert "approved and executed" in result["answer"]
    finally:
        with Session(admin_engine) as session, session.begin():
            order = session.get(Order, order_id)
            assert order is not None
            order.status = original_status
            order.cancellation_reason = original_reason


def test_cancellation_rejected() -> None:
    with Session(engine) as session:
        order = session.scalar(select(Order).where(Order.status == "pending"))
        assert order is not None
        order_id = order.id
        original_status = order.status
        original_reason = order.cancellation_reason

    nodes, graph, config = _start_action(
        _cancellation_proposal(order_id), "cancel-rejected"
    )
    result = resume_erp_graph(graph, config, approved=False)

    with Session(engine) as session:
        unchanged = session.get(Order, order_id)
        assert unchanged is not None
        assert unchanged.status == original_status
        assert unchanged.cancellation_reason == original_reason
    assert nodes.execute_calls == 0
    assert result["approval_status"] == "rejected"
    assert "No database changes" in result["answer"]


def test_purchase_order_approved() -> None:
    with Session(engine) as session:
        product_id = session.scalar(
            select(PurchaseOrder.product_id).order_by(PurchaseOrder.product_id)
        )
        before_count = session.scalar(select(func.count(PurchaseOrder.id)))
    assert product_id is not None

    nodes, graph, config = _start_action(
        _purchase_order_proposal(product_id), "purchase-approved"
    )
    result = resume_erp_graph(graph, config, approved=True)
    created_id = result["action_result"]["id"]
    try:
        with Session(engine) as session:
            assert session.scalar(select(func.count(PurchaseOrder.id))) == before_count + 1
            created = session.get(PurchaseOrder, created_id)
            assert created is not None
            assert created.quantity == 20
            assert created.reason == "Inventory below threshold"
        assert nodes.execute_calls == 1
    finally:
        with Session(admin_engine) as session, session.begin():
            created = session.get(PurchaseOrder, created_id)
            if created is not None:
                session.delete(created)


def test_purchase_order_rejected_and_database_unchanged() -> None:
    with Session(engine) as session:
        product_id = session.scalar(
            select(PurchaseOrder.product_id).order_by(PurchaseOrder.product_id)
        )
        before_ids = set(session.scalars(select(PurchaseOrder.id)))
    assert product_id is not None

    nodes, graph, config = _start_action(
        _purchase_order_proposal(product_id), "purchase-rejected"
    )
    result = resume_erp_graph(graph, config, approved=False)

    with Session(engine) as session:
        after_ids = set(session.scalars(select(PurchaseOrder.id)))
    assert after_ids == before_ids
    assert nodes.execute_calls == 0
    assert result["action_result"] is None
    assert result["approval_status"] == "rejected"


def test_approved_batch_rolls_back_all_actions_if_one_fails() -> None:
    with Session(engine) as session:
        product_id = session.scalar(select(PurchaseOrder.product_id))
        before_ids = set(session.scalars(select(PurchaseOrder.id)))
    assert product_id is not None

    proposals = [
        PendingAction(
            tool_name="create_purchase_order",
            arguments={"product_id": product_id, "quantity": 10},
            reason="Atomic batch evaluation",
            what_will_change="A draft purchase order would be created.",
        ),
        PendingAction(
            tool_name="create_purchase_order",
            arguments={"product_id": 2_000_000_000, "quantity": 10},
            reason="Atomic batch evaluation",
            what_will_change="A draft purchase order would be created.",
        ),
    ]
    nodes = BatchApprovalNodes(proposals)
    graph = build_erp_graph(nodes)
    config = create_thread_config("atomic-batch-failure")
    interrupted = run_erp_graph("Run the approved batch.", graph, config)

    assert get_interrupt_payload(interrupted)["action_count"] == 2
    result = resume_erp_graph(graph, config, approved=True)

    try:
        with Session(engine) as session:
            after_ids = set(session.scalars(select(PurchaseOrder.id)))
        assert after_ids == before_ids
        assert result["refusal_reason"] == "Product 2000000000 does not exist."
        assert "Action refused" in result["answer"]
    finally:
        with Session(admin_engine) as session, session.begin():
            for purchase_order in session.scalars(
                select(PurchaseOrder).where(PurchaseOrder.id.not_in(before_ids))
            ):
                session.delete(purchase_order)


class ToolCallingModel:
    """Answers like the Groq model: one tool call per turn, then DONE."""

    def __init__(self, calls: list[tuple[str, dict[str, Any]]]) -> None:
        self.calls = calls

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ToolCallingModel":
        return self

    def invoke(self, messages: Any) -> AIMessage:
        made = sum(len(getattr(m, "tool_calls", None) or []) for m in messages)
        if made == len(self.calls):
            return AIMessage(content="DONE")
        name, args = self.calls[made]
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call-{made}"}])


class ModelPreparedNodes(ApprovalNodes):
    """Production preparation from a fake model's tool calls."""

    def __init__(self, calls: list[tuple[str, dict[str, Any]]]) -> None:
        self.llm = ToolCallingModel(calls)
        self.execute_calls = 0

    def prepare_action(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.prepare_action(self, state)

    def validate_action(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.validate_action(self, state)


def _cancellable_order_ids(count: int) -> list[int]:
    with Session(engine) as session:
        ids = list(
            session.scalars(
                select(Order.id)
                .outerjoin(Invoice, Invoice.order_id == Order.id)
                .where(Order.status == "pending")
                .where((Invoice.id.is_(None)) | (Invoice.status != "paid"))
                .order_by(Order.id)
                .limit(count)
            )
        )
    assert len(ids) == count
    return ids


def _cancel_calls(order_ids: list[int]) -> list[tuple[str, dict[str, Any]]]:
    return [("cancel_order", {"order_id": i, "reason": "Customer changed their mind"}) for i in order_ids]


def _ask(nodes: Any, question: str) -> tuple[Any, Any, Any]:
    graph = build_erp_graph(nodes)
    config = create_thread_config(f"multi-{uuid4()}")
    return graph, config, run_erp_graph(question, graph, config)


def test_two_cancellations_in_one_request_are_one_slip_applied_together() -> None:
    first, second = _cancellable_order_ids(2)
    graph, config, state = _ask(
        ModelPreparedNodes(_cancel_calls([first, second])),
        f"Cancel order {first} and order {second}, the customer changed their mind.",
    )

    approval = get_interrupt_payload(state)
    assert [a["arguments"] for a in approval["actions"]] == [
        {"order_id": first},
        {"order_id": second},
    ]
    resume_erp_graph(graph, config, approved=True)
    with Session(engine) as session:
        assert [session.get(Order, i).status for i in (first, second)] == ["cancelled", "cancelled"]


def test_if_one_change_on_a_slip_is_refused_none_are_applied() -> None:
    first, second = _cancellable_order_ids(2)
    with Session(admin_engine) as session, session.begin():
        session.get(Order, second).status = "shipped"
    graph, config, _ = _ask(
        ModelPreparedNodes(_cancel_calls([first, second])),
        f"Cancel order {first} and order {second}.",
    )

    completed = resume_erp_graph(graph, config, approved=True)

    assert completed["refusal_reason"] == f"Order {second} is shipped and cannot be cancelled."
    with Session(engine) as session:
        assert session.get(Order, first).status == "pending"


def test_a_named_order_the_model_left_out_stops_the_whole_slip() -> None:
    first, second = _cancellable_order_ids(2)
    _, _, state = _ask(
        ModelPreparedNodes(_cancel_calls([first])),
        f"Cancel order {first} and order {second}.",
    )

    assert get_interrupt_payload(state) is None
    assert state["pending_actions"] == []
    assert state["refusal_reason"] == (
        f"Your request also mentions order {second}, which I couldn't prepare a change "
        "for, so I haven't prepared any. Ask for each change separately, or rephrase "
        "the request."
    )


def test_different_kinds_of_change_in_one_request_are_refused() -> None:
    (order_id,) = _cancellable_order_ids(1)
    _, _, state = _ask(
        ModelPreparedNodes(
            _cancel_calls([order_id])
            + [("create_purchase_order", {"product_id": 7, "quantity": 5, "reason": "Restock"})]
        ),
        f"Cancel order {order_id} and order 5 units of product 7.",
    )

    assert get_interrupt_payload(state) is None
    assert state["refusal_reason"] == (
        "I can prepare one kind of change at a time. Ask for each kind separately."
    )
