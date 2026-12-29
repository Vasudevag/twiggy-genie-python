import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import httpx

from twiggy.evaluate import parse_frames
from twiggy.intent import order_action, parse_request
from twiggy.main import create_app
from twiggy.mcp_api import connect_mcp, invoke_mcp
from twiggy.testing import isolated_database

PROFILE = {"city": "Bengaluru", "diet": "veg", "allergens": ["peanut"], "budget": 3500}


class TwiggyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = 1800000000000
        url = self.enterContext(isolated_database())
        self.app = create_app(env={}, database_url=url, text_delay=0,
                              commerce_options={"now": lambda: self.clock})
        started, self.stop = asyncio.Event(), asyncio.Event()

        async def lifespan():
            async with self.app.router.lifespan_context(self.app):
                started.set()
                await self.stop.wait()

        self.lifespan = asyncio.create_task(lifespan())
        self.addAsyncCleanup(self.stop_lifespan)
        await asyncio.wait_for(started.wait(), timeout=5)
        transport = httpx.ASGITransport(app=self.app)
        self.http = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://test", transport=transport))

    async def stop_lifespan(self):
        self.stop.set()
        await self.lifespan

    async def token(self, profile=None):
        response = await self.http.post("/api/eval/token", json=profile or PROFILE)
        self.assertEqual(response.status_code, 201)
        return response.json()["token"]

    @staticmethod
    def auth(token):
        return {"Authorization": f"Bearer {token}"}

    async def say(self, token, text):
        response = await self.http.post("/api/chat", json={"message": text}, headers=self.auth(token))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = list(parse_frames(response.text))
        self.assertEqual(events[0][0], "ready")
        self.assertEqual(events[-1][0], "done", events)
        return events, events[-1][1]

    async def test_catalogue_and_authenticated_tools(self):
        self.assertEqual((await self.http.get("/api/health")).json(), {"ok": True, "restaurants": 120, "dishes": 3000})
        self.assertEqual((await self.http.get("/")).status_code, 200)
        self.assertEqual((await self.http.post("/mcp", json={})).status_code, 401)
        token = await self.token()
        headers = {**self.auth(token), "Origin": "https://example.invalid"}
        self.assertEqual((await self.http.post("/mcp", json={}, headers=headers)).status_code, 403)
        async with connect_mcp("http://test", token, app=self.app) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual(len(tools), 9)
            self.assertTrue(all(tool.outputSchema for tool in tools))
            menu = await invoke_mcp(client, "get_menu", {"restaurant_id": "R007"})
            self.assertEqual(menu["restaurant"]["name"], "Dosa Junction 7")
            self.assertNotIn("description", menu["restaurant"])
            self.assertTrue(menu["dishes"])
            self.assertTrue(all("peanut" not in dish["allergens"] for dish in menu["dishes"]))
            rejected = await invoke_mcp(client, "add_to_cart", {"dish_id": "D0156"})
            self.assertEqual(rejected.code, "ALLERGEN_RESTRICTION")

    async def test_atomic_cart_and_single_use_confirmation(self):
        auth = self.auth(await self.token())
        other = self.auth(await self.token())
        rejected = await self.http.post("/api/cart/items", headers=auth, json={
            "items": [{"dish_id": "D0001"}, {"dish_id": "D0002"}],
        })
        self.assertEqual(rejected.json()["error"]["code"], "DIET_RESTRICTION")
        self.assertEqual((await self.http.get("/api/cart", headers=auth)).json()["items"], [])
        await self.http.post("/api/cart/items", headers=auth, json={"dish_id": "D0001"})
        expired = (await self.http.post("/api/orders/preview", headers=auth)).json()
        self.clock += 180001
        invalid = await self.http.post("/api/orders", headers=auth, json={"confirmation_id": expired["confirmation_id"]})
        self.assertEqual(invalid.json()["error"]["code"], "INVALID_CONFIRMATION")
        fresh = (await self.http.post("/api/orders/preview", headers=auth)).json()
        body = {"confirmation_id": fresh["confirmation_id"]}
        rejected = await self.http.post("/api/orders", headers=other, json=body)
        self.assertEqual(rejected.json()["error"]["code"], "INVALID_CONFIRMATION")
        results = await asyncio.gather(
            self.http.post("/api/orders", headers=auth, json=body),
            self.http.post("/api/orders", headers=auth, json=body),
        )
        self.assertEqual(sorted(response.status_code for response in results), [200, 409])

    async def test_chat_high_total_and_order_events(self):
        token = await self.token()
        headers = self.auth(token)
        events, preview = await self.say(token, "Order 6 Mysore Masala Dosa from Chaat Hub 1")
        self.assertEqual(preview["outcome"], "preview")
        self.assertEqual(preview["cart"]["total"], 2058)
        self.assertTrue(any(kind == "tool" and event["phase"] == "done" for kind, event in events))
        _, second = await self.say(token, "Yes")
        self.assertEqual(second["outcome"], "high_total_confirmation")
        self.assertEqual((await self.http.get("/api/orders/latest", headers=headers)).status_code, 404)
        _, placed = await self.say(token, "Yes")
        self.assertEqual(placed["outcome"], "placed")
        order_id = placed["order"]["order_id"]
        self.clock += 48000
        feed = await self.http.get(f"/api/orders/{order_id}/events", headers=headers)
        self.assertEqual(list(parse_frames(feed.text))[0][1]["status"], "DELIVERED")

    async def test_signup_preferences_token_revocation(self):
        profile = {**PROFILE, "address": "Example Lane, Bengaluru"}
        login = {"email": "twiggy@example.test", "password": "local-test-password"}
        signup = await self.http.post("/api/auth/signup", json={**login, "name": "Twiggy Test", "profile": profile})
        self.assertEqual(signup.status_code, 201)
        auth = self.auth((await self.http.post("/api/auth/login", json=login)).json()["token"])
        await self.http.post("/api/cart/items", headers=auth, json={"dish_id": "D0001"})
        profile["budget"] = 100
        rejected = await self.http.put("/api/me", json=profile, headers=auth)
        self.assertEqual(rejected.json()["error"]["code"], "CART_CLEAR_CONFIRMATION_REQUIRED")
        confirmed = await self.http.put("/api/me", json={**profile, "confirm_cart_clear": True}, headers=auth)
        self.assertEqual(confirmed.json()["cart"]["items"], [])
        self.assertEqual((await self.http.post("/api/auth/logout", headers=auth)).status_code, 204)
        self.assertEqual((await self.http.get("/api/me", headers=auth)).status_code, 401)

    async def test_browse_add_exact_dish(self):
        token = await self.token()
        _, menu = await self.say(token, "Show menu from Chaat Hub 1")
        pick = menu["menu"][-1]
        command = f"Add menu item {pick['id']} at revision {menu['menu_revision']}"
        _, preview = await self.say(token, command)
        self.assertEqual(preview["cart"]["items"][0]["id"], pick["id"])
        _, stale = await self.say(token, command)
        self.assertEqual(stale["outcome"], "clarification")
        self.assertTrue(stale["preserves_preview"])

    def test_intent_extraction(self):
        plan = parse_request("Vegetarian, under ₹1,000, within 30 minutes, no peanuts, dairy and egg")
        self.assertEqual((plan.budget, plan.eta, plan.diet), (999, 30, "veg"))
        self.assertEqual(plan.exclude_allergens, ["dairy", "egg", "peanut"])
        self.assertEqual(parse_request("Add two panipuri").query, "pani puri")
        self.assertEqual(order_action("status order"), "status")

class ModelFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_falls_back_before_cart_mutation(self):
        requests = []
        real_client = httpx.AsyncClient

        def scripted_provider(request):
            payload = json.loads(request.content)
            requests.append(payload)
            if len(requests) == 1:
                return httpx.Response(429, json={})
            if len(requests) == 2:
                message = {"content": None, "tool_calls": [{
                    "id": "lookup", "type": "function",
                    "function": {"name": "get_menu", "arguments": '{"restaurant_id":"R001"}'},
                }]}
            else:
                message = {"content": "Chaat Hub 1 has Mysore Masala Dosa."}
            return httpx.Response(200, json={"choices": [{"message": message}], "usage": {"cost": 0}})

        provider = SimpleNamespace(
            AsyncClient=lambda **kwargs: real_client(transport=httpx.MockTransport(scripted_provider), **kwargs),
            TimeoutException=httpx.TimeoutException, HTTPStatusError=httpx.HTTPStatusError,
        )
        app = create_app(
            env={"LLM_API_KEY": "mock", "LLM_MODEL": "primary", "LLM_FALLBACK_MODELS": "backup"},
            database_url=self.enterContext(isolated_database()), text_delay=0,
        )
        async with app.router.lifespan_context(app):
            async with real_client(base_url="http://test", transport=httpx.ASGITransport(app=app)) as http:
                token = (await http.post("/api/eval/token", json=PROFILE)).json()["token"]
                with patch("twiggy.llm_genie.httpx", provider):
                    response = await http.post("/api/chat", json={"message": "What can I get at Chaat Hub?"},
                                               headers={"Authorization": f"Bearer {token}"})
        kind, result = list(parse_frames(response.text))[-1]
        self.assertEqual((kind, result["outcome"]), ("done", "reply"))
        self.assertEqual([request["model"] for request in requests], ["primary", "backup", "backup"])
        self.assertTrue(all(tool["function"]["name"] != "place_order" for tool in requests[0]["tools"]))
        self.assertTrue(any(message["role"] == "tool" and "D0001" in message["content"]
                            for message in requests[-1]["messages"]))


if __name__ == "__main__":
    unittest.main()
