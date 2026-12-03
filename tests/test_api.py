"""HTTP API tests: streamed answers, approvals, and records."""

import json
import threading
from typing import Any, Callable, Iterator

import pytest

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.serde.event_hooks import register_serde_event_listener
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

import api as api_module
import graph as graph_module
from api import APPROVAL_TTL, CHANGE_FAILED, QUERY_FAILED, create_app
from database import create_checkpointer, engine
from graph import AgentState, ERPGraphNodes, build_erp_graph, create_thread_config
from models import PendingApproval, Product, PurchaseOrder
from seed import create_admin_engine
from tools.proposal_tools import PendingAction

admin_engine = create_admin_engine()


class QueryNodes:
    def __init__(self, execute_error: Any = None) -> None:
        self.execute_error = execute_error

    def understand_request(self, state: AgentState) -> dict[str, Any]:
        return {"request_type": "query", "error": None}

    def generate_sql(self, state: AgentState) -> dict[str, Any]:
        return {"generated_sql": "SELECT name FROM products", "error": None}

    def check_sql(self, state: AgentState) -> dict[str, Any]:
        return {"error": None}

    def execute_sql(self, state: AgentState) -> dict[str, Any]:
        if self.execute_error:
            return {"error": self.execute_error, "retry_count": state.get("retry_count", 0) + 1}
        return {"sql_result": [{"name": "LED Desk Lamp"}], "error": None}

    def answer_query(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.answer_query(self, state) if state.get("error") else {
            "answer": "The LED Desk Lamp.",
            "messages": [AIMessage(content="The LED Desk Lamp.")],
            "error": None,
        }

    def verify_answer(self, state: AgentState) -> dict[str, Any]:
        return {"verification": "passed"}

    def prepare_action(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Questions must not prepare actions")

    def validate_action(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Questions must not prepare actions")

    def request_approval(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Questions must not prepare actions")

    def execute_action(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Questions must not prepare actions")

    def finish_action(self, state: AgentState) -> dict[str, Any]:
        raise AssertionError("Questions must not prepare actions")


class PurchaseOrderNodes(QueryNodes):
    """Deterministic proposal; production validation, approval, and execution."""

    def __init__(self, product_id: int) -> None:
        super().__init__()
        self.product_id = product_id

    def understand_request(self, state: AgentState) -> dict[str, Any]:
        return {"request_type": "action", "error": None}

    def prepare_action(self, state: AgentState) -> dict[str, Any]:
        proposal = PendingAction(
            tool_name="create_purchase_order",
            arguments={"product_id": self.product_id, "quantity": 3},
            reason="API approval test",
            what_will_change="A draft purchase order would be created.",
        )
        return {"pending_actions": [proposal], "error": None}

    def validate_action(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.validate_action(self, state)

    def request_approval(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.request_approval(self, state)

    def execute_action(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.execute_action(self, state)

    def finish_action(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.finish_action(self, state)


ACCESS_KEY = "test-access-key"


def _anonymous_client(nodes: Any) -> TestClient:
    app = create_app(
        build_erp_graph(nodes), access_key=ACCESS_KEY, allowed_hosts=["testserver"]
    )
    return TestClient(app)


def _client(nodes: Any) -> TestClient:
    client = _anonymous_client(nodes)
    assert client.post("/api/session", json={"key": ACCESS_KEY}).status_code == 200
    return client


def _events(response: Any) -> list[dict[str, Any]]:
    return [json.loads(line) for line in response.text.splitlines() if line]


def _first_product() -> Product:
    with Session(engine) as session:
        product = session.scalar(select(Product).order_by(Product.id))
    assert product is not None
    return product


def test_question_streams_progress_then_a_checked_answer() -> None:
    events = _events(_client(QueryNodes()).post("/api/ask", json={"question": "Lowest stock?"}))

    assert [e["label"] for e in events if e["type"] == "step"] == [
        "Understanding the request",
        "Looking up the data",
        "Writing the answer",
        "Checking the answer",
    ]
    assert events[-1] == {
        "type": "answer",
        "answer": "The LED Desk Lamp.",
        "verified": True,
        "rows": [{"name": "LED Desk Lamp"}],
        "truncated": False,
    }


class TruncatedQueryNodes(QueryNodes):
    def execute_sql(self, state: AgentState) -> dict[str, Any]:
        return {"sql_result": [{"name": "LED Desk Lamp"}], "sql_truncated": True, "error": None}


def test_a_cut_off_result_is_flagged_to_the_browser() -> None:
    events = _events(_client(TruncatedQueryNodes()).post("/api/ask", json={"question": "All?"}))

    assert events[-1]["truncated"] is True


def test_failed_question_does_not_expose_internal_errors() -> None:
    nodes = QueryNodes(execute_error='column "revenue" does not exist')
    events = _events(_client(nodes).post("/api/ask", json={"question": "Revenue?"}))

    assert events[-1]["answer"] == QUERY_FAILED
    assert "revenue" not in json.dumps(events[-1])


class UnclassifiedNodes(QueryNodes):
    def understand_request(self, state: AgentState) -> dict[str, Any]:
        return {"error": "Request classification failed: model unavailable"}


def test_request_that_could_not_be_classified_is_not_called_a_change() -> None:
    events = _events(_client(UnclassifiedNodes()).post("/api/ask", json={"question": "Hi"}))

    assert events[-1]["answer"] == QUERY_FAILED


def test_change_waits_for_approval_and_is_applied_with_its_cost() -> None:
    product = _first_product()
    client = _client(PurchaseOrderNodes(product.id))
    approval = _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]

    assert approval["type"] == "approval"
    assert approval["approval"]["total_cost"] == str(product.unit_cost * 3)
    assert [item["id"] for item in client.get("/api/approvals").json()] == [approval["id"]]

    decision = client.post(f"/api/approvals/{approval['id']}", json={"approved": True}).json()
    created_id = decision["results"][0]["id"]
    try:
        assert decision["applied"] is True
        assert client.get("/api/approvals").json() == []
        with Session(engine) as session:
            created = session.get(PurchaseOrder, created_id)
            assert created is not None
            assert (created.quantity, created.unit_cost) == (3, product.unit_cost)
    finally:
        with Session(admin_engine) as session, session.begin():
            session.delete(session.get(PurchaseOrder, created_id))


def test_rejected_change_is_not_applied() -> None:
    client = _client(PurchaseOrderNodes(_first_product().id))
    with Session(engine) as session:
        before = session.scalar(select(func.count(PurchaseOrder.id)))
    approval = _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]

    decision = client.post(f"/api/approvals/{approval['id']}", json={"approved": False}).json()

    assert decision == {"status": "rejected", "applied": False, "results": []}
    with Session(engine) as session:
        assert session.scalar(select(func.count(PurchaseOrder.id))) == before


def test_deciding_an_unknown_approval_is_not_found() -> None:
    response = _client(QueryNodes()).post("/api/approvals/missing", json={"approved": True})

    assert response.status_code == 404


def test_records_cover_every_table() -> None:
    records = _client(QueryNodes()).get("/api/records").json()

    assert set(records) == {"customers", "products", "orders", "invoices", "purchaseOrders"}
    assert all(records[name] for name in records)
    assert records["orders"][0]["items"]
    assert "cost" in records["products"][0]


def test_every_api_route_requires_the_access_key() -> None:
    client = _anonymous_client(QueryNodes())

    assert client.get("/api/records").status_code == 401
    assert client.get("/api/approvals").status_code == 401
    assert client.get("/api/session").status_code == 401
    assert client.post("/api/ask", json={"question": "Lowest stock?"}).status_code == 401
    assert client.post("/api/approvals/any", json={"approved": True}).status_code == 401


def test_a_wrong_access_key_does_not_open_a_session() -> None:
    client = _anonymous_client(QueryNodes())

    assert client.post("/api/session", json={"key": "guess"}).status_code == 401
    assert client.get("/api/records").status_code == 401


def test_requests_for_another_host_are_refused() -> None:
    client = _client(QueryNodes())

    assert client.get("/api/records", headers={"Host": "evil.example.com"}).status_code == 400


def test_the_app_will_not_start_without_an_access_key() -> None:
    with pytest.raises(RuntimeError, match="ERP_ACCESS_KEY"):
        create_app(build_erp_graph(QueryNodes()), access_key="")


@pytest.mark.parametrize("stock, low", [(9, True), (10, True), (11, False)])
def test_records_mark_products_at_their_threshold_as_low(stock: int, low: bool) -> None:
    product_id = _first_product().id
    with Session(admin_engine) as session, session.begin():
        product = session.get(Product, product_id)
        product.stock_quantity, product.reorder_threshold = stock, 10

    products = _client(QueryNodes()).get("/api/records").json()["products"]

    assert next(p for p in products if p["id"] == product_id)["low"] is low


@pytest.fixture
def postgres_client() -> Iterator[Callable[[Any], TestClient]]:
    """Clients whose graphs keep checkpoints in PostgreSQL, like the real server."""
    savers = []

    def make(nodes: Any) -> TestClient:
        savers.append(create_checkpointer())
        graph = build_erp_graph(nodes, checkpointer=savers[-1])
        client = TestClient(
            create_app(graph, access_key=ACCESS_KEY, allowed_hosts=["testserver"])
        )
        assert client.post("/api/session", json={"key": ACCESS_KEY}).status_code == 200
        return client

    yield make
    for saver in savers:
        saver.conn.close()


def _checkpointed_threads(thread_ids: list[str]) -> int:
    with admin_engine.connect() as connection:
        return connection.scalar(
            text("SELECT count(*) FROM checkpoints WHERE thread_id = ANY(:ids)"),
            {"ids": thread_ids},
        )


def test_a_change_prepared_by_one_server_can_be_approved_by_another(
    postgres_client: Callable[[Any], TestClient],
) -> None:
    product = _first_product()
    approval = _events(
        postgres_client(PurchaseOrderNodes(product.id)).post(
            "/api/ask", json={"question": "Order 3."}
        )
    )[-1]

    restarted = postgres_client(PurchaseOrderNodes(product.id))
    assert [item["id"] for item in restarted.get("/api/approvals").json()] == [approval["id"]]
    decision = restarted.post(f"/api/approvals/{approval['id']}", json={"approved": True}).json()

    assert decision["applied"] is True
    with Session(engine) as session:
        assert session.get(PurchaseOrder, decision["results"][0]["id"]).quantity == 3
    assert _checkpointed_threads([approval["id"]]) == 0


def test_an_expired_change_is_refused_and_shown_as_expired() -> None:
    client = _client(PurchaseOrderNodes(_first_product().id))
    approval = _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]
    assert approval["expired"] is False
    with Session(admin_engine) as session, session.begin():
        session.get(PendingApproval, approval["id"]).created_at -= APPROVAL_TTL
    with Session(engine) as session:
        before = session.scalar(select(func.count(PurchaseOrder.id)))

    assert client.get("/api/approvals").json()[0]["expired"] is True
    response = client.post(f"/api/approvals/{approval['id']}", json={"approved": True})

    assert response.status_code == 410
    assert client.get("/api/approvals").json() == []
    with Session(engine) as session:
        assert session.scalar(select(func.count(PurchaseOrder.id))) == before


def test_a_purchase_order_is_not_created_if_its_cost_changed_since_approval() -> None:
    product = _first_product()
    client = _client(PurchaseOrderNodes(product.id))
    approval = _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]
    with Session(admin_engine) as session, session.begin():
        session.get(Product, product.id).unit_cost = product.unit_cost + 1
    with Session(engine) as session:
        before = session.scalar(select(func.count(PurchaseOrder.id)))

    decision = client.post(f"/api/approvals/{approval['id']}", json={"approved": True}).json()

    assert decision["applied"] is False
    assert f"changed from {product.unit_cost} to {product.unit_cost + 1}" in decision["reason"]
    with Session(engine) as session:
        assert session.scalar(select(func.count(PurchaseOrder.id))) == before


def test_finished_runs_leave_no_checkpoints_behind(
    postgres_client: Callable[[Any], TestClient],
) -> None:
    client = postgres_client(QueryNodes())
    for _ in range(5):
        client.post("/api/ask", json={"question": "How many customers?"})
    with admin_engine.connect() as connection:
        threads = list(connection.scalars(text("SELECT DISTINCT thread_id FROM checkpoints")))

    assert threads == []


def test_an_internal_failure_is_reported_without_its_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(**_: Any) -> None:
        raise RuntimeError("connection to db-internal:5432 failed: password=hunter2")

    monkeypatch.setattr(graph_module, "create_purchase_order", broken)
    client = _client(PurchaseOrderNodes(_first_product().id))
    approval = _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]

    response = client.post(f"/api/approvals/{approval['id']}", json={"approved": True})

    assert response.json() == {
        "status": "approved",
        "applied": False,
        "results": [],
        "reason": CHANGE_FAILED,
    }
    assert "hunter2" not in response.text and "db-internal" not in response.text


def test_a_change_that_could_not_be_resumed_keeps_waiting_and_can_be_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(PurchaseOrderNodes(_first_product().id))
    approval = _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]
    real_resume = api_module.resume_erp_graph
    calls = []

    def flaky_resume(*args: Any) -> Any:
        calls.append(args)
        if len(calls) == 1:
            raise ConnectionError("database restarting")
        return real_resume(*args)

    monkeypatch.setattr(api_module, "resume_erp_graph", flaky_resume)

    first = client.post(f"/api/approvals/{approval['id']}", json={"approved": True})
    assert first.status_code == 503
    assert "restarting" not in first.text
    assert [item["id"] for item in client.get("/api/approvals").json()] == [approval["id"]]

    second = client.post(f"/api/approvals/{approval['id']}", json={"approved": True}).json()
    assert second["applied"] is True


def test_two_simultaneous_approvals_of_one_change_apply_it_once() -> None:
    client = _client(PurchaseOrderNodes(_first_product().id))
    approval = _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]
    with Session(engine) as session:
        before = session.scalar(select(func.count(PurchaseOrder.id)))
    start = threading.Barrier(2)
    statuses = []

    def approve() -> None:
        start.wait()
        response = client.post(f"/api/approvals/{approval['id']}", json={"approved": True})
        statuses.append(response.status_code)

    clicks = [threading.Thread(target=approve) for _ in range(2)]
    for click in clicks:
        click.start()
    for click in clicks:
        click.join(timeout=30)

    assert sorted(statuses) == [200, 404]
    with Session(engine) as session:
        assert session.scalar(select(func.count(PurchaseOrder.id))) == before + 1


class RefusedRequestNodes(QueryNodes):
    def understand_request(self, state: AgentState) -> dict[str, Any]:
        return {"request_type": "action", "error": None}

    def prepare_action(self, state: AgentState) -> dict[str, Any]:
        return {
            "pending_actions": [],
            "error": "Action preparation failed: details",
            "refusal_reason": "I can prepare one kind of change at a time.",
        }

    def validate_action(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.validate_action(self, state)

    def finish_action(self, state: AgentState) -> dict[str, Any]:
        return ERPGraphNodes.finish_action(self, state)


def test_a_request_that_cannot_be_prepared_says_why() -> None:
    answer = _events(_client(RefusedRequestNodes()).post("/api/ask", json={"question": "x y z"}))[-1]

    assert answer["answer"] == "I can prepare one kind of change at a time."


def test_a_saved_slip_loads_in_another_server_only_from_listed_types(
    postgres_client: Callable[[Any], TestClient],
) -> None:
    product_id = _first_product().id
    approval = _events(
        postgres_client(PurchaseOrderNodes(product_id)).post(
            "/api/ask", json={"question": "Order 3."}
        )
    )[-1]
    restarted = build_erp_graph(PurchaseOrderNodes(product_id), checkpointer=create_checkpointer())

    # Events, not the log: LangGraph logs each unlisted type once per process.
    events: list[Any] = []
    stop_listening = register_serde_event_listener(events.append)
    try:
        loaded = restarted.get_state(create_thread_config(approval["id"])).values
    finally:
        stop_listening()
        restarted.checkpointer.conn.close()

    assert all(isinstance(p, PendingAction) for p in loaded["pending_actions"])
    assert [e for e in events if e["kind"].startswith("msgpack_")] == []
