import json
import math
import re
from collections import defaultdict
from pathlib import Path

from .schemas import CENTERS

ROOT = Path(__file__).resolve().parent.parent


def load_data(name):
    return json.loads((ROOT / "data" / f"{name}.json").read_text(encoding="utf-8"))


RESTAURANT_FIELDS = ("id", "name", "city", "cuisine", "rating", "open_hours", "is_open", "price_band")


def restaurant_summary(restaurant):
    return {key: restaurant[key] for key in RESTAURANT_FIELDS}


RESTAURANTS = [
    {**restaurant_summary(row), "lat": row["lat"], "lng": row["lng"]}
    for row in load_data("restaurants")
]
RESTAURANT_BY_ID = {row["id"]: row for row in RESTAURANTS}

ALLERGEN_ALIASES = {
    "peanuts": "peanut", "groundnut": "peanut", "groundnuts": "peanut", "moongfali": "peanut",
    "tree_nuts": "tree_nut", "treenut": "tree_nut", "treenuts": "tree_nut",
    "almond": "tree_nut", "almonds": "tree_nut", "cashew": "tree_nut", "cashews": "tree_nut",
    "nut": "all_nuts", "nuts": "all_nuts", "walnut": "tree_nut", "walnuts": "tree_nut", "pistachio": "tree_nut",
    "milk": "dairy", "lactose": "dairy", "cheese": "dairy", "eggs": "egg", "wheat": "gluten",
    "soya": "soy", "soybean": "soy", "soybeans": "soy", "prawn": "shellfish", "prawns": "shellfish",
    "shrimp": "shellfish", "crab": "shellfish", "crustaceans": "shellfish",
}
NAME_ALLERGENS = {
    r"\b(peanut|groundnut|kung pao|dabeli)\b": "peanut",
    r"\b(paneer|butter|rasmalai|custard|gulab jamun|makhani)\b": "dairy",
    r"\b(prawn|shrimp|crab)\b": "shellfish",
    r"\begg\b": "egg",
    r"\b(rava|pav|bhature|paratha|hakka noodles|kathi roll|brownie|bhel puri)\b": "gluten",
}
DISH_FIELDS = ("id", "restaurant_id", "name", "veg_type", "jain_friendly", "spice_level",
               "price", "prep_minutes", "rating")


def normalize_allergens(values=()):
    result = set()
    for value in values:
        key = re.sub(r"[\s-]+", "_", value.lower().strip())
        canonical = ALLERGEN_ALIASES.get(key, key)
        result.update(("peanut", "tree_nut") if canonical == "all_nuts" else (canonical,))
    return sorted(result)


def normalize_text(value=None):
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def catalogue_dish(row):
    inferred = [label for pattern, label in NAME_ALLERGENS.items() if re.search(pattern, row["name"], re.I)]
    if row["veg_type"] == "egg":
        inferred.append("egg")
    return {**{field: row[field] for field in DISH_FIELDS},
            "allergens": normalize_allergens([*row["allergens"], *inferred])}


DISHES = [catalogue_dish(row) for row in load_data("dishes")]
DISH_BY_ID = {row["id"]: row for row in DISHES}
DISHES_BY_RESTAURANT = defaultdict(list)
for dish in DISHES:
    DISHES_BY_RESTAURANT[dish["restaurant_id"]].append(dish)
KNOWN_ALLERGENS = {label for dish in DISHES for label in dish["allergens"]}


def diet_allows(dish, diet):
    if diet == "jain":
        return dish["veg_type"] == "veg" and dish["jain_friendly"]
    if diet == "veg":
        return dish["veg_type"] == "veg"
    if diet == "eggetarian":
        return dish["veg_type"] != "nonveg"
    return True


def blocked_allergen(dish, exclusions):
    return next((label for label in exclusions if label not in KNOWN_ALLERGENS or label in dish["allergens"]), None)


def travel_minutes(restaurant, profile):
    point = profile.get("location")
    lat, lng = (point["lat"], point["lng"]) if point else CENTERS[profile["city"]]
    chord = (math.sin(math.radians(restaurant["lat"] - lat) / 2) ** 2
             + math.cos(math.radians(lat)) * math.cos(math.radians(restaurant["lat"]))
             * math.sin(math.radians(restaurant["lng"] - lng) / 2) ** 2)
    distance = 6371 * 2 * math.asin(min(1, math.sqrt(chord)))
    return math.ceil(4 + distance * 1.2 * 60 / 28)


def with_eta(dish, profile):
    return {**dish, "eta_minutes": dish["prep_minutes"] + travel_minutes(RESTAURANT_BY_ID[dish["restaurant_id"]], profile)}


def matching_menu(restaurant, profile, args):
    if args.get("cuisine") and normalize_text(args["cuisine"]) != normalize_text(restaurant["cuisine"]):
        return []
    if restaurant["rating"] < args.get("min_rating", 0):
        return []
    exclusions = normalize_allergens([*profile["allergens"], *args.get("exclude_allergens", [])])
    query = normalize_text(args.get("dish_query"))
    travel = travel_minutes(restaurant, profile)
    matching = []
    for dish in DISHES_BY_RESTAURANT[restaurant["id"]]:
        eta = dish["prep_minutes"] + travel
        if (diet_allows(dish, profile["diet"]) and diet_allows(dish, args.get("diet"))
                and (not args.get("veg") or dish["veg_type"] == "veg")
                and (not args.get("veg_type") or dish["veg_type"] == args["veg_type"])
                and (not args.get("jain_friendly") or diet_allows(dish, "jain"))
                and not blocked_allergen(dish, exclusions)
                and query in normalize_text(dish["name"])
                and dish["price"] <= args.get("max_price", math.inf)
                and dish["rating"] >= args.get("min_dish_rating", 0)
                and eta <= args.get("max_eta_minutes", math.inf)
                and args.get("min_spice_level", 0) <= dish["spice_level"] <= args.get("max_spice_level", 5)):
            matching.append({**dish, "eta_minutes": eta})
    return sorted(matching, key=lambda dish: (-dish["rating"], dish["price"], dish["eta_minutes"]))
