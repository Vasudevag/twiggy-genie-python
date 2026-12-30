import asyncio
import json
import logging
from pathlib import Path

import httpx

from .catalogue import normalize_allergens
from .intent import empty_usage, model_rates, stricter_diet
from .mcp_api import without_none
from .store import AppError

LOGGER = logging.getLogger(__name__)
ALLOWED_TOOLS = {
    "search_restaurants", "get_menu", "view_cart", "add_to_cart", "track_order",
    "list_orders", "cancel_order", "preview_order",
}
INSTRUCTIONS = Path(__file__).with_name("llm_instructions.txt").read_text(encoding="utf-8").rstrip()
RETRYABLE = {429, 502, 503, 504}


def timeout_seconds(env):
    try:
        milliseconds = float(env.get("LLM_TIMEOUT_MS", ""))
    except ValueError:
        return 30
    return min(milliseconds, 120000) / 1000 if milliseconds >= 100 else 30


class LlmGenie:
    def __init__(self, turn, cart, guards, fresh_search):
        self.turn, self.cart, self.guards, self.state = turn, cart, guards, turn.state
        env = turn.env
        self.history = [] if fresh_search and not cart["items"] else self.state.get("llmHistory", [])[-12:]
        self.messages = [
            {"role": "system", "content": INSTRUCTIONS}, *self.history,
            {"role": "user", "content": json.dumps({
                "message": turn.text, "profile": turn.user["profile"], "cart": cart,
                "constraints": guards, "fresh_search": fresh_search,
            }, ensure_ascii=False)},
        ]
        self.menu = {}
        self.known_dishes = {item["id"] for item in cart["items"]}
        self.changed = False
        self.cancelled = False
        configured = [env["LLM_MODEL"], *env.get("LLM_FALLBACK_MODELS", "").split(",")]
        self.models = list(dict.fromkeys(model.strip() for model in configured if model.strip()))
        self.model_index = 0
        self.retried = False
        self.usage = empty_usage()
        self.rates = model_rates(env)
        self.timeout = timeout_seconds(env)
        self.url = env.get("LLM_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/") + "/chat/completions"

    def save(self, result):
        self.state["llmHistory"] = [*self.history, {"role": "user", "content": self.turn.text},
                                    {"role": "assistant", "content": result["message"]}][-12:]
        return result

    async def completion(self, http, tools, step):
        while True:
            model = self.models[self.model_index]
            self.usage["model_calls"] += 1
            self.turn.usage = {**self.usage, "cost_usd": None, "cost_known": False}
            try:
                async with asyncio.timeout(self.timeout):
                    response = await http.post(self.url, json={
                        "model": model, "messages": self.messages, "tools": tools, "temperature": 0,
                        "max_tokens": 1000, "parallel_tool_calls": False,
                    })
                    response.raise_for_status()
                    return response.json()
            except (TimeoutError, httpx.TimeoutException, httpx.HTTPStatusError) as error:
                status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
                if self.changed or self.cancelled or (status is not None and status not in RETRYABLE):
                    raise
                reason = status or "TimeoutError"
                if self.model_index + 1 < len(self.models):
                    self.model_index += 1
                    LOGGER.warning("Model fallback (%s): %s -> %s", reason, model, self.models[self.model_index])
                    continue
                if step > 0 and not self.retried:
                    self.retried = True
                    LOGGER.warning("Model retry (%s): %s, step %s", reason, model, step)
                    if status is not None:
                        await asyncio.sleep(0.6)
                    continue
                raise

    def update_usage(self, result):
        counts = result.get("usage") or {}
        input_tokens, output_tokens = counts.get("prompt_tokens", 0), counts.get("completion_tokens", 0)
        self.usage["input_tokens"] += input_tokens
        self.usage["output_tokens"] += output_tokens
        cost = counts.get("cost")
        if cost is None and self.model_index == 0 and self.rates and result.get("usage") is not None:
            cost = (input_tokens * self.rates[0] + output_tokens * self.rates[1]) / 1_000_000
        known = self.usage["cost_known"] and isinstance(cost, (int, float)) and not isinstance(cost, bool)
        self.usage["cost_known"] = known
        self.usage["cost_usd"] = self.usage["cost_usd"] + cost if known else None
        self.turn.usage = self.usage.copy()

    def arguments(self, name, requested):
        if name not in ALLOWED_TOOLS:
            raise ValueError("Tool is not permitted. Order placement requires the user to approve the application preview.")
        args = json.loads(requested["function"]["arguments"])
        if not isinstance(args, dict):
            raise ValueError("Tool arguments must be an object")
        if name in {"search_restaurants", "get_menu", "add_to_cart"}:
            args["diet"] = stricter_diet(self.guards.get("diet"), args.get("diet"))
            args["exclude_allergens"] = normalize_allergens([*self.guards.get("exclude_allergens", []),
                                                            *(args.get("exclude_allergens") or [])])
            if "max_eta_minutes" in self.guards:
                requested_eta = args.get("max_eta_minutes")
                args["max_eta_minutes"] = min(self.guards["max_eta_minutes"], requested_eta) if requested_eta is not None else self.guards["max_eta_minutes"]
        if name == "add_to_cart":
            ids = [item.get("dish_id") for item in (args.get("items") or [])] + [args.get("dish_id"), args.get("replace_dish_id")]
            if any(dish_id and dish_id not in self.known_dishes for dish_id in ids):
                raise ValueError("Search the catalogue or get the menu before selecting a dish ID.")
            if "max_total" in self.guards:
                maximum = args.get("max_total")
                args["max_total"] = min(self.guards["max_total"], maximum) if maximum is not None else self.guards["max_total"]
            args["expected_revision"] = self.cart["revision"]
        return args

    def record_tool(self, name, args, output):
        for restaurant in output.get("restaurants", []):
            for dish in restaurant["top_dishes"]:
                self.menu[dish["id"]] = {**dish, "restaurant_name": restaurant["name"]}
        for dish in output.get("dishes", []):
            self.menu[dish["id"]] = {**dish, "restaurant_name": output["restaurant"]["name"]}
        self.known_dishes.update(self.menu)
        if name == "cancel_order":
            self.cancelled = True
        if name in {"cancel_order", "track_order"}:
            self.turn.emit("order", output)
        if name == "add_to_cart":
            self.cart = output
            self.changed = True
            self.turn.clear_state("pending", "offer")
            self.guards = without_none({**self.guards, "diet": args.get("diet"), "exclude_allergens": args["exclude_allergens"],
                                        "max_total": output["budget_limit"], "max_eta_minutes": output["max_eta_minutes"]})
            self.state["guards"] = self.guards
            self.turn.emit("cart", output)
        if name == "view_cart":
            self.cart = output

    async def reply(self, content):
        if self.changed and self.cart["items"]:
            return self.save(await self.turn.checkout(self.cart, self.guards))
        answer = content.strip() if isinstance(content, str) else ""
        restaurant = self.cart["restaurant"]
        menu = [dish for dish in self.menu.values() if not restaurant or dish["restaurant_id"] == restaurant["id"]][:30]
        self.state["menu"] = {"ids": [dish["id"] for dish in menu], "guards": self.guards, "revision": self.cart["revision"]}
        return self.save(self.turn.finish(answer or "What would you like me to help you order?", "reply",
                                          preserves_preview=bool(self.state.get("pending")), menu=menu,
                                          menu_revision=self.cart["revision"]))

    async def run(self):
        tool_list = await self.turn.client.list_tools()
        tools = [{"type": "function", "function": {"name": tool.name, "description": tool.description,
                                                 "parameters": tool.inputSchema}}
                 for tool in tool_list.tools if tool.name in ALLOWED_TOOLS]
        try:
            headers = {"Authorization": f"Bearer {self.turn.env['LLM_API_KEY']}"}
            async with httpx.AsyncClient(headers=headers, timeout=None, trust_env=False) as http:
                for step in range(8):
                    result = await self.completion(http, tools, step)
                    self.update_usage(result)
                    message = result["choices"][0]["message"]
                    calls = message.get("tool_calls") or []
                    if not calls:
                        return await self.reply(message.get("content"))
                    if len(calls) > 4:
                        raise ValueError("Too many tool calls")
                    self.messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
                    for requested in calls:
                        name = (requested.get("function") or {}).get("name")
                        try:
                            args = self.arguments(name, requested)
                            if name == "preview_order":
                                return self.save(await self.turn.checkout(self.cart, self.guards))
                            output = await self.turn.call(name, args)
                            if isinstance(output, AppError):
                                output = {"error": output.code, "message": output.message}
                            else:
                                self.record_tool(name, args, output)
                        except Exception as error:
                            output = {"error": "INVALID_TOOL_REQUEST", "message": str(error)}
                        self.messages.append({"role": "tool", "tool_call_id": requested["id"],
                                              "content": json.dumps(output, ensure_ascii=False)})
            if self.changed and self.cart["items"]:
                return self.save(await self.turn.checkout(self.cart, self.guards))
            return self.save(self.turn.finish("I reached the search limit. Which dish or restaurant should I focus on?", "clarification"))
        except Exception as error:
            if isinstance(error, httpx.HTTPStatusError):
                LOGGER.warning(
                    "AI request failed: HTTP %s after %s model calls",
                    error.response.status_code,
                    self.usage["model_calls"],
                )
            else:
                LOGGER.warning(
                    "AI turn failed: %s after %s model calls",
                    type(error).__name__,
                    self.usage["model_calls"],
                )

            if self.changed and self.cart["items"]:
                return self.save(
                    await self.turn.checkout(self.cart, self.guards)
                )

            if self.changed:
                return self.save(
                    self.turn.finish("Your cart is now empty.", "reply")
                )

            if self.cancelled:
                return self.save(
                    self.turn.finish("Your order was cancelled.", "reply")
                )

            return self.turn.finish(
                "The AI service is unavailable right now. "
                "Please try again shortly or use the menu buttons.",
                "provider_error",
            )


async def run_llm_genie(turn, cart, guards, fresh_search):
    return await LlmGenie(turn, cart, guards, fresh_search).run()
