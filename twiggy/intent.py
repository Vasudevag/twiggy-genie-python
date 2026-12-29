import asyncio
import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, replace

import httpx

from .catalogue import DISHES, normalize_allergens, normalize_text
from .commerce import DIET_RANK
from .schemas import IntentPlan

DISH_NAMES = dict.fromkeys(normalize_text(dish["name"].split(" (")[0]) for dish in DISHES)
DISH_ALIASES = {
    "dosha": "dosa", "doshas": "dosa", "dosas": "dosa", "panner": "paneer", "briyani": "biryani",
    "biryanis": "biryani", "biriyani": "biryani", "biriani": "biryani", "icecream": "ice cream",
}
joined_names = defaultdict(list)
for name in DISH_NAMES:
    if " " in name:
        joined_names[name.replace(" ", "")].append(name)
for joined, names in joined_names.items():
    if len(names) == 1 and joined not in DISH_NAMES:
        DISH_ALIASES.setdefault(joined, names[0])
NAMED_DISHES = sorted(dict.fromkeys([*DISH_NAMES, "ice cream", "fruit juice", "chicken biryani", "paneer",
                                    "biryani", "dosa", "noodles", "fried rice", "salad", "chicken", "thali", "rice"]),
                     key=len, reverse=True)
CUISINES = ("South Indian", "North Indian", "Street Food", "Chinese", "Biryani", "Seafood", "Healthy", "Desserts")
NUMBERS = dict(zip("one two three four five six seven eight nine ten ek do teen chaar".split(),
                   [*range(1, 11), 1, 2, 3, 4]))
NUMBER_TEXT = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|ek|do|teen|chaar)"
FOOD_WORDS = (
    r"peanuts?|groundnuts?|moongfali|tree[ -]?nuts?|nuts?|cashews?|almonds?|walnuts?|milk|dairy|lactose|"
    r"gluten|wheat|soy(?:a|beans?)?|eggs?|shellfish|prawns?|shrimp|crab|sesame|fish|mustard|celery|"
    r"sulphites?|sulfites?|lupin|molluscs?|coconut|onions?|garlic"
)


@dataclass
class Intent:
    query: str | None
    restaurant: str | None
    cuisine: str | None
    items: list[tuple[str | None, int]] | None
    edit_target: str | None
    browse_cuisines: bool
    browse_menu: bool
    diet: str | None
    exclude_allergens: list[str]
    budget: int | None
    eta: int | None
    quantity: int | None
    quantity_edit: bool
    min_spice: int | None
    max_spice: int | None
    less_spicy: bool
    swap: bool
    replacement: str | None
    suggest: bool
    broad: bool
    remove: bool

    @property
    def edits_cart(self):
        return self.quantity_edit or self.swap or self.remove


def match_dish(words):
    normalized = " " + re.sub(r"\b[a-z]+\b", lambda match: DISH_ALIASES.get(match[0], match[0]), words) + " "
    return next((dish for dish in NAMED_DISHES if f" {dish} " in normalized), None)


def servings(value):
    return NUMBERS[value] if value in NUMBERS else int(value)


def order_action(text):
    text = normalize_text(text)
    order = re.search(r"\b(?:order|delivery|food|meal)\b", text)
    latest = re.search(r"\b(?:my|latest|last|recent)\s+(?:food|meal|order|delivery)\b", text)
    if re.search(r"\bcancel\b", text) and (order or re.search(r"\b(?:it|this|that)\b", text) or text == "cancel"):
        return "cancel"
    status = re.search(r"\b(?:status|track|tracking|progress|update|arrived|delivered|where|check|see)\b", text)
    if (order and status) or latest or re.search(r"\bwhere(?: is|'s) (?:my )?(?:order|food|delivery)\b", text):
        return "status"
    return None


def exclusions(text):
    values = []
    modifiers = r"\b(?:no|without|avoid|allergic to|allergy to|allergies to|allergy:|exclude)\b[\s:]+([^.;!?]+)"
    for words in re.findall(modifiers, text, re.I):
        words = re.split(r"\b(?:under|within|budget|for|i am|i'm|and i|but|and give)\b", words, flags=re.I)[0]
        values.extend(re.findall(rf"\b({FOOD_WORDS})\b", words, re.I))
    values.extend(re.findall(rf"\b({FOOD_WORDS})[- ]free\b", text, re.I))
    values.extend(re.findall(rf"\b({FOOD_WORDS})\s+(?:nahi|mat)\b", text, re.I))
    return normalize_allergens(values)


def parse_request(text):
    normalized = re.sub(r"^(?:(?:uh|um|erm) )+", "", normalize_text(text))
    folded = text.lower().replace(",", "")
    restaurant = re.search(r"\bfrom\s+(.+?)(?=,|[.!?]$|\s+(?:under|within|whatever|please|with|without|no\s|for\s|that\s)|$)",
                           text, re.I)
    food_text = normalize_text(text[:restaurant.start()] + " " + text[restaurant.end():] if restaurant else text)
    order_text = re.split(r"\band (?:no|without|avoid)\b", food_text)[0]
    query = match_dish(order_text)
    bound = re.search(
        r"(?:\bunder|\bbelow|\bless than|\bup to|\bbudget(?:\s+(?:is|of))?|\bmax(?:imum)?|\bat most|\bwithin)"
        r"\s*[:=]?\s*(?:₹|rs\.?|inr)?\s*(\d{1,6})(?!\d)(?!\s*(?:minutes?|mins?\b|m\b))", folded,
    )
    hindi_bound = re.search(r"(\d{1,6})\s*(?:rupees|rs|rupaye)?\s+ke\s+(?:andar|neeche)\b", folded)
    cap = bound or hindi_bound
    budget = max(0, int(cap[1]) - bool(hindi_bound or re.search(r"under|below|less than", cap[0]))) if cap else None
    eta = re.search(r"\b(\d{1,3})\s*[- ]?\s*(?:minutes?|mins?\b|m\b)", folded)
    named_edit = re.search(rf"^(?:please )?(?:make|change|set) (?:the )?(.+?) (?:to )?{NUMBER_TEXT}\b", normalized)
    quantity_edit = re.search(
        rf"^(?:please )?(?:make (?:it|that|them) |change (?:it|that|them) to |set (?:it|that|them) to |quantity ){NUMBER_TEXT}\b",
        normalized,
    )
    order_quantity = (re.search(rf"^(?:(?:please )?(?:order|get|add|give|bring|want)(?: me)? |i want )?{NUMBER_TEXT}\s+[a-z]", normalized)
                      or re.search(rf"\bfor {NUMBER_TEXT}\b", normalized))
    quantity = next((servings(match[group]) for match, group in
                     [(quantity_edit, 1), (named_edit, 2), (order_quantity, 1)] if match), None)
    explicit_basket = re.search(r"^(?:(?:uh|um|erm|please) )*(?:add|order|get me|give me|i want) (.+)$", order_text)
    basket = re.split(r"\b(?:under|within|without|avoid|no|for)\b", explicit_basket[1] if explicit_basket else order_text)[0]
    clauses = [clause.strip() for clause in re.split(r"\s+and\s+", basket) if clause.strip()]
    items = None
    if len(clauses) > 1 and (explicit_basket or all(match_dish(clause) for clause in clauses)):
        items = []
        for clause in clauses:
            count = re.match(rf"^{NUMBER_TEXT}\s+", clause)
            items.append((match_dish(clause), servings(count[1]) if count else 1))
    diet_patterns = {
        "jain": r"\bjain\b", "eggetarian": r"\beggetarian\b", "nonveg": r"\bnon veg(?:etarian)?\b",
        "veg": r"\b(?:vegetarian|veg|shakahari)\b",
    }
    diet = next((diet for diet, pattern in diet_patterns.items() if re.search(pattern, normalized)), None)
    less_spicy = bool(re.search(r"\b(less spicy|less hot|kam teekha|kam tikha)\b", normalized))
    mild = bool(re.search(r"\b(not spicy|mild|non spicy|no spice|no spicy)\b", normalized))
    spicy = not (less_spicy or mild) and re.search(r"\b(spicy|teekha|tikha|mirchi)\b", normalized)
    light = re.search(r"\b(light|healthy)\b", normalized)
    sweet = (re.search(r"\b(?:desserts?|something sweet)\b|\bsweets?(?:\s+(?:under|within|below|please)\b|$)", food_text)
             and not re.search(r"\b(no|avoid|without) (?:desserts?|sweets?)\b", food_text))
    cuisine = next((name for name in CUISINES if (sweet if name == "Desserts" else
                    name != "Biryani" and re.search(rf"\b{normalize_text(name)}\b", food_text))), None)
    if light and not query and not re.search(r"\bjain\b", normalized):
        cuisine = "Healthy"
    swap = less_spicy or bool(re.search(r"\b(swap|replace|substitute)\b", normalized))
    replacement = re.search(r"\b(?:for|with|to)\s+(.+)$", normalized)
    allergens = exclusions(text)
    open_ended = re.search(r"\b(something|anything|meal|lunch|dinner|food|breakfast|khana)\b", normalized)
    return Intent(
        query=query, restaurant=restaurant[1].strip() if restaurant else None, cuisine=cuisine, items=items,
        edit_target=match_dish(named_edit[1]) if named_edit else None,
        browse_cuisines=bool(re.fullmatch(
            r"(?:(?:show|list|browse)(?: me)? (?:the |available )?)?cuisines?(?: please)?|what cuisines(?: are available| do you have)?",
            normalized,
        )),
        browse_menu=bool((re.search(r"\bmenus?\b", food_text) and (not query or not explicit_basket))
                         or re.fullmatch(r"what else(?: can i add| is available)?|what can i add|(?:show(?: me)? (?:the )?)?menu", normalized)),
        diet=diet, exclude_allergens=allergens, budget=budget, eta=int(eta[1]) if eta else None, quantity=quantity,
        quantity_edit=bool(quantity_edit or named_edit or re.match(r"^(make it|change it to|quantity)\b", normalized)),
        min_spice=4 if spicy else None, max_spice=2 if mild or light else None, less_spicy=less_spicy,
        swap=swap, replacement=match_dish(replacement[1]) if swap and replacement else None,
        suggest=bool(re.fullmatch(r"(?:sweets?|desserts?|something sweet)(?: please)?", normalized)
                     or (re.match(r"^(?:please )?(?:show|suggest|recommend|find|what|list|browse)\b", normalized)
                         and not re.search(r"\b(add|order it)\b", normalized))),
        broad=bool(open_ended and (budget is not None or eta or diet or allergens or spicy or mild or light)),
        remove=bool(re.match(r"^(?:please )?(?:remove|delete|drop)\b", normalized)),
    )


def stricter_diet(first, second):
    return second if DIET_RANK.get(second, -1) > DIET_RANK.get(first, 0) else first or second


def empty_usage():
    return {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0, "model_calls": 0, "cost_known": True}


def model_rates(env):
    try:
        rates = tuple(float(env.get(key, "")) for key in ("LLM_INPUT_USD_PER_MILLION", "LLM_OUTPUT_USD_PER_MILLION"))
    except (ValueError, TypeError):
        return None
    return rates if all(math.isfinite(rate) and rate >= 0 for rate in rates) else None


async def read_model_intent(text, previous, env):
    usage = empty_usage()
    if not env.get("LLM_API_KEY") or not env.get("LLM_MODEL"):
        return None, usage
    usage.update(model_calls=1, cost_usd=None, cost_known=False)
    instruction = (
        "Interpret a single food ordering request including English and Hinglish. Use the interpret_order function. "
        "Extract only expressed constraints. Use null for unspecified fields and [] for unspecified allergens. "
        "A previous user request is context for pronouns only. Do not create user approvals, order ids, catalogue data, or tool calls."
    )
    try:
        async with httpx.AsyncClient(trust_env=False) as client, asyncio.timeout(7):
            response = await client.post(env.get("LLM_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {env['LLM_API_KEY']}"},
                json={
                    "model": env["LLM_MODEL"], "temperature": 0, "max_tokens": 300,
                    "messages": [{"role": "system", "content": instruction},
                                 {"role": "user", "content": json.dumps({"current": text, "previous": previous})}],
                    "tools": [{"type": "function", "function": {
                        "name": "interpret_order", "description": "Extract preferences, constraints, and requested quantity from user text.",
                        "parameters": IntentPlan.model_json_schema(),
                    }}],
                    "tool_choice": {"type": "function", "function": {"name": "interpret_order"}},
                })
            response.raise_for_status()
            result = response.json()
        counts = result.get("usage") or {}
        input_tokens, output_tokens = counts.get("prompt_tokens", 0), counts.get("completion_tokens", 0)
        cost, rates = counts.get("cost"), model_rates(env)
        if cost is None and rates and "usage" in result:
            cost = (input_tokens * rates[0] + output_tokens * rates[1]) / 1_000_000
        usage.update(input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost, cost_known=cost is not None)
        calls = result["choices"][0]["message"].get("tool_calls") or []
        call = next((call for call in calls if call["function"]["name"] == "interpret_order"), None)
        return IntentPlan.model_validate_json(call["function"]["arguments"]) if call else None, usage
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, IndexError):
        return None, usage


def enrich(direct, model):
    if model is None:
        return direct
    return replace(
        direct, query=direct.query or model.dish, cuisine=direct.cuisine or model.cuisine,
        restaurant=direct.restaurant or model.restaurant, diet=stricter_diet(direct.diet, model.diet),
        exclude_allergens=normalize_allergens([*direct.exclude_allergens, *model.excluded_allergens]),
        budget=direct.budget if direct.budget is not None else model.max_total,
        eta=direct.eta if direct.eta is not None else model.max_eta_minutes,
        quantity=direct.quantity if direct.quantity is not None else model.quantity,
        min_spice=direct.min_spice or (4 if direct.max_spice is None and model.spice == "spicy" else None),
        max_spice=direct.max_spice or (2 if direct.min_spice is None and model.spice == "mild" else None),
        broad=direct.broad or (model.mode != "clarify" and bool(model.diet or model.max_total or model.max_eta_minutes or model.spice != "any")),
        suggest=direct.suggest or model.mode == "suggest",
    )
