import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Callable

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from . import schemas
from .store import AppError


def without_none(args):
    return {key: value for key, value in args.items() if value is not None}


def issues(error):
    return [{"path": list(item["loc"]), "message": item["msg"]} for item in error.errors()]


@dataclass
class Tool:
    description: str
    input: type[schemas.Input]
    output: type[schemas.Model]
    invoke: Callable
    read_only: bool = False

    def run(self, user_id, args):
        parsed = self.input.model_validate(args).model_dump(exclude_none=True)
        result = self.output.model_validate(self.invoke(user_id, parsed))
        return result.model_dump(exclude_unset=True)


def tools_for(commerce):
    return {
        "search_restaurants": Tool(
            "Find restaurants and matching dishes for this user. Account diet and allergens always apply. No restaurant descriptions are exposed.",
            schemas.Search, schemas.SearchResult, commerce.search, True,
        ),
        "get_menu": Tool(
            "Read the safe menu for a restaurant ID. Filter by diet, allergens, price, spice, dish name or ETA.",
            schemas.Menu, schemas.MenuResult, commerce.menu, True,
        ),
        "add_to_cart": Tool(
            "Add, set, remove, swap or clear items. Use items for an atomic batch add. Profiles and cart spending and ETA constraints are enforced. Any successful edit invalidates previous confirmations.",
            schemas.Change, schemas.Cart, commerce.change_cart,
        ),
        "view_cart": Tool(
            "Show the signed-in user’s current cart, including item quantities, final total and estimated delivery.",
            schemas.Empty, schemas.Cart, commerce.view_cart, True,
        ),
        "preview_order": Tool(
            "Preview exact quantities, total and ETA. Show this preview to the user and wait for an explicit yes before using the returned confirmation_id. Get a fresh preview after edits or expiry.",
            schemas.Preview, schemas.PreviewResult, commerce.preview,
        ),
        "place_order": Tool(
            "Place only after the user approved the exact preview. A cart above ₹2,000 returns a second prompt and a new id. Ask again and only then call with the new id and confirm_high_total=true.",
            schemas.Place, schemas.PlaceResult, commerce.place,
        ),
        "track_order": Tool(
            "Read the status of an owned order. Use order_id for a specific order, restaurant_name for the latest non-cancelled order from that restaurant, or omit both for the latest order.",
            schemas.Track, schemas.Order, commerce.track, True,
        ),
        "list_orders": Tool(
            'List the signed-in user’s recent orders (newest first) for order history and preference memory such as "my usual". Filter optionally by restaurant_name.',
            schemas.ListOrders, schemas.Orders, commerce.list_orders, True,
        ),
        "cancel_order": Tool("Cancel an owned order before the kitchen starts preparing it.",
                             schemas.Cancel, schemas.Order, commerce.cancel),
    }


def make_mcp(table):
    server = Server(
        "Twiggy", version="1.0.0",
        instructions="Food delivery simulator. Respect account restrictions and user limits. Always show checkout "
                     "preview and wait for explicit user approval before placing. Follow the second approval flow for totals above ₹2,000.",
    )
    descriptions = [
        types.Tool(
            name=name, description=tool.description, inputSchema=tool.input.model_json_schema(),
            outputSchema=tool.output.model_json_schema(),
            annotations=types.ToolAnnotations(readOnlyHint=tool.read_only, openWorldHint=False,
                                              destructiveHint=not tool.read_only),
        )
        for name, tool in table.items()
    ]

    @server.list_tools()
    async def list_tools():
        return descriptions

    @server.call_tool(validate_input=False)
    async def call_tool(name, args):
        user_id = server.request_context.request.scope["state"]["mcp_user_id"]
        try:
            if name not in table:
                raise AppError("TOOL_NOT_FOUND", "Unknown Twiggy tool.", 404)
            result = await run_in_threadpool(table[name].run, user_id, args)
            return types.CallToolResult(
                structuredContent=result,
                content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            )
        except ValidationError as error:
            payload = AppError("INVALID_INPUT", "Check the input fields.", details={"issues": issues(error)}).payload()
        except AppError as error:
            payload = error.payload()
        return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=json.dumps(payload))])

    return StreamableHTTPSessionManager(server, json_response=True, stateless=True, max_request_body_size=32768)


@asynccontextmanager
async def connect_mcp(base_url, token, *, app=None):
    transport = httpx.ASGITransport(app=app) if app is not None else None
    async with httpx.AsyncClient(transport=transport, headers={"Authorization": f"Bearer {token}"}, trust_env=False) as http:
        async with streamable_http_client(f"{base_url.rstrip('/')}/mcp", http_client=http) as (read, write, _):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=10)) as client:
                await client.initialize()
                yield client


async def invoke_mcp(client, name, args=None):
    result = await client.call_tool(name, without_none(args or {}))
    if result.structuredContent is not None and not result.isError:
        return result.structuredContent
    raw = next((item.text for item in result.content if isinstance(item, types.TextContent)), "Tool call failed.")
    try:
        payload = json.loads(raw)
        if not result.isError:
            return payload
        return AppError(payload.get("code", "TOOL_ERROR"), payload.get("message", raw), details=payload.get("details"))
    except (ValueError, AttributeError):
        return AppError("TOOL_ERROR", raw)
