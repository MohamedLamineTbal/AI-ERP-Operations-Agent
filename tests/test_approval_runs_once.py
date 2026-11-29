"""An approved change runs exactly once, whatever fails while it is being decided."""

from typing import Any, Callable, Iterator, Optional
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

import api as api_module
import graph as graph_module
from api import APPROVAL_TTL, create_app
from database import create_checkpointer, engine
from graph import build_erp_graph, create_thread_config, resume_erp_graph, run_erp_graph
from models import PendingApproval, Product, PurchaseOrder
from seed import create_admin_engine
from test_api import ACCESS_KEY, PurchaseOrderNodes, _events

admin_engine = create_admin_engine()


class FailingSaves:
    """Breaks one chosen checkpoint save, or every save once a condition holds."""

    def __init__(self, saver: Any) -> None:
        self.calls = 0
        self.fail_at: Optional[int] = None
        self.fail_when: Callable[[], bool] = lambda: False
        for name in ("put", "put_writes"):
            setattr(saver, name, self._wrap(getattr(saver, name)))

    def _wrap(self, save: Callable[..., Any]) -> Callable[..., Any]:
        def guarded(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            if self.calls == self.fail_at or self.fail_when():
                raise ConnectionError("the database connection dropped")
            return save(*args, **kwargs)

        return guarded

    def arm(self, fail_at: Optional[int]) -> None:
        self.calls, self.fail_at = 0, fail_at

    def heal(self) -> None:
        self.fail_at, self.fail_when = None, lambda: False


@pytest.fixture(params=["memory", "postgres"])
def saver(request: pytest.FixtureRequest) -> Iterator[Any]:
    if request.param == "memory":
        yield InMemorySaver()
        return
    checkpointer = create_checkpointer()
    yield checkpointer
    checkpointer.conn.close()


def _product_id() -> int:
    with Session(engine) as session:
        return session.scalar(select(Product.id).order_by(Product.id))


def _orders() -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count(PurchaseOrder.id)))


def _login(graph: Any) -> TestClient:
    app = create_app(graph, access_key=ACCESS_KEY, allowed_hosts=["testserver"])
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post("/api/session", json={"key": ACCESS_KEY}).status_code == 200
    return client


def _slip(saver: Any) -> tuple[TestClient, str]:
    client = _login(build_erp_graph(PurchaseOrderNodes(_product_id()), checkpointer=saver))
    return client, _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]["id"]


def _decide(client: TestClient, slip_id: str, approved: bool) -> Any:
    return client.post(f"/api/approvals/{slip_id}", json={"approved": approved})


def _age(slip_id: str) -> None:
    with Session(admin_engine) as session, session.begin():
        session.get(PendingApproval, slip_id).created_at -= APPROVAL_TTL


@pytest.mark.parametrize("retry", ["approve", "reject", "approve after expiry"])
def test_a_retry_after_the_change_was_saved_reports_it_and_does_not_repeat_it(
    saver: Any, retry: str
) -> None:
    saves = FailingSaves(saver)
    client, slip_id = _slip(saver)
    before = _orders()
    saves.fail_when = lambda: _orders() > before
    _decide(client, slip_id, True)
    saves.heal()
    assert _orders() == before + 1
    if retry == "approve after expiry":
        with Session(admin_engine) as session, session.begin():
            row = session.get(PendingApproval, slip_id)
            if row is not None:
                row.created_at -= APPROVAL_TTL
        assert not any(item["expired"] for item in client.get("/api/approvals").json())

    second = _decide(client, slip_id, retry != "reject")

    assert _orders() == before + 1
    if second.status_code != 404:
        outcome = second.json()
        assert (outcome["status"], outcome["applied"]) == ("approved", True)
        assert outcome["results"][0]["quantity"] == 3


@pytest.mark.parametrize("first, second", [(True, True), (True, False), (False, True), (False, False)])
def test_the_answer_always_matches_the_database_whichever_save_fails(
    saver: Any, first: bool, second: bool
) -> None:
    saves = FailingSaves(saver)
    for fail_at in range(1, 40):
        client, slip_id = _slip(saver)
        before = _orders()
        saves.arm(fail_at)
        answer = _decide(client, slip_id, first)
        survived = saves.calls < fail_at
        saves.heal()
        if answer.status_code != 200:
            answer = _decide(client, slip_id, second)
        created = _orders() - before
        context = f"save {fail_at}: {answer.status_code} {answer.text}"
        assert answer.status_code == 200, context
        assert created <= 1, context
        assert answer.json()["applied"] is (created == 1), context
        assert not (created and answer.json()["status"] == "rejected"), context
        if not first and not second:
            assert created == 0, context
        assert client.get("/api/approvals").json() == [], context
        if survived:
            return
    raise AssertionError("The decision never ran without a failing save.")


def test_rejecting_after_an_approval_that_never_ran_changes_nothing(
    saver: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, slip_id = _slip(saver)
    before = _orders()

    def crash(*_: Any, **__: Any) -> None:
        raise ConnectionError("before anything ran")

    with monkeypatch.context() as patch:
        patch.setattr(api_module, "resume_erp_graph", crash)
        assert _decide(client, slip_id, True).status_code == 503
    assert _decide(client, slip_id, False).json()["status"] == "rejected"
    assert _orders() == before


def test_a_slip_keeps_waiting_while_the_assistant_cannot_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, slip_id = _slip(InMemorySaver())

    def unavailable(**_: Any) -> None:
        raise RuntimeError("no model")

    monkeypatch.setattr(api_module, "build_erp_graph", unavailable)
    assert _decide(_login(None), slip_id, True).status_code == 503

    assert [item["id"] for item in client.get("/api/approvals").json()] == [slip_id]
    assert _decide(client, slip_id, True).json()["applied"] is True


def test_a_commit_whose_outcome_was_unclear_is_reported_as_it_really_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, slip_id = _slip(InMemorySaver())
    before = _orders()

    class CommitReplyLost(Session):
        def __exit__(self, *args: Any) -> None:
            super().__exit__(*args)
            if not args[0]:
                raise ConnectionError("connection lost while committing")

    monkeypatch.setattr(graph_module, "Session", CommitReplyLost)
    outcome = _decide(client, slip_id, True).json()

    assert _orders() == before + 1
    assert outcome["applied"] is True


def test_a_change_that_cannot_be_cleaned_up_is_still_reported_as_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saver = InMemorySaver()
    client, slip_id = _slip(saver)

    def broken(_: str) -> None:
        raise ConnectionError("cannot delete checkpoints")

    monkeypatch.setattr(saver, "delete_thread", broken)

    assert _decide(client, slip_id, True).json()["applied"] is True


def test_two_executions_of_one_thread_apply_its_change_once() -> None:
    product_id, config = _product_id(), create_thread_config(str(uuid4()))
    graphs = [build_erp_graph(PurchaseOrderNodes(product_id)) for _ in range(2)]
    for graph in graphs:
        run_erp_graph("Order 3.", graph, config)
    before = _orders()

    for graph in graphs:
        resume_erp_graph(graph, config, approved=True)

    assert _orders() == before + 1


def test_a_refused_change_leaves_no_record_of_being_applied() -> None:
    client, slip_id = _slip(InMemorySaver())
    with Session(admin_engine) as session, session.begin():
        session.get(Product, _product_id()).unit_cost += 1

    assert _decide(client, slip_id, True).json()["applied"] is False

    with admin_engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM applied_changes")) == 0


@pytest.mark.parametrize("retry, created", [(True, 1), (False, 0)])
def test_an_approval_recorded_but_not_run_follows_the_retry(
    saver: Any, retry: bool, created: int
) -> None:
    graph = build_erp_graph(PurchaseOrderNodes(_product_id()), checkpointer=saver)
    client = _login(graph)
    slip_id = _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]["id"]
    before = _orders()
    graph.invoke(
        Command(resume="approved"),
        config=create_thread_config(slip_id),
        interrupt_before=["execute_action"],
    )

    outcome = _decide(client, slip_id, retry).json()

    assert outcome["status"] == ("approved" if retry else "rejected")
    assert outcome["applied"] is retry
    assert _orders() == before + created


def test_approving_after_a_recorded_rejection_changes_nothing(saver: Any) -> None:
    graph = build_erp_graph(PurchaseOrderNodes(_product_id()), checkpointer=saver)
    client = _login(graph)
    slip_id = _events(client.post("/api/ask", json={"question": "Order 3."}))[-1]["id"]
    before = _orders()
    resume_erp_graph(graph, create_thread_config(slip_id), approved=False)

    outcome = _decide(client, slip_id, True).json()

    assert (outcome["status"], outcome["applied"]) == ("rejected", False)
    assert _orders() == before
