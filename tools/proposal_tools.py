"""Non-executing LangChain tools that describe pending ERP actions."""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import Field

from tools.action_tools import (
    ActionInput,
    CancelOrderInput,
    CreatePurchaseOrderInput,
    MarkInvoiceReminderSentInput,
    UpdateOrderStatusInput,
)


class PendingAction(ActionInput):
    """Structured description of a proposed, not-yet-executed action."""

    tool_name: str
    arguments: dict[str, Any]
    reason: str = Field(min_length=3, max_length=500)
    what_will_change: str


class ProposeUpdateOrderStatusInput(UpdateOrderStatusInput):
    reason: str = Field(min_length=3, max_length=500)


class ProposeInvoiceReminderInput(MarkInvoiceReminderSentInput):
    reason: str = Field(min_length=3, max_length=500)


def _create_purchase_order_proposal(
    product_id: int, quantity: int, reason: str
) -> str:
    action = CreatePurchaseOrderInput(
        product_id=product_id, quantity=quantity, reason=reason
    )
    return PendingAction(
        tool_name="create_purchase_order",
        arguments={"product_id": action.product_id, "quantity": action.quantity},
        reason=action.reason,
        what_will_change=(
            "A new draft purchase_orders row would be created for "
            f"product {action.product_id} with quantity {action.quantity}."
        ),
    ).model_dump_json()


def _cancel_order_proposal(order_id: int, reason: str) -> str:
    action = CancelOrderInput(order_id=order_id, reason=reason)
    return PendingAction(
        tool_name="cancel_order",
        arguments={"order_id": action.order_id},
        reason=action.reason,
        what_will_change=(
            f"Order {action.order_id} would be set to cancelled and its "
            "cancellation reason would be recorded. Its invoice, unless already "
            "cancelled, would be cancelled too; if the invoice is paid, the "
            "cancellation is refused."
        ),
    ).model_dump_json()


def _update_order_status_proposal(
    order_id: int, new_status: str, reason: str
) -> str:
    action = ProposeUpdateOrderStatusInput(
        order_id=order_id, new_status=new_status, reason=reason
    )
    return PendingAction(
        tool_name="update_order_status",
        arguments={"order_id": action.order_id, "new_status": action.new_status},
        reason=action.reason,
        what_will_change=(
            f"Order {action.order_id} would have its status changed to "
            f"{action.new_status}."
        ),
    ).model_dump_json()


def _mark_invoice_reminder_sent_proposal(invoice_id: int, reason: str) -> str:
    action = ProposeInvoiceReminderInput(invoice_id=invoice_id, reason=reason)
    return PendingAction(
        tool_name="mark_invoice_reminder_sent",
        arguments={"invoice_id": action.invoice_id},
        reason=action.reason,
        what_will_change=(
            f"Invoice {action.invoice_id} would have reminder_sent_at set to "
            "the approval-time timestamp."
        ),
    ).model_dump_json()


def get_action_proposal_tools() -> list[BaseTool]:
    """Return proposal-only tools; none of them performs a database write."""
    return [
        StructuredTool.from_function(
            func=_create_purchase_order_proposal,
            name="create_purchase_order",
            description=(
                "PROPOSAL ONLY: prepare a pending request to create a draft "
                "purchase order. This tool never writes to the database."
            ),
            args_schema=CreatePurchaseOrderInput,
        ),
        StructuredTool.from_function(
            func=_cancel_order_proposal,
            name="cancel_order",
            description=(
                "PROPOSAL ONLY: prepare a pending order cancellation with a "
                "reason. This tool never writes to the database."
            ),
            args_schema=CancelOrderInput,
        ),
        StructuredTool.from_function(
            func=_update_order_status_proposal,
            name="update_order_status",
            description=(
                "PROPOSAL ONLY: prepare a pending order-status change. Include "
                "a concise reason. This tool never writes to the database."
            ),
            args_schema=ProposeUpdateOrderStatusInput,
        ),
        StructuredTool.from_function(
            func=_mark_invoice_reminder_sent_proposal,
            name="mark_invoice_reminder_sent",
            description=(
                "PROPOSAL ONLY: prepare a pending request to mark an invoice "
                "reminder as sent. This tool never writes to the database."
            ),
            args_schema=ProposeInvoiceReminderInput,
        ),
    ]


ACTION_PROPOSAL_TOOL_NAMES = {
    "create_purchase_order",
    "cancel_order",
    "update_order_status",
    "mark_invoice_reminder_sent",
}


ACTION_PREPARATION_PROMPT = """Call one ERP action proposal tool for each record
the user asks to change, one call at a time: a request about two orders needs two
calls. Extract identifiers and quantities exactly as written by the user and
provide a concise reason. The available tools only construct a pending proposal;
they never modify the database. After each proposal is recorded, call the tool for
the next record, or reply with the single word DONE once every requested change
has a proposal."""

MAX_ACTIONS_PER_REQUEST = 10

# A record the request names, such as "order 4" or "orders 4, 5 and 6".
_NAMED_RECORDS = re.compile(
    r"\b(?P<kind>order|invoice|product)s?\s*#?\s*"
    r"(?P<ids>\d+(?!\d|\s*units?\b)(?:\s*(?:,|and|&)\s*#?\s*\d+(?!\d|\s*units?\b))*)",
    re.IGNORECASE,
)
_RECORD_ARGUMENT = {"order": "order_id", "invoice": "invoice_id", "product": "product_id"}


_NEGATION = re.compile(r"\b(?:not|never|no|without)\b|n't\b", re.IGNORECASE)


def mentions_negation(text: str) -> bool:
    """Whether a request says not to do something; shortcuts must not guess then."""
    return bool(_NEGATION.search(text))


class ActionRequestError(ValueError):
    """A request that can't be prepared as asked; the message is for the user."""


def create_pending_action(
    tool_name: str, arguments: dict[str, Any], tools: list[BaseTool]
) -> PendingAction:
    """Invoke one proposal-only tool and validate its typed result."""
    matching_tool = next((tool for tool in tools if tool.name == tool_name), None)
    if matching_tool is None:
        raise ValueError(f"Unknown proposed action tool: {tool_name}")
    result = matching_tool.invoke(arguments)
    return validate_pending_action(parse_pending_action(result))


def _fallback_action_proposals(question: str, tools: list[BaseTool]) -> list[PendingAction]:
    """Parse the two common action forms when the model's tool call is unusable."""
    if mentions_negation(question):
        raise ActionRequestError(
            "Your request says not to do something, so I haven't prepared a change. "
            "If you do want a change, say what should happen."
        )
    proposals = [
        create_pending_action(
            "cancel_order",
            {
                "order_id": int(match.group("order_id")),
                "reason": "User requested order cancellation",
            },
            tools,
        )
        for match in re.finditer(
            r"\bcancel\s+(?:the\s+)?order\s*#?\s*(?P<order_id>\d+)\b",
            question,
            re.IGNORECASE,
        )
    ]
    proposals += [
        create_pending_action(
            "create_purchase_order",
            {
                "product_id": int(match.group("product_id")),
                "quantity": int(match.group("quantity")),
                "reason": "User requested inventory replenishment",
            },
            tools,
        )
        for match in re.finditer(
            r"\bcreate\s+(?:a\s+)?purchase\s+order\s+for\s+"
            r"(?P<quantity>\d+)\s+units?\s+(?:of\s+)?product\s*#?\s*"
            r"(?P<product_id>\d+)\b",
            question,
            re.IGNORECASE,
        )
    ]
    if not proposals:
        raise ValueError(
            "The model did not produce a valid action proposal, and the request "
            "did not contain a recognizable supported action with its required IDs."
        )
    return proposals


def _named_record_ids(question: str, kind: str) -> set[int]:
    return {
        int(record_id)
        for match in _NAMED_RECORDS.finditer(question)
        if match.group("kind").lower() == kind
        for record_id in re.findall(r"\d+", match.group("ids"))
    }


def _check_covers_request(question: str, proposals: list[PendingAction]) -> None:
    """Refuse a slip that would silently leave out part of what was asked."""
    if len({proposal.tool_name for proposal in proposals}) > 1:
        raise ActionRequestError(
            "I can prepare one kind of change at a time. Ask for each kind separately."
        )
    if len(proposals) > MAX_ACTIONS_PER_REQUEST:
        raise ActionRequestError(
            f"That's more than {MAX_ACTIONS_PER_REQUEST} changes. Ask for at most "
            f"{MAX_ACTIONS_PER_REQUEST} at a time."
        )
    missing = [
        f"{kind} {record_id}"
        for kind, argument in _RECORD_ARGUMENT.items()
        for record_id in sorted(
            _named_record_ids(question, kind)
            - {p.arguments[argument] for p in proposals if argument in p.arguments}
        )
    ]
    if missing:
        # Also refuses a record named only as context ("because product 7 is
        # late"): asking to rephrase is better than silently dropping a change.
        raise ActionRequestError(
            f"Your request also mentions {', '.join(missing)}, which I couldn't "
            "prepare a change for, so I haven't prepared any. Ask for each change "
            "separately, or rephrase the request."
        )


def model_error_code(error: Exception) -> str | None:
    """The provider's code from an OpenAI-style error body, if it sent one."""
    body = getattr(error, "body", None)
    details = body.get("error") if isinstance(body, dict) else None
    return details.get("code") if isinstance(details, dict) else None


def _declined_tool_call(error: Exception) -> bool:
    # With a tool call required, Groq rejects a prose answer as a 400 whose
    # OpenAI-style body has code "tool_use_failed"; that's a bad answer, not an outage.
    return model_error_code(error) == "tool_use_failed"


def _model_proposals(question: str, llm: Any, tools: list[BaseTool]) -> list[PendingAction]:
    # One call per turn: the Groq model returns a single tool call even when
    # parallel calls are allowed, so each proposal is fed back for the next.
    messages: list[Any] = [
        SystemMessage(content=ACTION_PREPARATION_PROMPT),
        HumanMessage(content=question),
    ]
    first = llm.bind_tools(tools, tool_choice="required")
    following = llm.bind_tools(tools)
    proposals: list[PendingAction] = []
    for turn in range(MAX_ACTIONS_PER_REQUEST + 1):
        try:
            response = (first if turn == 0 else following).invoke(messages)
        except Exception as error:
            if _declined_tool_call(error):
                raise ValueError("The model answered without a tool call.") from error
            raise
        tool_calls = getattr(response, "tool_calls", [])
        if not tool_calls:
            break
        messages.append(response)
        for call in tool_calls:
            proposals.append(create_pending_action(call["name"], call["args"], tools))
            messages.append(ToolMessage(content="Proposal recorded.", tool_call_id=call["id"]))
    if not proposals:
        raise ValueError("The model produced no action tool call.")
    return proposals


def prepare_action_proposals(question: str, llm: Any) -> list[PendingAction]:
    """Create validated proposals, one per record asked about, without executing.

    Raises ActionRequestError, with a message for the user, rather than return
    a slip that leaves out part of the request.
    """
    tools = get_action_proposal_tools()
    try:
        proposals = _model_proposals(question, llm, tools)
    except ValueError:
        # Only a malformed answer (no tool call, or arguments that fail
        # validation). Rate limits, timeouts and auth errors propagate.
        proposals = _fallback_action_proposals(question, tools)
    unique = list(
        {(p.tool_name, json.dumps(p.arguments, sort_keys=True)): p for p in proposals}.values()
    )
    _check_covers_request(question, unique)
    return unique


def parse_pending_action(value: Any) -> PendingAction:
    """Parse a proposal tool result into its structured representation."""
    if isinstance(value, PendingAction):
        return value
    if isinstance(value, str):
        return PendingAction.model_validate_json(value)
    return PendingAction.model_validate(value)


def validate_pending_action(action: PendingAction) -> PendingAction:
    """Revalidate a proposal against the target action's exact input model."""
    values = {**action.arguments, "reason": action.reason}

    if action.tool_name == "create_purchase_order":
        CreatePurchaseOrderInput.model_validate(values)
    elif action.tool_name == "cancel_order":
        CancelOrderInput.model_validate(values)
    elif action.tool_name == "update_order_status":
        UpdateOrderStatusInput.model_validate(action.arguments)
    elif action.tool_name == "mark_invoice_reminder_sent":
        MarkInvoiceReminderSentInput.model_validate(action.arguments)
    else:
        raise ValueError(f"Unknown proposed action tool: {action.tool_name}")

    return action


def format_pending_action(action: PendingAction) -> str:
    """Render a pending action for the terminal without implying execution."""
    lines = ["Pending action:", action.tool_name]
    lines.extend(f"{name}: {value}" for name, value in action.arguments.items())
    lines.append(f"reason: {action.reason}")
    lines.append(f"what will change: {action.what_will_change}")
    return "\n".join(lines)
