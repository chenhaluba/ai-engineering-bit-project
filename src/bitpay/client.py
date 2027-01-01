"""The MCP client that the screens, the notebook and the tests share."""
from __future__ import annotations

import json

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

CALL_TIMEOUT = httpx2.Timeout(90.0)


class LoginFailed(Exception):
    pass


class BitpayClient:
    """One signed-in user. A new connection per call, so a server restart loses nothing."""

    def __init__(self, base_url: str, token: str, role: str, user_id: str):
        self.base_url = base_url
        self.token = token
        self.role = role
        self.user_id = user_id

    @classmethod
    async def login(cls, base_url: str, user_id: str, password: str) -> BitpayClient:
        async with httpx2.AsyncClient(timeout=CALL_TIMEOUT) as http:
            response = await http.post(f"{base_url}/login", json={"user_id": user_id, "password": password})

        if response.status_code != httpx2.codes.OK:
            raise LoginFailed(response.json().get("message", "הכניסה נכשלה"))

        body = response.json()

        return cls(base_url, body["token"], body["role"], body["user_id"])

    async def call(self, tool: str, **arguments: object) -> dict:
        """The structured answer. A refusal is returned with its code; a broken connection raises."""
        async with create_mcp_http_client(headers={"Authorization": f"Bearer {self.token}"}, timeout=CALL_TIMEOUT) as http:
            async with Client(streamable_http_client(f"{self.base_url}/mcp", http_client=http)) as client:
                outcome = await client.call_tool(tool, arguments)

        return outcome.structured_content or {"status": "ERROR", "error": "INVALID_INPUT", "message": outcome.content[0].text if outcome.content else "", "details": {}}

    async def catalog(self) -> dict:
        async with create_mcp_http_client(headers={"Authorization": f"Bearer {self.token}"}, timeout=CALL_TIMEOUT) as http:
            async with Client(streamable_http_client(f"{self.base_url}/mcp", http_client=http)) as client:
                answer = await client.read_resource("catalog://products")

        return json.loads(answer.contents[0].text)
