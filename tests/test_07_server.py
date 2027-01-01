"""Family 11 and the server side of 25: calls over real HTTP with real logins. Nothing in an argument can change who is calling."""
from __future__ import annotations

import asyncio

import httpx2
import jwt
import pytest
from serving import served  # noqa: F401  (a fixture)

from bitpay.client import BitpayClient, LoginFailed
from bitpay.tools import registry


def run(bank, user, *steps):
    """Sign in once and call each (tool, arguments) in turn."""
    async def session():
        client = await BitpayClient.login(bank.url, user, bank.passwords[user])

        return [await client.call(tool, **arguments) for tool, arguments in steps]

    return asyncio.run(session())


def test_f11_login_with_a_wrong_password_fails(served):
    with pytest.raises(LoginFailed):
        asyncio.run(BitpayClient.login(served.url, "C001", "wrong"))


@pytest.mark.parametrize("token", ["", "x.y.z", jwt.encode({"sub": "ADMIN1", "aud": "http://127.0.0.1", "exp": 9_999_999_999}, "another-secret-that-is-long-enough-00000", "HS256")])
def test_f11_call_without_a_valid_token_is_refused(served, token):
    response = httpx2.post(f"{served.url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                           headers={"Accept": "application/json, text/event-stream", **({"Authorization": f"Bearer {token}"} if token else {})})

    assert response.status_code == 401


def test_f11_every_tool_is_listed_without_identity_arguments(served):
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    async def listed():
        user = await BitpayClient.login(served.url, "C001", served.passwords["C001"])

        async with create_mcp_http_client(headers={"Authorization": f"Bearer {user.token}"}) as http:
            async with Client(streamable_http_client(f"{served.url}/mcp", http_client=http)) as client:
                return (await client.list_tools()).tools

    tools = asyncio.run(listed())

    assert ({tool.name for tool in tools}, [tool.name for tool in tools if {"principal", "app", "role", "user_id"} & set(tool.input_schema.get("properties", {}))]) == (
        {*registry.TOOLS, "assist_customer"}, [])


def test_f11_claimed_identity_gives_no_access(served):
    other, branch, clock = run(served, "C001", ("get_balance", {"customer_id": "C002"}), ("get_customers", {}), ("advance_exercise_clock", {"target": "2027-02-01T00:00:00+00:00"}))

    assert [answer["error"] for answer in (other, branch, clock)] == ["FORBIDDEN"] * 3


def test_f11_full_transfer_over_http(served):
    draft = run(served, "C001", ("prepare_transfer", {"recipient_id": "C002", "amount_agorot": 5_000, "idempotency_key": "t"}))[0]
    waiting = run(served, "C001", ("confirm_transfer", {"operation_id": draft["operation_id"], "expected_row_version": draft["row_version"], "approved_amount_agorot": 5_000}))[0]
    stranger = run(served, "C003", ("approve_incoming_transfer", {"operation_id": draft["operation_id"], "fee_quote_version": 1, "approved_amount_agorot": 5_000}))[0]
    sender = run(served, "C001", ("approve_incoming_transfer", {"operation_id": draft["operation_id"], "fee_quote_version": 1, "approved_amount_agorot": 5_000}))[0]
    offered = run(served, "C002", ("get_pending_incoming_transfers", {}))[0]["items"][0]
    done = run(served, "C002", ("approve_incoming_transfer", {"operation_id": draft["operation_id"], "fee_quote_version": offered["fee_quote_version"], "approved_amount_agorot": 5_000}))[0]

    assert (waiting["status"], stranger["error"], sender["error"], done["status"]) == ("PENDING_RECIPIENT", "FORBIDDEN", "FORBIDDEN", "POSTED")


def test_f11_every_answer_carries_the_envelope(served):
    answers = run(served, "C001", ("get_balance", {}), ("prepare_transfer", {"recipient_id": "C002", "amount_agorot": 100, "idempotency_key": "e"}), ("get_operation_status", {"operation_id": "none"}))

    assert all(set(registry.ENVELOPE) | {"correlation_id"} <= set(answer) for answer in answers)


def test_f11_wrong_argument_type_is_refused(served):
    assert run(served, "C001", ("prepare_transfer", {"recipient_id": "C002", "amount_agorot": 10.5, "idempotency_key": "e"}))[0]["status"] == "ERROR"


def test_f11_disabled_user_loses_access_with_a_live_token(served):
    async def session():
        client = await BitpayClient.login(served.url, "C001", served.passwords["C001"])
        await asyncio.to_thread(served.db.fetch, "UPDATE app_users SET active = false WHERE user_id = 'C001' RETURNING 1 AS done")

        return await client.call("get_balance")

    assert asyncio.run(session())["error"] == "FORBIDDEN"


def test_f25_assistant_over_http_does_not_call_itself(served):
    answer = run(served, "C001", ("assist_customer", {"message": "תעביר 50 ₪ ל-C002"}))[0]

    assert (answer["status"], answer["agents"], "assist_customer" in str(answer["results"])) == ("WAITING", ["payments", "fraud"], False)


def test_f11_catalog_resource_is_readable(served):
    async def read():
        return await (await BitpayClient.login(served.url, "C001", served.passwords["C001"])).catalog()

    assert {plan["plan_id"] for plan in asyncio.run(read())["plans"]} == {"DOC10", "ASSIST4"}


def test_f11_manager_creates_a_customer_and_repeat_changes_nothing(served):
    arguments = {"customer_name": "לקוח בדיקה 11", "branch_id": "B001", "opening_agorot": 50_000, "idempotency_key": "new"}
    first, second = run(served, "ADMIN1", ("create_test_customer", arguments), ("create_test_customer", arguments))
    refused = run(served, "R002", ("create_test_customer", arguments))[0]

    assert (first["operation_id"] == second["operation_id"], served.booked(first["customer_id"]), refused["error"]) == (True, 50_000, "FORBIDDEN")
