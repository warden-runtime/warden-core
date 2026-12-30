"""A minimal external agent: one HTTP handler and a stock MCP client.

    pip install mcp uvicorn
    AGENT_TOKEN=... uvicorn agent:app --port 9000

It answers from a fixed rule. A real agent would give the task and the tools to a model.
"""

import hmac
import json
import os
from typing import Any

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route


async def assess_refund(order_id: str, tools: Client) -> dict[str, Any]:
    """The agent's own work. Every tool call goes through Warden."""
    result = await tools.call_tool("get_order", {"order_id": order_id})
    text = result.content[0].text
    if result.is_error:
        raise LookupError(text)
    order = json.loads(text)
    return {"approve": order["total"] < 100, "reason": f"Order total is {order['total']}"}


async def run(request: Request) -> JSONResponse:
    expected = f"Bearer {os.environ['AGENT_TOKEN']}"
    if not hmac.compare_digest(request.headers.get("authorization", ""), expected):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    body = await request.json()
    headers = {"Authorization": f"Bearer {body['tools']['token']}"}
    async with (
        httpx2.AsyncClient(headers=headers, timeout=60) as http,
        Client(streamable_http_client(body["tools"]["url"], http_client=http)) as tools,
    ):
        try:
            output = await assess_refund(body["task"]["input"]["order_id"], tools)
        except LookupError as exc:
            error = {"code": "ORDER_NOT_FOUND", "message": str(exc)}
            return JSONResponse({"status": "failed", "error": error})
    return JSONResponse({"status": "completed", "output": output})


app = Starlette(routes=[Route("/run", run, methods=["POST"])])
