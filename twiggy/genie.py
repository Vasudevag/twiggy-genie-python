import math
import re
import time
from dataclasses import replace

from .catalogue import normalize_allergens, normalize_text
from .commerce import HIGH_TOTAL
from .intent import empty_usage, enrich, order_action, parse_request, read_model_intent, stricter_diet
from .llm_genie import run_llm_genie
from .mcp_api import invoke_mcp, without_none
from .store import AppError

APPROVAL = re.compile(r"yes|yes please|yes order|yes confirm|yes place (?:the |my )?order|confirm|confirm order|place (?:the |my )?order|haan|haan karo|ji haan|go ahead")
DECLINE = re.compile(r"no|no thanks|no not yet|not yet|dont order|do not order|no order|nahi|stop")


def money(amount):
    value = str(amount)
    lead, tail = value[:-3], value[-3:]
    if lead:
        return "₹" + ",".join([*re.findall(r"^\d{1,2}(?=(?:\d{2})*$)|\d{2}", lead), tail])
    return f"₹{tail}"


def format_items(cart):
    return ", ".join(f"{item['quantity']} × {item['name']}" for item in cart["items"])


def select_line(cart, text, query):
    if query:
        matches = [item for item in cart["items"] if query in normalize_text(item["name"])]
    elif len(cart["items"]) == 1:
        return cart["items"][0]
    else:
        matches = [item for item in cart["items"] if any(
            len(word) > 3 and word in text for word in normalize_text(item["name"].split(" (")[0]).split()
        )]
    return matches[0] if len(matches) == 1 else None


def order_guards(previous, request):
    return without_none({
        "diet": stricter_diet(previous.get("diet"), request.diet),
        "exclude_allergens": normalize_allergens([*previous.get("exclude_allergens", []), *request.exclude_allergens]),
        "max_total": request.budget if request.budget is not None else previous.get("max_total"),
        "max_eta_minutes": request.eta if request.eta is not None else previous.get("max_eta_minutes"),
    })


class GenieTurn:
    def __init__(self, text, user, client, state, emit, env):
        self.text, self.user, self.client, self.state, self.emit, self.env = text, user, client, state, emit, env
        self.started = time.perf_counter()
        self.tool_calls = 0
        self.usage = empty_usage()
        self.normalized = normalize_text(text)
        self.city = user["profile"]["city"]

    async def call(self, name, args=None):
        self.tool_calls += 1
        call_id = self.tool_calls
        self.emit("tool", {"id": call_id, "name": name, "phase": "started"})
        result = await invoke_mcp(self.client, name, args)
        event = {"id": call_id, "name": name, "phase": "done"}
        if isinstance(result, AppError):
            event.update(phase="blocked", detail=result.message, code=result.code)
        elif "restaurants" in result or "dishes" in result:
            event["detail"] = f"{len(result.get('restaurants', result.get('dishes')))} matches"
        self.emit("tool", event)
        return result

    def finish(self, message, outcome, **extra):
        return {
            "message": message, "outcome": outcome, **extra,
            "metrics": {"tool_calls": self.tool_calls, "latency_ms": round((time.perf_counter() - self.started) * 1000),
                        **self.usage},
        }

    def failure(self, error):
        return self.finish(error.message, "blocked", code=error.code)

    def clear_state(self, *keys):
        for key in keys:
            self.state.pop(key, None)

    def show_preview(self, result, stage, high):
        self.state["pending"] = {"id": result["confirmation_id"], "stage": stage}
        self.emit("preview", {"cart": result["cart"], "expires_at": result["expires_at"], "high_total": high, "stage": stage})

    async def checkout(self, cart, guards):
        self.emit("cart", cart)
        result = await self.call("preview_order", {**guards, "expected_revision": cart["revision"]})
        if isinstance(result, AppError):
            return self.failure(result)
        self.clear_state("offer")
        cart, high = result["cart"], result["requires_extra_confirmation"]
        self.show_preview(result, 1, high)
        summary = (f"{format_items(cart)} from {cart['restaurant']['name']} · {money(cart['total'])} · "
                   f"about {cart['eta_minutes']} min.")
        warning = "Totals above ₹2,000 need a second approval. " if high else ""
        return self.finish(f"{summary} {warning}Place this order?", "preview", cart=cart, high_total=high)

    async def approve(self, prior, offer):
        if not prior and offer:
            self.clear_state("offer")
            guards = offer["guards"]
            added = await self.call("add_to_cart", {**guards, "dish_id": offer["dishId"], "quantity": offer["quantity"],
                                                   "expected_revision": offer["revision"]})
            if isinstance(added, AppError):
                return self.failure(added)
            self.state["guards"] = guards
            return await self.checkout(added, guards)
        if not prior:
            return self.finish("What would you like to order? I’ll show the cart before checkout.", "clarification")
        placed = await self.call("place_order", {"confirmation_id": prior["id"], "confirm_high_total": prior["stage"] == 2})
        if isinstance(placed, AppError):
            self.clear_state("pending")
            return self.failure(placed)
        if placed["status"] == "HIGH_TOTAL_CONFIRMATION_REQUIRED":
            self.show_preview(placed, 2, True)
            return self.finish(f"Please confirm again that you want to spend {money(placed['cart']['total'])} on this order.",
                               "high_total_confirmation", cart=placed["cart"])
        self.clear_state("pending", "guards", "waiting", "menu")
        self.state["postOrder"] = True
        empty = await self.call("view_cart")
        if not isinstance(empty, AppError):
            self.emit("cart", empty)
        order = placed["order"]
        self.emit("order", order)
        return self.finish(f"Order placed for {format_items(order['cart'])}. I’ll keep the progress updated here.",
                           "placed", order=order)

    async def order_request(self, action):
        order_id = re.search(r"\b[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}\b", self.text, re.I)
        order = await self.call("track_order", {"order_id": order_id[0]} if order_id else {})
        if isinstance(order, AppError):
            return self.failure(order)
        if action == "cancel":
            order = await self.call("cancel_order", {"order_id": order["order_id"]})
            if isinstance(order, AppError):
                return self.failure(order)
            self.emit("order", order)
            return self.finish("Your order was cancelled.", "cancelled", order=order)
        self.emit("order", order)
        status = order["status"].lower().replace("_", " ")
        return self.finish(f"Your order is {status}.", "tracked", order=order)

    async def run(self):
        text, state = self.normalized, self.state
        request = parse_request(self.text)
        prior, offer = state.get("pending"), state.get("offer")
        has_model = bool(self.env.get("LLM_API_KEY") and self.env.get("LLM_MODEL"))
        if ((APPROVAL.fullmatch(text) and (prior or offer or not has_model))
                or (offer and text in {"add it", "add that", "add this"})):
            return await self.approve(prior, offer)
        if DECLINE.fullmatch(text):
            self.clear_state("pending", "offer")
            return self.finish("Your cart is still available. Tell me what you’d like to change.", "declined")
        action = None if has_model else order_action(self.text)
        if action:
            return await self.order_request(action)

        cart = await self.call("view_cart")
        if isinstance(cart, AppError):
            return self.failure(cart)
        self.emit("cart", cart)
        if re.fullmatch(r"(empty|clear|reset) (?:my |the )?cart", text):
            self.clear_state("pending", "offer")
            cleared = await self.call("add_to_cart", {"action": "clear", "expected_revision": cart["revision"]})
            if isinstance(cleared, AppError):
                return self.failure(cleared)
            self.emit("cart", cleared)
            self.clear_state("guards", "waiting", "llmHistory", "menu", "previous", "postOrder")
            return self.finish("Your cart is empty. What would you like to try?", "cleared", cart=cleared)
        if re.fullmatch(r"(review|preview|show) (?:my |the )?cart|checkout|check out", text):
            if cart["items"]:
                return await self.checkout(cart, state.get("guards", {}))
            return self.finish("Your cart is empty. What would you like to order?", "clarification")
        if text in {"hi", "hey", "hello", "namaste", "help"}:
            return self.finish("What are you craving? You can name a dish or tell me your budget, spice and delivery preferences.",
                               "clarification")
        exact = re.fullmatch(r"add menu item ([a-z0-9]+) at revision (\d+)", text)
        if exact:
            return await self.add_menu_item(cart, exact[1].upper(), int(exact[2]))

        if has_model:
            new_search = any((request.browse_menu, request.browse_cuisines, request.query, request.cuisine,
                              request.restaurant, request.broad))
            fresh = not cart["items"] and (request.browse_menu or request.browse_cuisines or bool(state.get("postOrder") and new_search))
            if fresh:
                self.clear_state("guards", "postOrder")
            reply = await run_llm_genie(self, cart, order_guards(state.get("guards", {}), request), fresh)
            if (reply["outcome"] != "provider_error" or cart["items"] or request.items or request.edits_cart
                    or not (request.browse_menu or request.cuisine) or request.query):
                return reply
            request.browse_menu = True

        if not any((request.edits_cart, request.query, request.cuisine, request.restaurant, request.broad,
                    request.browse_cuisines, request.browse_menu, re.match(r"^my usual\b", text))):
            self.emit("thinking", {"message": "Checking what you asked for"})
            plan, self.usage = await read_model_intent(self.text, state.get("previous"), self.env)
            request = enrich(request, plan)

        state["previous"] = self.text
        browse_category = bool(request.cuisine and normalize_text(request.cuisine) == text)
        browsing = request.browse_cuisines or request.browse_menu or browse_category
        previous_guards = state.get("guards", {})
        if browsing and not cart["items"] and not self.usage["model_calls"]:
            previous_guards = {key: previous_guards[key] for key in ("diet", "exclude_allergens") if key in previous_guards}
        guards = order_guards(previous_guards, request)
        if guards.get("max_total", 1) < 1 or not 1 <= guards.get("max_eta_minutes", 1) <= 240:
            return self.finish("What budget of at least ₹1 and delivery limit of up to 240 minutes should I use?", "clarification")
        if request.quantity is not None and not 1 <= request.quantity <= 50:
            return self.finish("How many servings would you like, between 1 and 50?", "clarification")
        if browsing:
            return await self.browse(cart, request, guards, browse_category)
        self.clear_state("pending", "offer")
        if request.items and not request.edits_cart:
            return await self.add_batch(cart, request, guards)
        line = select_line(cart, text, request.query if request.remove else request.edit_target)
        if request.edits_cart and not line:
            message = (f"Which item should I change? Your cart has {format_items(cart)}." if cart["items"]
                       else "Which dish would you like me to start with?")
            return self.finish(message, "clarification")
        if request.quantity_edit and request.quantity is None:
            return self.finish("How many servings would you like?", "clarification")
        if request.quantity_edit or request.remove:
            return await self.edit_line(cart, line, request, guards)
        if re.match(r"^my usual\b", text):
            usual = await self.usual(request)
            if isinstance(usual, dict):
                return usual
            request = usual
        return await self.choose_dish(cart, line, request, guards)

    async def add_menu_item(self, cart, dish_id, revision):
        menu = self.state.get("menu")
        if not menu or menu["revision"] != revision or cart["revision"] != revision or dish_id not in menu["ids"]:
            return self.finish("That menu selection has expired. Open Browse menu again for current options.", "clarification",
                               preserves_preview=bool(self.state.get("pending")))
        changed = await self.call("add_to_cart", {**menu["guards"], "dish_id": dish_id, "expected_revision": revision})
        if isinstance(changed, AppError):
            return self.failure(changed)
        self.state["guards"] = menu["guards"]
        self.clear_state("menu")
        return await self.checkout(changed, menu["guards"])

    async def browse(self, cart, request, guards, browse_category):
        self.clear_state("offer")
        if request.diet or request.exclude_allergens or request.budget is not None or request.eta is not None:
            self.clear_state("pending")
        filters = {"diet": guards.get("diet"), "exclude_allergens": guards["exclude_allergens"],
                   "max_eta_minutes": guards.get("max_eta_minutes"), "min_spice_level": request.min_spice,
                   "max_spice_level": request.max_spice}
        budget = min(cart["budget_limit"], guards.get("max_total", math.inf))
        restaurant = cart["restaurant"]

        def menu_details(dishes):
            self.state["menu"] = {"ids": [dish["id"] for dish in dishes], "guards": guards, "revision": cart["revision"]}
            return {"menu": dishes, "menu_revision": cart["revision"], "preserves_preview": bool(self.state.get("pending"))}

        if (restaurant and (not request.restaurant or normalize_text(request.restaurant) in normalize_text(restaurant["name"]))
                and (request.browse_menu or (browse_category and request.cuisine == restaurant["cuisine"]))):
            remaining = budget - cart["total"]
            if remaining <= 0:
                return self.finish("Your cart has reached its budget. You can say “Review cart” or remove an item first.", "unavailable")
            menu = await self.call("get_menu", {**filters, "restaurant_id": restaurant["id"], "max_price": remaining})
            if isinstance(menu, AppError):
                return self.failure(menu)
            names = dict.fromkeys(f"{dish['name']} · {money(dish['price'])}" for dish in menu["dishes"])
            open_now = menu["restaurant"]["is_open"]
            if names and open_now:
                rows = "\n".join(f"• {name}" for name in names)
                message = f"Eligible menu at {menu['restaurant']['name']}:\n{rows}\n\nWhich dish would you like to add?"
            else:
                message = f"I found no eligible additions from {restaurant['name']}. You can say “Review cart” or “Clear cart” to start again."
            return self.finish(message, "clarification", **menu_details(menu["dishes"] if open_now else []))

        result = await self.call("search_restaurants", {**filters, "restaurant_name": request.restaurant,
                                                        "cuisine": request.cuisine, "max_price": budget, "limit": 20})
        if isinstance(result, AppError):
            return self.failure(result)
        if (request.browse_menu or browse_category) and result["restaurants"]:
            options, listings = [], []
            for found in result["restaurants"][:5]:
                menu = await self.call("get_menu", {**filters, "restaurant_id": found["id"], "max_price": budget})
                if isinstance(menu, AppError):
                    return self.failure(menu)
                if not menu["restaurant"]["is_open"]:
                    continue
                dishes = menu["dishes"]
                if not request.restaurant:
                    groups = {}
                    for dish in dishes:
                        groups.setdefault(normalize_text(dish["name"].split(" (")[0]), dish)
                    dishes = list(groups.values())[:3]
                if dishes:
                    prices = ", ".join(f"{dish['name']} · {money(dish['price'])}" for dish in dishes)
                    listings.append(f"{found['name']}: {prices}")
                    options.extend({**dish, "restaurant_name": found["name"]} for dish in dishes)
            if not listings:
                return self.finish("The matching menus are currently unavailable.", "unavailable")
            heading = "Matching restaurant menus" if request.restaurant else f"Menu highlights in {self.city}"
            return self.finish(heading + ":\n" + "\n".join(listings) + "\n\nWhich dish would you like?",
                               "clarification", **menu_details([] if restaurant else options))
        cuisines = ", ".join(dict.fromkeys(found["cuisine"] for found in result["restaurants"]))
        message = (f"Available cuisines in {self.city} include {cuisines}. Which would you like to explore?" if cuisines
                   else "I found no open menus that fit your current preferences and budget.")
        return self.finish(message, "clarification", preserves_preview=bool(self.state.get("pending")))

    async def add_batch(self, cart, request, guards):
        if len(request.items) > 8 or any(not query or not 1 <= count <= 50 for query, count in request.items):
            return self.finish("Which dishes and quantities should I add? Try “Add one pav bhaji and two pani puri.”", "clarification")
        budget = min(cart["budget_limit"], guards.get("max_total", math.inf)) - cart["total"]
        eta = min(guards.get("max_eta_minutes", math.inf), cart["max_eta_minutes"] or math.inf)
        filters = {"diet": guards.get("diet"), "exclude_allergens": guards["exclude_allergens"],
                   "max_eta_minutes": eta if math.isfinite(eta) else None,
                   "min_spice_level": request.min_spice, "max_spice_level": request.max_spice}
        if budget < 1:
            return self.finish("Your cart has reached its budget. Remove an item or review the cart.", "budget_limit")
        restaurants = [cart["restaurant"]]
        if not cart["restaurant"]:
            search = await self.call("search_restaurants", {**filters, "dish_query": request.items[0][0],
                                                            "restaurant_name": request.restaurant, "limit": 20})
            if isinstance(search, AppError):
                return self.failure(search)
            restaurants = search["restaurants"]
        for restaurant in restaurants:
            if request.restaurant and normalize_text(request.restaurant) not in normalize_text(restaurant["name"]):
                continue
            menu = await self.call("get_menu", {**filters, "restaurant_id": restaurant["id"], "max_price": budget})
            if isinstance(menu, AppError):
                return self.failure(menu)
            if not menu["restaurant"]["is_open"]:
                continue
            picks = [min((dish for dish in menu["dishes"] if query in normalize_text(dish["name"])),
                         key=lambda dish: dish["price"], default=None) for query, _ in request.items]
            if any(dish is None for dish in picks):
                continue
            selections = list(zip(picks, request.items))
            if sum(dish["price"] * count for dish, (_, count) in selections) > budget:
                continue
            changed = await self.call("add_to_cart", {
                **guards, "expected_revision": cart["revision"], "action": "add", "restaurant_id": restaurant["id"],
                "items": [{"dish_id": dish["id"], "quantity": count} for dish, (_, count) in selections],
            })
            if isinstance(changed, AppError):
                return self.failure(changed)
            self.state["guards"] = guards
            self.clear_state("waiting")
            return await self.checkout(changed, guards)
        where = f" at {cart['restaurant']['name']}" if cart["restaurant"] else " at one restaurant"
        return self.finish(f"I couldn’t fit every requested dish and quantity into one eligible cart{where}. "
                           "Your basket is as it was. Say “Show menu” to choose dishes individually.", "unavailable")

    async def edit_line(self, cart, line, request, guards):
        changed = await self.call("add_to_cart", {**guards, "expected_revision": cart["revision"],
                                                 "action": "remove" if request.remove else "set",
                                                 "dish_id": line["id"], "quantity": request.quantity})
        if isinstance(changed, AppError):
            high = " A total above ₹2,000 will also need two approvals." if (changed.details or {}).get("high_total") else ""
            recovery = (" Your current quantities are saved. Review the cart or ask for fewer servings."
                        if changed.code == "BUDGET_EXCEEDED" else "")
            return self.finish(changed.message + high + recovery, "blocked", code=changed.code)
        if not changed["items"]:
            self.clear_state("guards")
            self.emit("cart", changed)
            return self.finish("Removed the item. Your cart is empty.", "cleared", cart=changed)
        self.state["guards"] = guards
        return await self.checkout(changed, guards)

    async def usual(self, request):
        order = await self.call("track_order", {"restaurant_name": request.restaurant})
        if isinstance(order, AppError) or order["status"] == "CANCELLED":
            message = (f"I couldn't find a previous order from {request.restaurant}. Which dish would you like to order there?"
                       if request.restaurant else "What dish would you like to make your usual?")
            return self.finish(message, "clarification")
        cart = order["cart"]
        matches = [item for item in cart["items"] if normalize_text(request.query) in normalize_text(item["name"])]
        if len(matches) != 1:
            choices = ", ".join(item["name"] for item in cart["items"])
            return self.finish(f"Which dish from your last order at {cart['restaurant']['name']} would you like again? {choices}",
                               "clarification")
        return replace(request, query=matches[0]["name"], restaurant=cart["restaurant"]["name"], quantity=matches[0]["quantity"])

    async def choose_dish(self, cart, line, request, guards):
        waiting = self.state.get("waiting", {})
        should_follow = any(waiting.get(key) for key in ("query", "cuisine", "restaurant", "broad"))
        filter_only = (not any((request.query, request.cuisine, request.restaurant, request.min_spice, request.max_spice))
                       and any((request.budget, request.eta, request.diet, request.exclude_allergens)))
        follow = waiting if should_follow and filter_only else {}
        quantity = request.quantity or (line["quantity"] if request.swap else follow.get("quantity", 1))
        dish_query = request.replacement if request.swap else request.query or follow.get("query")
        cuisine = request.cuisine or follow.get("cuisine")
        restaurant_name = request.restaurant or follow.get("restaurant")
        if not any((dish_query, cuisine, restaurant_name, request.broad, request.swap, request.min_spice, request.max_spice,
                    request.eta, request.budget, request.diet, request.exclude_allergens)):
            return self.finish("Which dish would you like? Try “masala dosa” or say “Show cuisines” to see available options.",
                               "clarification")
        self.state["waiting"] = without_none({"query": dish_query, "cuisine": cuisine, "restaurant": restaurant_name,
                                             "quantity": quantity, "broad": request.broad})
        self.state["guards"] = guards
        remaining = cart["total"] - (line["line_total"] if request.swap else 0)
        budget = min(cart["budget_limit"], guards.get("max_total", math.inf))
        unit_budget = (budget - remaining) // quantity
        max_spice = min(request.max_spice or 5, line["spice_level"] - 1) if request.less_spicy else request.max_spice
        if max_spice is not None and max_spice < 0:
            return self.finish("This item already has the lowest spice level. Which dish would you like instead?", "clarification")
        filters = {"dish_query": dish_query, "cuisine": cuisine, "diet": guards.get("diet"),
                   "exclude_allergens": guards["exclude_allergens"], "max_eta_minutes": guards.get("max_eta_minutes"),
                   "min_spice_level": request.min_spice, "max_spice_level": max_spice}
        menu_filters = {**filters, "max_price": unit_budget} if unit_budget > 0 else filters
        restaurant = cart["restaurant"]
        if request.swap or (restaurant and not request.suggest and not restaurant_name):
            menu = await self.call("get_menu", {**menu_filters, "restaurant_id": restaurant["id"]})
            if isinstance(menu, AppError):
                return self.failure(menu)
            options = [dish for dish in menu["dishes"] if not request.swap or dish["id"] != line["id"]]
        else:
            search = {"restaurants": []} if unit_budget <= 0 else await self.call(
                "search_restaurants", {**menu_filters, "restaurant_name": restaurant_name, "limit": 20})
            if isinstance(search, AppError):
                return self.failure(search)
            options = [dish for found in search["restaurants"] for dish in found["top_dishes"]]
        pick = min(options, key=lambda dish: (-dish["rating"], dish["eta_minutes"], dish["price"]), default=None)
        if not pick or pick["price"] * quantity + remaining > budget:
            return await self.unavailable(restaurant, request, dish_query, cuisine, restaurant_name, filters, quantity, remaining, budget)

        menu = await self.call("get_menu", {**menu_filters, "restaurant_id": pick["restaurant_id"]})
        if isinstance(menu, AppError):
            return self.failure(menu)
        if not menu["restaurant"]["is_open"] or not any(dish["id"] == pick["id"] for dish in menu["dishes"]):
            return self.finish("That dish just became unavailable. Which other dish would you like?", "unavailable")
        selected_name = menu["restaurant"]["name"]
        if request.suggest:
            can_add = not restaurant or restaurant["id"] == pick["restaurant_id"]
            if can_add:
                self.state["offer"] = {"dishId": pick["id"], "quantity": quantity, "guards": guards, "revision": cart["revision"]}
            question = "Would you like me to add it?" if can_add else f"Your current cart is from {restaurant['name']}."
            return self.finish(f"{pick['name']} from {selected_name} is {money(pick['price'])} and takes about "
                               f"{pick['eta_minutes']} min. {question}", "suggestion",
                               suggestion={**pick, "restaurant": selected_name, "can_add": can_add})
        if restaurant and restaurant["id"] != pick["restaurant_id"]:
            return self.finish(f"Your cart is from {restaurant['name']}. Say “Clear cart” to switch to {selected_name}, "
                               "or “What else can I add?” to keep this cart.", "clarification")
        changed = await self.call("add_to_cart", {
            **guards, "expected_revision": cart["revision"], "dish_id": pick["id"], "quantity": quantity,
            "action": "swap" if request.swap else "add", "replace_dish_id": line["id"] if request.swap else None,
        })
        if isinstance(changed, AppError):
            return self.failure(changed)
        self.clear_state("waiting")
        return await self.checkout(changed, guards)

    async def unavailable(self, restaurant, request, dish_query, cuisine, restaurant_name, filters, quantity, remaining, budget):
        if dish_query and quantity > 1 and not request.swap:
            nearby = await self.call("search_restaurants", {**filters, "restaurant_name": restaurant_name, "limit": 20})
            if not isinstance(nearby, AppError) and nearby["restaurants"]:
                estimate = min(found["min_price"] for found in nearby["restaurants"]) * quantity + remaining
                if estimate > budget:
                    warning = " This would also need a second approval." if estimate > HIGH_TOTAL else ""
                    return self.finish(f"The lowest matching total is {money(estimate)} and the current limit is {money(budget)}."
                                       f"{warning} Would you like fewer servings?", "budget_limit", high_total=estimate > HIGH_TOTAL)
        if restaurant_name:
            return self.finish(f"I couldn’t find a matching option from {restaurant_name} in {self.city}. "
                               "Which other restaurant would you like me to check?", "unavailable")
        if request.swap:
            return self.finish("I couldn’t find a matching replacement from this restaurant. Which item or spice level should I look for?",
                               "unavailable")
        goal = dish_query or cuisine or "a dish"
        if restaurant and (dish_query or cuisine):
            per_serving = budget // quantity
            other = (await self.call("search_restaurants", {**filters, "max_price": per_serving, "limit": 20})
                     if per_serving > 0 else {"restaurants": []})
            if isinstance(other, AppError):
                return self.failure(other)
            available = next((found for found in other["restaurants"] if found["id"] != restaurant["id"]), None)
            if available:
                return self.finish(f"Your cart is from {restaurant['name']}. {available['top_dishes'][0]['name']} is available "
                                   f"from {available['name']}. Say “What else can I add?” to keep this cart, "
                                   "or “Clear cart” to switch restaurants.", "unavailable")
            return self.finish(f"I couldn’t find {goal} that fits this cart. Say “What else can I add?” to see options "
                               f"from {restaurant['name']}.", "unavailable")
        return self.finish(f"I couldn’t find {goal} that meets your menu, dietary, budget and delivery limits in {self.city}. "
                           "Say “Show cuisines” to see the available options.", "unavailable")
