import asyncio
import ipaddress
import json
import logging
import os
import re
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Annotated

import uvicorn
from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from . import schemas
from .catalogue import DISHES, RESTAURANTS, ROOT
from .commerce import Commerce
from .genie import GenieTurn
from .mcp_api import connect_mcp, issues, make_mcp, tools_for
from .store import AppError, Store

LOGGER = logging.getLogger(__name__)
SSE_HEADERS = {"Cache-Control": "no-cache, no-transform, no-store", "X-Accel-Buffering": "no"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "font-src 'self'; connect-src 'self'; base-uri 'self'; form-action 'self'; "
       "frame-ancestors 'self'; object-src 'none'; script-src-attr 'none'")
SEARCH_NUMBERS = {"max_price", "min_rating", "min_dish_rating", "max_eta_minutes", "min_spice_level", "max_spice_level", "limit"}
SEARCH_BOOLEANS = {"open_only", "veg", "jain_friendly"}
bearer = HTTPBearer(auto_error=False)


def error_response(error):
    response = JSONResponse({"error": error.payload()}, error.status)
    if error.code == "UNAUTHORIZED":
        response.headers["WWW-Authenticate"] = 'Bearer realm="twiggy"'
    return response


def validation_response(error):
    invalid = error.errors()
    if any(item["type"] == "json_invalid" for item in invalid):
        return error_response(AppError("INVALID_JSON", "Could not parse the request JSON."))
    fields = issues(error)
    for field in fields:
        if field["path"][:1] in (["body"], ["query"]):
            field["path"] = field["path"][1:]
    return JSONResponse({"error": {"code": "INVALID_INPUT", "message": "Check the input fields.", "issues": fields}}, 400)


class HttpHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        api = path == "/mcp" or path == "/api" or path.startswith("/api/")

        async def send_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(scope.get("state", {}).get("rate_headers", {}))
                if api:
                    headers.setdefault("Cache-Control", "no-store")
                headers.setdefault("Content-Security-Policy", CSP)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "SAMEORIGIN")
                headers.setdefault("Referrer-Policy", "no-referrer")
            await send(message)

        body = None
        if api and path != "/mcp" and scope["method"] in {"POST", "PUT", "PATCH"}:
            blocks = []
            size = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > 32768:
                    response = error_response(AppError("INVALID_JSON", "Could not parse the request JSON.", 413))
                    await response(scope, receive, send_headers)
                    return
                blocks.append(chunk)
                if not message.get("more_body", False):
                    break
            body = b"".join(blocks)

        async def replay():
            nonlocal body
            if body is not None:
                initial, body = body, None
                return {"type": "http.request", "body": initial, "more_body": False}
            return await receive()

        await self.app(scope, replay, send_headers)


class RateLimits:
    def __init__(self, proxy_hops):
        self.proxy_hops = int(proxy_hops) if re.fullmatch(r"[1-9]", proxy_hops) else 0
        self.windows = {}
        self.next_prune = 0

    def client(self, request):
        peer = request.client.host if request.client else "unknown"
        forwarded = request.headers.get("X-Forwarded-For", "").split(",")
        if self.proxy_hops and len(forwarded) >= self.proxy_hops:
            peer = forwarded[-self.proxy_hops].strip()
        try:
            address = ipaddress.ip_address(peer)
            if address.version == 6:
                if address.ipv4_mapped:
                    return str(address.ipv4_mapped)
                return str(ipaddress.ip_network(f"{address}/56", strict=False))
            return str(address)
        except ValueError:
            return request.client.host if request.client else "unknown"

    def check(self, route, limit, seconds, request, user_id=None):
        now = time.monotonic()
        if now >= self.next_prune:
            self.windows = {key: value for key, value in self.windows.items() if value[0] > now}
            self.next_prune = now + 60
        key = route, user_id or self.client(request)
        expiry, count = self.windows.get(key, (now + seconds, 0))
        if expiry <= now:
            expiry, count = now + seconds, 0
        remaining = max(0, limit - count - 1)
        reset = max(1, int(expiry - now + 0.999))
        request.state.rate_headers = {
            "RateLimit": f'"{limit}-in-{seconds}sec"; r={remaining}; t={reset}',
            "RateLimit-Policy": f'"{limit}-in-{seconds}sec"; q={limit}; w={seconds}',
        }
        if count >= limit:
            request.state.rate_headers["Retry-After"] = str(reset)
            raise AppError("RATE_LIMITED", "Too many requests. Please wait and try again.", 429)
        self.windows[key] = expiry, count + 1


def query_args(request, *, orders=False):
    args = {}
    for key, raw in request.query_params.multi_items():
        if key not in args:
            args[key] = raw
        else:
            existing = args[key] if isinstance(args[key], list) else [args[key]]
            args[key] = [*existing, raw]
    numbers = {"limit"} if orders else SEARCH_NUMBERS
    for key in numbers:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            try:
                numeric = float(value)
                args[key] = int(numeric) if numeric.is_integer() else numeric
            except ValueError:
                pass
    for key in SEARCH_BOOLEANS & args.keys():
        if args[key] in ("true", "false"):
            args[key] = args[key] == "true"
    if orders and isinstance(args.get("include_cancelled"), str):
        args["include_cancelled"] = args["include_cancelled"] == "true"
    if isinstance(args.get("exclude_allergens"), str):
        args["exclude_allergens"] = args["exclude_allergens"].split(",")
    return args


def frame(kind, payload):
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


def create_app(*, env=None, database_url=None, commerce_options=None, text_delay=0.01):
    if env is None:
        load_dotenv(ROOT / ".env")
        env = os.environ.copy()
    else:
        env = dict(env)
    database_url = database_url or env.get("DATABASE_URL")
    limiter = RateLimits(env.get("TRUST_PROXY_HOPS", ""))
    active_chats = set()
    turn_tasks = set()
    streams_per_user = defaultdict(int)

    @asynccontextmanager
    async def lifespan(app):
        store = Store(database_url)
        try:
            await run_in_threadpool(store.check_schema)
            app.state.store = store
            app.state.commerce = Commerce(store, **(commerce_options or {}))
            app.state.tools = tools_for(app.state.commerce)
            app.state.mcp = make_mcp(app.state.tools)
            async with app.state.mcp.run():
                try:
                    yield
                finally:
                    remaining = list(turn_tasks)
                    for task in remaining:
                        task.cancel()
                    await asyncio.gather(*remaining, return_exceptions=True)
        finally:
            await run_in_threadpool(store.close)

    app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(HttpHeaders)

    @app.exception_handler(AppError)
    async def app_error(_request, error):
        return error_response(error)

    @app.exception_handler(ValidationError)
    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, error):
        return validation_response(error)

    @app.exception_handler(HTTPException)
    async def http_error(_request, error):
        if error.status_code == 404:
            return error_response(AppError("NOT_FOUND", "Not found.", 404))
        return JSONResponse({"detail": error.detail}, error.status_code, headers=error.headers)

    @app.exception_handler(Exception)
    async def internal_error(_request, error):
        LOGGER.error("Server request failed: %s", type(error).__name__)
        return error_response(AppError("INTERNAL_ERROR", "An unexpected error occurred.", 500))

    def check_origin(request):
        port = request.scope.get("server", ("", None))[1] or env.get("PORT") or 3000
        origins = {f"http://localhost:{port}", f"http://127.0.0.1:{port}"}
        origins.update(value.strip() for value in env.get("APP_ORIGIN", "").split(",") if value.strip())
        origin = request.headers.get("Origin")
        if origin and origin not in origins:
            raise AppError("ORIGIN_NOT_ALLOWED", "This request origin is not configured.", 403)

    def authenticate(request, header):
        match = re.fullmatch(r"Bearer ([A-Za-z0-9_-]+)", header or "", re.I)
        token = match[1] if match else None
        user = app.state.store.authenticate(token)
        if not user:
            raise AppError("UNAUTHORIZED", "Use a valid Twiggy bearer token.", 401)
        request.state.token = token
        return user

    async def signed_in(request: Request, _credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
        return await run_in_threadpool(authenticate, request, request.headers.get("Authorization"))

    User = Annotated[dict, Depends(signed_in)]

    @app.get("/api/health")
    async def health():
        try:
            await run_in_threadpool(app.state.store.ping)
        except SQLAlchemyError:
            raise AppError("DATABASE_UNAVAILABLE", "The database is currently unavailable.", 503) from None
        return {"ok": True, "restaurants": len(RESTAURANTS), "dishes": len(DISHES)}

    @app.post("/api/auth/signup", status_code=201)
    async def signup(request: Request, body: schemas.Register):
        check_origin(request)
        limiter.check("auth", 18, 900, request)
        return await run_in_threadpool(app.state.store.signup, **body.model_dump(exclude_none=True))

    @app.post("/api/auth/login")
    async def login(request: Request, body: schemas.Login):
        check_origin(request)
        limiter.check("auth", 18, 900, request)
        return await run_in_threadpool(app.state.store.login, **body.model_dump())

    @app.post("/api/auth/logout", status_code=204)
    async def logout(request: Request, user: User):
        await run_in_threadpool(app.state.store.revoke, request.state.token)

    @app.post("/api/eval/token", status_code=201)
    async def eval_token(request: Request, body: schemas.Profile):
        check_origin(request)
        limiter.check("eval", 120, 600, request)
        if env.get("ENABLE_EVAL_TOKENS") == "false":
            raise AppError("NOT_FOUND", "Not found.", 404)
        result = await run_in_threadpool(app.state.store.new_demo, body.model_dump(exclude_none=True))
        return {"token": result["token"]}

    @app.post("/api/demo/token", status_code=201)
    async def demo_token(request: Request, body: Annotated[schemas.Demo, Body(default_factory=schemas.Demo)]):
        check_origin(request)
        limiter.check("demo", 40, 900, request)
        if env.get("ENABLE_DEMO") == "false":
            raise AppError("NOT_FOUND", "Not found.", 404)
        profile = {"city": body.city, "diet": "veg", "allergens": ["peanut"], "budget": 500}
        return await run_in_threadpool(app.state.store.new_demo, profile, "demo")

    @app.get("/api/me")
    async def me(user: User):
        return {"user": user}

    @app.put("/api/me")
    async def update_profile(user: User, body: schemas.ProfileUpdate):
        if user["kind"] == "eval":
            raise AppError("FIXED_EVAL_PROFILE", "Request a new token to test another profile.", 403)
        profile = body.model_dump(exclude={"confirm_cart_clear"}, exclude_none=True)
        commerce = app.state.commerce
        updated = await run_in_threadpool(commerce.update_profile, user["id"], profile, body.confirm_cart_clear)
        cart = await run_in_threadpool(commerce.view_cart, user["id"])
        return {"user": updated, "cart": cart}

    async def rest(name, user, args=None):
        return await run_in_threadpool(app.state.tools[name].run, user["id"], args if args is not None else {})

    @app.get("/api/restaurants", response_model=schemas.SearchResult)
    async def search(request: Request, user: User):
        return await rest("search_restaurants", user, query_args(request))

    @app.get("/api/restaurants/{restaurant_id}/menu", response_model=schemas.MenuResult)
    async def menu(restaurant_id: str, request: Request, user: User):
        return await rest("get_menu", user, {**query_args(request), "restaurant_id": restaurant_id})

    @app.get("/api/cart", response_model=schemas.Cart)
    async def cart(user: User):
        return await rest("view_cart", user)

    @app.post("/api/cart/items", response_model=schemas.Cart)
    async def change_cart(user: User, body: Annotated[schemas.Change, Body(default_factory=schemas.Change)]):
        return await rest("add_to_cart", user, body.model_dump(exclude_none=True))

    @app.post("/api/orders/preview", response_model=schemas.PreviewResult)
    async def preview(user: User, body: Annotated[schemas.Preview, Body(default_factory=schemas.Preview)]):
        return await rest("preview_order", user, body.model_dump(exclude_none=True))

    @app.post("/api/orders", response_model=schemas.PlaceResult, response_model_exclude_unset=True)
    async def place(user: User, body: schemas.Place):
        return await rest("place_order", user, body.model_dump(exclude_none=True))

    @app.get("/api/orders", response_model=schemas.Orders)
    async def orders(request: Request, user: User):
        return await rest("list_orders", user, query_args(request, orders=True))

    @app.get("/api/orders/latest", response_model=schemas.Order)
    async def latest_order(user: User):
        return await rest("track_order", user)

    @app.get("/api/orders/{order_id}", response_model=schemas.Order)
    async def track_order(order_id: str, user: User):
        return await rest("track_order", user, {"order_id": order_id})

    @app.post("/api/orders/{order_id}/cancel", response_model=schemas.Order)
    async def cancel_order(order_id: str, user: User):
        return await rest("cancel_order", user, {"order_id": order_id})

    class McpEndpoint:
        async def __call__(self, scope, receive, send):
            request = Request(scope, receive)
            check_origin(request)
            user = await run_in_threadpool(authenticate, request, request.headers.get("Authorization"))
            limiter.check("mcp", 240, 60, request, user["id"])
            if request.method != "POST":
                response = JSONResponse(
                    {"jsonrpc": "2.0", "id": None,
                     "error": {"code": -32000, "message": "Method not supported by stateless transport."}},
                    status_code=405, headers={"Allow": "POST"},
                )
                await response(scope, receive, send)
                return
            request.state.mcp_user_id = user["id"]
            await app.state.mcp.handle_request(scope, receive, send)

    app.add_route("/mcp", McpEndpoint(), methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])

    @app.post("/api/chat/reset", status_code=204)
    async def reset_chat(user: User):
        await run_in_threadpool(app.state.commerce.reset_chat, user["id"])

    @app.post("/api/chat", response_class=StreamingResponse)
    async def chat(request: Request, user: User, body: schemas.Chat):
        user_id = user["id"]
        limiter.check("chat", 60, 60, request, user_id)
        if user_id in active_chats:
            raise AppError("CHAT_IN_PROGRESS", "Wait for Genie to finish the current turn.", 409)
        active_chats.add(user_id)
        queue = asyncio.Queue()

        def send(kind, data):
            queue.put_nowait(frame(kind, data))

        async def run_turn():
            try:
                send("ready", {})
                async with connect_mcp("http://twiggy.internal", request.state.token, app=app) as client:
                    state, revision = await run_in_threadpool(app.state.store.get_genie, user_id)
                    result = await GenieTurn(body.message, user, client, state, send, env).run()
                    await run_in_threadpool(app.state.store.save_genie, user_id, state, revision)
                words = re.findall(r"\S+\s*", result["message"])
                for offset in range(0, len(words), 3):
                    send("delta", {"text": "".join(words[offset:offset + 3])})
                    if text_delay:
                        await asyncio.sleep(text_delay)
                send("done", result)
            except Exception as error:
                LOGGER.exception("Genie turn failed: %s", type(error).__name__)
                send("turn_error", {"message": "Genie could not finish this turn. Check the cart and try again."})
            finally:
                active_chats.discard(user_id)
                queue.put_nowait(None)

        task = asyncio.create_task(run_turn())
        turn_tasks.add(task)
        task.add_done_callback(turn_tasks.discard)

        async def events():
            while (event := await queue.get()) is not None:
                yield event

        return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_HEADERS)

    @app.get("/api/orders/{order_id}/events", response_class=StreamingResponse)
    async def track_events(order_id: str, user: User):
        user_id = user["id"]
        initial = await rest("track_order", user, {"order_id": order_id})
        if streams_per_user[user_id] >= 3:
            raise AppError("TOO_MANY_STREAMS", "Close one tracking view before opening another.", 429)
        streams_per_user[user_id] += 1

        async def events():
            deadline = time.monotonic() + 90
            last = None
            order = initial
            try:
                while time.monotonic() < deadline:
                    status = order["status"]
                    yield frame("order", order) if status != last else frame("ping", {})
                    if status in {"DELIVERED", "CANCELLED"}:
                        break
                    last = status
                    await asyncio.sleep(1.8)
                    order = await rest("track_order", user, {"order_id": order_id})
            finally:
                streams_per_user[user_id] -= 1
                if not streams_per_user[user_id]:
                    del streams_per_user[user_id]

        return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_HEADERS)

    public = ROOT / "public"

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def index():
        return FileResponse(public / "index.html")

    @app.api_route("/{asset}", methods=["GET", "HEAD"], include_in_schema=False)
    async def static_file(asset: str):
        if asset in {"index.html", "app.js", "styles.css", "indian-table.jpg"}:
            return FileResponse(public / asset)
        raise AppError("NOT_FOUND", "Not found.", 404)

    return app


app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT") or 3000), proxy_headers=False)
